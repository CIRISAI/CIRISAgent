#!/usr/bin/env python3
"""Ensure the gitignored iOS xcframeworks are on disk before an Xcode archive.

The point of the CI-built, committed ``apps/ios/Resources.zip`` is that
``git pull && open && Archive`` works with no manual prep. But two xcframeworks
the Xcode link needs are NOT in git — they are pre-built binaries of other repos,
too large for the repo-size rule (see CLAUDE.md):

  - ``shared.xcframework``  (ciris-client)              — a CIRISClient release asset
  - ``Python.xcframework``  (BeeWare CPython runtime)   — see the note below

This makes a fresh checkout self-healing: it fetches ``shared.xcframework`` for
the ``requirements.txt`` pin when it is missing or the wrong version, and ensures
``Python.xcframework`` is present (fetching from a published asset when one
exists). It is a fast no-op when both are already correct, so it is safe to run
as an Xcode pre-build phase on every build.

Usage:
    python3 tools/prepare_ios_build.py            # ensure both; fetch what is missing
    python3 tools/prepare_ios_build.py --check    # report only, never fetch (exit 1 if missing)
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IOS_FRAMEWORKS = ROOT / "apps" / "ios" / "Frameworks"
REQUIREMENTS = ROOT / "requirements.txt"

# Convention for the (to-be-)published Python.xcframework asset. RELEASE ENG:
# publish the BeeWare-built `Python.xcframework.zip` on a CIRISAgent release
# tagged `ios-python-<pyver>` so a fresh machine can fetch it the same way it
# fetches the client xcframework. Until that asset exists this script reports the
# exact remediation instead of letting the archive ship with no Python runtime.
PY_VER = "3.10"
PY_ASSET_TAG = f"ios-python-{PY_VER}"
PY_ASSET_NAME = "Python.xcframework.zip"
PY_ASSET_REPO = "CIRISAI/CIRISAgent"


def client_pin() -> str:
    """The ciris-client version pinned in requirements.txt."""
    txt = REQUIREMENTS.read_text(encoding="utf-8")
    m = re.search(r"^ciris-client==([0-9][0-9A-Za-z.\-]*)", txt, re.M)
    if not m:
        raise SystemExit("prepare_ios_build: no ciris-client pin in requirements.txt")
    return m.group(1)


def shared_ok() -> bool:
    fw = IOS_FRAMEWORKS / "shared.xcframework"
    ver = IOS_FRAMEWORKS / "shared.xcframework.version"
    if not (fw / "ios-arm64").is_dir() or not ver.exists():
        return False
    return ver.read_text(encoding="utf-8").strip() == client_pin()


def ensure_shared(check_only: bool) -> None:
    pin = client_pin()
    if shared_ok():
        print(f"prepare_ios_build: shared.xcframework OK (ciris-client {pin})")
        return
    if check_only:
        raise SystemExit(
            f"prepare_ios_build: shared.xcframework missing or wrong version "
            f"(need ciris-client {pin}) — run `python3 tools/fetch_client_artifacts.py --platform ios`"
        )
    print(f"prepare_ios_build: fetching shared.xcframework for ciris-client {pin} ...")
    subprocess.run(
        [sys.executable, str(ROOT / "tools" / "fetch_client_artifacts.py"), "--platform", "ios"],
        check=True,
    )
    if not shared_ok():
        raise SystemExit("prepare_ios_build: shared.xcframework still wrong after fetch")


def _python_missing_msg() -> str:
    return (
        "prepare_ios_build: Python.xcframework is MISSING and no published asset was found.\n"
        f"  It is the BeeWare CPython {PY_VER} runtime Xcode links/embeds; it is gitignored\n"
        "  (too large for git). To unblock the build, ANY of:\n"
        f"    1. Release eng publishes it: upload {PY_ASSET_NAME} (BeeWare build) to a\n"
        f"       {PY_ASSET_REPO} release tagged {PY_ASSET_TAG}; this script then fetches it\n"
        "       automatically on the next run.\n"
        "    2. Build locally: run apps/ios/scripts/prepare_python_bundle.sh with BEEWARE_ROOT\n"
        "       pointing at a briefcase iOS build.\n"
        "    3. Copy apps/ios/Frameworks/Python.xcframework from a machine that already has it.\n"
    )


def _try_fetch_python_asset() -> bool:
    """Best-effort fetch of the conventional published asset via gh.

    Returns False (not fatal) when gh is unavailable or the asset/tag does not
    exist yet, so the caller can print actionable remediation.
    """
    try:
        view = subprocess.run(
            ["gh", "release", "view", PY_ASSET_TAG, "--repo", PY_ASSET_REPO, "--json", "assets"],
            capture_output=True,
            text=True,
        )
        if view.returncode != 0:
            return False
        assets = json.loads(view.stdout or "{}").get("assets", [])
        if not any(a.get("name") == PY_ASSET_NAME for a in assets):
            return False
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(
                [
                    "gh",
                    "release",
                    "download",
                    PY_ASSET_TAG,
                    "--repo",
                    PY_ASSET_REPO,
                    "--pattern",
                    PY_ASSET_NAME,
                    "--dir",
                    td,
                ],
                check=True,
            )
            staging = Path(td) / "unzip"
            with zipfile.ZipFile(Path(td) / PY_ASSET_NAME) as z:
                z.extractall(staging)
            src = staging / "Python.xcframework"
            if not src.is_dir():
                src = next(staging.rglob("Python.xcframework"), None)  # type: ignore[assignment]
            if not src or not src.is_dir():
                return False
            dest = IOS_FRAMEWORKS / "Python.xcframework"
            if dest.exists():
                shutil.rmtree(dest)
            shutil.move(str(src), str(dest))
        return (IOS_FRAMEWORKS / "Python.xcframework" / "ios-arm64").is_dir()
    except Exception as e:  # noqa: BLE001 - best-effort; fall back to instructions
        print(f"prepare_ios_build: Python.xcframework asset fetch failed ({e}); see remediation below")
        return False


def ensure_python(check_only: bool) -> None:
    if (IOS_FRAMEWORKS / "Python.xcframework" / "ios-arm64").is_dir():
        print("prepare_ios_build: Python.xcframework OK")
        return
    if check_only or not _try_fetch_python_asset():
        raise SystemExit(_python_missing_msg())
    print("prepare_ios_build: fetched Python.xcframework from the published asset")


def main() -> int:
    ap = argparse.ArgumentParser(description="Ensure gitignored iOS xcframeworks are present before an Xcode archive.")
    ap.add_argument("--check", action="store_true", help="report only; never fetch (exit 1 if anything missing)")
    args = ap.parse_args()
    ensure_shared(args.check)
    ensure_python(args.check)
    print("prepare_ios_build: iOS frameworks ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
