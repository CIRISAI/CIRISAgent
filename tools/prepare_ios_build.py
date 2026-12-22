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
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IOS_FRAMEWORKS = ROOT / "apps" / "ios" / "Frameworks"
REQUIREMENTS = ROOT / "requirements.txt"

# Python.xcframework is the BeeWare CPython runtime Xcode links/embeds. It is
# gitignored (too large for git) and fetched straight from the upstream BeeWare
# support release — the SAME source CIRISClient's iOS CI uses, so the two runtimes
# stay byte-identical. Keep PY_SUPPORT_TAG in lockstep with CIRISClient's PY_TAG
# in .github/actions/ios-sim-app/action.yml — whoever bumps one bumps the other
# (bidirectional note, coordinated with the cirisclient session 2026-12-11).
PY_VER = "3.10"
PY_SUPPORT_REPO = "beeware/Python-Apple-support"
PY_SUPPORT_TAG = "3.10-b14"
PY_SUPPORT_ASSET = "Python-3.10-iOS-support.b14.tar.gz"  # contains Python.xcframework/ at the root


def client_pin() -> str:
    """The ciris-client version pinned in requirements.txt."""
    txt = REQUIREMENTS.read_text(encoding="utf-8")
    m = re.search(r"^ciris-client==([0-9][0-9A-Za-z.+\-]*)", txt, re.M)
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
        "prepare_ios_build: Python.xcframework is MISSING and could not be fetched.\n"
        f"  It is the BeeWare CPython {PY_VER} runtime Xcode links/embeds (gitignored).\n"
        f"  It is normally fetched from {PY_SUPPORT_REPO} release {PY_SUPPORT_TAG}\n"
        f"  (asset {PY_SUPPORT_ASSET}). If that failed (offline, or `gh` not authed), ANY of:\n"
        "    1. Re-run with network and an authenticated `gh` (or GH_TOKEN) available.\n"
        "    2. Build locally: run apps/ios/scripts/prepare_python_bundle.sh with BEEWARE_ROOT\n"
        "       pointing at a briefcase iOS build.\n"
        "    3. Copy apps/ios/Frameworks/Python.xcframework from a machine that already has it.\n"
    )


def _try_fetch_python_support() -> bool:
    """Fetch Python.xcframework from the upstream BeeWare support release.

    Same source as CIRISClient's iOS CI, so the two runtimes stay byte-identical.
    Returns False (not fatal) on any failure so the caller can print remediation.
    """
    try:
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(
                [
                    "gh",
                    "release",
                    "download",
                    PY_SUPPORT_TAG,
                    "--repo",
                    PY_SUPPORT_REPO,
                    "--pattern",
                    PY_SUPPORT_ASSET,
                    "--dir",
                    td,
                ],
                check=True,
            )
            staging = Path(td) / "unpack"
            staging.mkdir()
            with tarfile.open(Path(td) / PY_SUPPORT_ASSET) as tf:
                try:
                    tf.extractall(staging, filter="data")  # py3.12+ safe extraction
                except TypeError:
                    tf.extractall(staging)  # older Python: no filter kwarg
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
        print(f"prepare_ios_build: Python.xcframework fetch failed ({e}); see remediation below")
        return False


def ensure_python(check_only: bool) -> None:
    if (IOS_FRAMEWORKS / "Python.xcframework" / "ios-arm64").is_dir():
        print("prepare_ios_build: Python.xcframework OK")
        return
    if check_only or not _try_fetch_python_support():
        raise SystemExit(_python_missing_msg())
    print(f"prepare_ios_build: fetched Python.xcframework from {PY_SUPPORT_REPO} {PY_SUPPORT_TAG}")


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
