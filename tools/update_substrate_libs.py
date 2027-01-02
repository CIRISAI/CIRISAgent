#!/usr/bin/env python3
"""
Update CIRIS substrate native libraries (Android + iOS) from GitHub Releases.

Unifies the previously separate ``tools/update_android_libs.py`` and
``tools/update_ios_libs.py`` behind ONE library registry covering both
platforms. Those two scripts remain as thin argparse-compatible wrappers that
delegate here (CI — .github/workflows/refresh-ios-substrate.yml — and docs
keep working unchanged).

Handles the substrate quad: ciris-verify, ciris-persist, ciris-edge,
ciris-lens-core (and future: ciris-nodecore).

NOTE: ``tools/update_ciris_verify.py`` is a SEPARATE, verify-specific tool
with unique mobile-bundle (Resources.zip) behavior — it is intentionally NOT
folded into this script.

Per library, per platform:

Android:
  1. Download ``{prefix}-v{ver}-android.tar.gz`` from the GitHub Release
     (verified against the release's SHA256SUMS asset when one is published)
  2. Copy per-ABI .so files into apps/android/src/main/jniLibs/{abi}/
  3. For PyO3 libs the agent must `import`: download
     ``{prefix}-v{ver}-android-wheels.tar.gz`` and drop the Chaquopy-shaped
     wheels into apps/android/wheels/ (pruning stale versions), then
     pin ``install "{pkg}=={ver}"`` in apps/android/build.gradle
  4. Update agent-side Python bindings from PyPI wheel (when has_adapter)
  5. Update __version__ in the agent's adapter ffi_bindings/__init__.py

iOS:
  1. Download ``{prefix}-v{ver}-ios.tar.gz`` (same SHA256SUMS verification)
  2. ctypes FFI libs (verify): build XCFramework from device + simulator
     dylibs — requires macOS with xcodebuild (CI runs this leg on
     macos-latest via refresh-ios-substrate.yml)
     PyO3 libs (persist/edge/lens): bundle the .abi3.so into
     app_packages_native/ + write the BeeWare .fwork redirect
  3. Update Python bindings into Resources/app_packages/{pkg}/
  4. Repair XCFramework Info.plists (App Store error 90056 guard)
  5. Rebuild Resources.zip

Usage:
    python -m tools.update_substrate_libs                            # all libs, both platforms
    python -m tools.update_substrate_libs --platform android         # all libs, Android only
    python -m tools.update_substrate_libs --platform ios --lib verify 5.1.0
    python -m tools.update_substrate_libs --lib persist 5.2.0        # both platforms
    python -m tools.update_substrate_libs --platform android --skip-bindings

Version defaults to the per-library pin floor in requirements.txt.
"""

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).parent.parent
# The app shells. `client/` was deleted when the shared client moved to
# CIRISAI/CIRISClient; the two shells that remain live under apps/.
#
# This constant said `client` and the Android dir said `android`, which is a
# path that has NEVER existed: the migration's bulk rewrite turned the module
# name `androidApp` into `android` inside a path built from parts, and the
# `client` half was not rewritten at all. The updater then wrote wheels into
# client/android/wheels/ and reported "gradle pin not updated" — a warning, not
# a failure, so a substrate bump silently did nothing to Android.
CLIENT_ROOT = REPO_ROOT / "apps"

# Android paths
ANDROID_APP_DIR = CLIENT_ROOT / "android"
JNI_LIBS_DIR = ANDROID_APP_DIR / "src" / "main" / "jniLibs"
WHEELS_DIR = ANDROID_APP_DIR / "wheels"
ANDROID_BUILD_GRADLE = ANDROID_APP_DIR / "build.gradle"

# iOS paths
IOS_APP_DIR = CLIENT_ROOT / "ios"
IOS_FRAMEWORKS_DIR = IOS_APP_DIR / "Frameworks"
IOS_RESOURCES_DIR = IOS_APP_DIR / "Resources"


class UpdateStatus(str, Enum):
    """Outcome of one (library, platform) update leg."""

    SUCCESS = "success"
    FAILED = "failed"
    # Upstream has not published release artifacts for this platform yet
    # (only set for libs carrying a release_pending_note, e.g. lens).
    PENDING = "pending"


@dataclass
class SubstrateLib:
    """Definition of a substrate native library, covering BOTH platforms.

    Merges the former ``update_android_libs.AndroidLib`` and
    ``update_ios_libs.IOSLib`` registries — one entry per library, platform
    specifics carried side by side.
    """

    name: str  # e.g. "verify", "persist"
    github_repo: str  # e.g. "CIRISAI/CIRISVerify"
    pypi_package: str  # e.g. "ciris-verify"
    tarball_prefix: str  # e.g. "ciris-verify"
    bindings_package: str  # e.g. "ciris_verify" (PyPI wheel top-level package)

    # --- Android ---
    so_filename: str  # e.g. "libciris_verify_ffi.so" or "libciris_persist.so"
    # ABIs this library publishes Android binaries for. The tarball layout
    # is android/{abi}/{so_filename} for each entry in this list.
    abis: List[str] = field(default_factory=lambda: ["arm64-v8a", "x86_64", "armeabi-v7a"])
    # Whether the GitHub release publishes a Chaquopy-shaped Android wheels
    # tarball (`{prefix}-v{version}-android-wheels.tar.gz`) containing one
    # `*-cp310-abi3-android_24_{abi}.whl` per supported ABI. When True the
    # tarball is downloaded and its wheels are dropped into
    # apps/android/wheels/ so Chaquopy's `--find-links wheels` resolves
    # them at gradle build time, and the matching `install "{pkg}==X"` pin in
    # apps/android/build.gradle is rewritten (or activated). Required
    # for PyO3 libs whose Python module has to be `import`-able from the
    # agent (persist/edge/lens) — vs. ctypes-FFI libs whose .so is loaded
    # directly via JNI (verify), which don't need this.
    has_android_wheels: bool = False
    # Fetch the Chaquopy-shaped Android wheels from PyPI rather than a GitHub
    # release tarball. ciris-server publishes per-ABI android_24 wheels to PyPI
    # and does NOT publish an `-android-wheels.tar.gz` release asset, so the
    # release-tarball path silently finds nothing for it.
    android_wheels_from_pypi: bool = False
    # Whether the lib ships loose per-ABI .so files for apps/android/src/
    # main/jniLibs/. False for wheel-only libs: the wheel already carries its
    # own .so, and there is no `-android.tar.gz` release asset to fetch.
    has_jni_libs: bool = True

    # --- iOS ---
    framework_name: str = ""  # e.g. "CIRISVerify"
    ffi_lib_name: str = ""  # e.g. "libciris_verify_ffi"
    # Paths within the iOS tarball
    device_dir: str = "ios-device"  # or "ios/aarch64-apple-ios"
    simulator_dir: str = "ios-simulator"  # or "ios/aarch64-apple-ios-sim"
    dylib_filename: str = ""  # e.g. "libciris_verify_ffi.dylib" or "ciris_persist.abi3.so"

    # --- Shared ---
    # PyO3 modules expose Python imports (iOS: app_packages_native + .fwork
    # redirect; Android: Chaquopy wheel); ctypes FFI libs load via
    # xcframework embedding (iOS) / direct JNI (Android).
    is_pyo3: bool = False
    # Whether this lib has an in-tree adapter under ciris_adapters/. When
    # True, the wheel's .py / .pyi files are extracted into
    # ciris_adapters/{adapter_name}/ffi_bindings/ and __version__ is bumped.
    has_adapter: bool = True
    adapter_name: Optional[str] = None  # defaults to bindings_package
    # When set, a 404 on the release/asset download is reported as PENDING
    # with this actionable message ({version}/{platform} are interpolated)
    # instead of a generic download failure. Used for libs whose upstream
    # has not started publishing GitHub release artifacts yet (lens).
    release_pending_note: Optional[str] = None


_LENS_PENDING_NOTE = (
    "CIRISLensCore release artifacts pending (see CIRISAgent#866 thread).\n"
    "  CIRISLensCore currently publishes to PyPI only (linux x86_64/aarch64 +\n"
    "  macOS arm64 wheels) — no GitHub release tarballs for Android/iOS yet.\n"
    "  The upstream release-artifact ask has been filed. Re-run this tool once\n"
    "  {tarball} lands on https://github.com/CIRISAI/CIRISLensCore/releases."
)


# Library definitions — add new libs here.
LIBS: Dict[str, SubstrateLib] = {
    "verify": SubstrateLib(
        name="verify",
        github_repo="CIRISAI/CIRISVerify",
        pypi_package="ciris-verify",
        tarball_prefix="ciris-verify",
        bindings_package="ciris_verify",
        so_filename="libciris_verify_ffi.so",
        abis=["arm64-v8a", "x86_64", "armeabi-v7a"],
        framework_name="CIRISVerify",
        ffi_lib_name="libciris_verify_ffi",
        device_dir="ios/aarch64-apple-ios",
        simulator_dir="ios/aarch64-apple-ios-sim",
        dylib_filename="libciris_verify_ffi.dylib",
        has_adapter=True,
        adapter_name="ciris_verify",
    ),
    "persist": SubstrateLib(
        name="persist",
        github_repo="CIRISAI/CIRISPersist",
        pypi_package="ciris-persist",
        tarball_prefix="ciris-persist",
        bindings_package="ciris_persist",
        so_filename="libciris_persist.so",
        # CIRISPersist ships all 3 ABIs as of v2.0.6 (CIRISPersist#97 —
        # armeabi-v7a wheel added; v2.0.5 was arm64-v8a + x86_64 only).
        abis=["arm64-v8a", "x86_64", "armeabi-v7a"],
        # Persist's PyO3 module must be `import ciris_persist`-able from the
        # agent (the entire 2.9.0 persist substrate lives behind this import).
        # The release publishes `ciris-persist-v{ver}-android-wheels.tar.gz`
        # containing the Chaquopy-shaped wheels for that purpose.
        has_android_wheels=True,
        framework_name="CIRISPersist",
        ffi_lib_name="ciris_persist",
        device_dir="ios-device",
        simulator_dir="ios-simulator",
        dylib_filename="ciris_persist.abi3.so",  # PyO3 module, not ctypes FFI
        is_pyo3=True,  # Loads via Python import, not xcframework
        has_adapter=False,
    ),
    "edge": SubstrateLib(
        name="edge",
        github_repo="CIRISAI/CIRISEdge",
        pypi_package="ciris-edge",
        tarball_prefix="ciris-edge",
        bindings_package="ciris_edge",
        so_filename="libciris_edge.so",
        # CIRISEdge 1.0+ ships all three Android ABIs in the wheels tarball.
        abis=["arm64-v8a", "x86_64", "armeabi-v7a"],
        # The agent's `init_edge_runtime` imports `ciris_edge` directly, so
        # the Chaquopy-shaped wheels MUST land in apps/android/wheels/ —
        # otherwise the Android-bundled Python raises "ciris-edge not
        # importable but is REQUIRED for 2.9.4+" at boot and
        # `/v1/federation/identity` returns 503 to the UI.
        has_android_wheels=True,
        framework_name="CIRISEdge",
        ffi_lib_name="ciris_edge",
        # Tarball layout matches persist (CIRISEdge v1.1.5):
        #   ios-device/ciris_edge.abi3.so
        #   ios-simulator/ciris_edge.abi3.so
        device_dir="ios-device",
        simulator_dir="ios-simulator",
        dylib_filename="ciris_edge.abi3.so",  # PyO3 module, not ctypes FFI
        is_pyo3=True,  # Loads via Python import, not xcframework
        has_adapter=False,
    ),
    "lens": SubstrateLib(
        name="lens",
        github_repo="CIRISAI/CIRISLensCore",
        pypi_package="ciris-lens-core",
        tarball_prefix="ciris-lens-core",
        bindings_package="ciris_lens_core",
        so_filename="libciris_lens_core.so",
        abis=["arm64-v8a", "x86_64", "armeabi-v7a"],
        # Fourth substrate leg (2.9.6 — CIRISAgent#866/#857): the
        # observability orchestrator. PyO3 abi3 module like persist/edge —
        # the agent imports `ciris_lens_core` directly, so once upstream
        # ships `ciris-lens-core-v{ver}-android-wheels.tar.gz` the wheels go
        # into apps/android/wheels/ and the (currently commented)
        # `install "ciris-lens-core==X"` gradle pin gets activated.
        has_android_wheels=True,
        framework_name="CIRISLensCore",
        ffi_lib_name="ciris_lens_core",
        device_dir="ios-device",
        simulator_dir="ios-simulator",
        dylib_filename="ciris_lens_core.abi3.so",  # PyO3 module, not ctypes FFI
        is_pyo3=True,
        has_adapter=False,
        # CIRISLensCore publishes NO GitHub release artifacts yet (PyPI
        # only). Until the upstream ask lands, downloads 404 and this entry
        # reports PENDING with the actionable note below instead of a
        # generic download failure.
        release_pending_note=_LENS_PENDING_NOTE,
    ),
    # ── ciris-server ────────────────────────────────────────────────────
    # THE substrate entry point. The trio (persist / edge / lens-core) is no
    # longer fetched directly by this repo — it arrives transitively through
    # ciris-server, which ships every wheel the agent needs.
    #
    # This entry exists because its ABSENCE cost a day. `apps/android/
    # build.gradle` carries an EXACT pin, `install "ciris-server==X"`, which no
    # tool updated: bumping the requirements.txt floor to 0.5.146 left the pin
    # at 0.5.138, so every APK shipped a wheel eight releases stale. The node
    # fold on-device therefore ran pre-fix code while the host ran the fix, and
    # a whole diagnosis was conducted against that stale runtime.
    #
    # Android wheels come from PyPI (per-ABI android_24_*), NOT from a GitHub
    # release tarball — CIRISServer publishes only target-triple server
    # binaries as release assets.
    "server": SubstrateLib(
        name="server",
        github_repo="CIRISAI/CIRISServer",
        pypi_package="ciris-server",
        tarball_prefix="ciris-server",
        bindings_package="ciris_server",
        so_filename="",  # no jniLibs leg — the wheel carries its own .so
        has_android_wheels=True,
        android_wheels_from_pypi=True,
        has_jni_libs=False,
        is_pyo3=True,
        has_adapter=False,
        # #1011 — the iOS leg. Unlike its three PyO3 siblings, CIRISServer's
        # module is an IN-PACKAGE SUBMODULE: pyproject declares
        # `module-name = "ciris_server._native"` and the `#[pymodule] fn _native`
        # exports `PyInit__native`. A slice named `ciris_server.abi3.so` would
        # need `PyInit_ciris_server`, which does not exist — so the published
        # file must be `_native.abi3.so`, and the framework name derived from it
        # is `ciris_server._native`, which is what embed_native_frameworks.sh
        # computes from the same path.
        dylib_filename="_native.abi3.so",
        device_dir="ios-device",
        simulator_dir="ios-simulator",
        framework_name="",  # PyO3 module — no xcframework leg
    ),
    # Future:
    # "nodecore": SubstrateLib(...),
}


def run_cmd(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    print(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def get_pinned_version(pypi_package: str) -> Optional[str]:
    """Extract the pinned version floor from requirements.txt."""
    req_file = REPO_ROOT / "requirements.txt"
    if not req_file.exists():
        return None
    for line in req_file.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith(pypi_package):
            # Accept both floor pins (`ciris-verify>=10.3.0`) and exact pins
            # (`ciris-server==0.5.172`). ciris-server uses `==` in lockstep with
            # the Android build.gradle pin; without matching `==` this returned
            # None and the tool silently SKIPPED the server leg.
            match = re.match(rf"{re.escape(pypi_package)}\s*(?:==|>=)(\d+\.\d+\.\d+)", stripped)
            if match:
                return match.group(1)
    return None


def pin_requirement_line(req_text: str, pypi_package: str, version: str, note: str) -> str:
    """Rewrite the exact pin for `pypi_package`, keeping its history.

    The line becomes ``{pkg}=={version}  # {note}. Previously: {old note}``. No
    regex replacement is involved: a substitution template that splices a
    version starting with a digit after a backreference (``r"\\1" + "0.5.226"``)
    is read as group 10, which silently deletes the prefix. The 0.5.226 re-pin
    of #1262 shipped a line that had lost ``ciris-server==0.5.226  #`` the same
    way (there by an operator-precedence slip in a hand edit), and pip refused
    the whole file. Raises when there is no exact pin to rewrite, and verifies
    the result before returning it.
    """
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"not an X.Y.Z version: {version!r}")
    prefix = f"{pypi_package}=="
    lines = req_text.split("\n")
    hits = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    if len(hits) != 1:
        raise ValueError(f"expected exactly one `{prefix}` line in requirements.txt, found {len(hits)}")
    i = hits[0]
    old = lines[i]
    old_note = old.split("  # ", 1)[1].strip() if "  # " in old else old[len(prefix) :].strip()
    note = note.strip().rstrip(".")
    lines[i] = f"{prefix}{version}  # {version} {note}. Previously: {old_note}"
    rewritten = "\n".join(lines)
    if get_pinned_version_from_text(rewritten, pypi_package) != version:
        raise ValueError(f"rewritten requirements.txt does not pin {pypi_package}=={version}")
    return rewritten


def get_pinned_version_from_text(req_text: str, pypi_package: str) -> Optional[str]:
    for line in req_text.splitlines():
        match = re.match(rf"{re.escape(pypi_package)}\s*(?:==|>=)(\d+\.\d+\.\d+)", line.strip())
        if match:
            return match.group(1)
    return None


#: --release-tag: download from this tag instead of ``v{version}`` (a prerelease such as ``test-0.6.0-<sha>``, whose
#: assets carry the version in their names as a release does). None = the release tag of the version.
RELEASE_TAG_OVERRIDE: Optional[str] = None


def _release_tag(version: str) -> str:
    return RELEASE_TAG_OVERRIDE or f"v{version}"


def download_release_tarball(lib: SubstrateLib, version: str, platform_suffix: str, dest_dir: Path) -> Optional[Path]:
    """Download a platform tarball from the GitHub Release.

    Tries both `{prefix}-v{version}-{platform}.tar.gz` and
    `{prefix}-{version}-{platform}.tar.gz` (release-asset naming conventions
    vary between repos).
    """
    tag = _release_tag(version)
    patterns = [
        f"{lib.tarball_prefix}-v{version}-{platform_suffix}.tar.gz",
        f"{lib.tarball_prefix}-{version}-{platform_suffix}.tar.gz",
    ]
    for pattern in patterns:
        print(f"  Trying {pattern}...")
        run_cmd(
            [
                "gh",
                "release",
                "download",
                tag,
                "--repo",
                lib.github_repo,
                "--pattern",
                pattern,
                "--dir",
                str(dest_dir),
            ],
            check=False,
        )
        for f in dest_dir.iterdir():
            if f.suffix == ".gz" and platform_suffix in f.name.lower():
                print(f"  Downloaded: {f.name}")
                return f
    return None


def verify_tarball_checksum(lib: SubstrateLib, version: str, tarball: Path, skip: bool = False) -> bool:
    """Verify a downloaded tarball against the release's SHA256SUMS asset.

    Best-effort: releases that don't publish a SHA256SUMS asset (or whose
    SHA256SUMS has no entry for this tarball) skip verification with a note.
    A present-but-mismatching checksum is a hard failure.
    """
    if skip:
        print("  (checksum verification skipped via --skip-checksums)")
        return True
    tag = _release_tag(version)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        run_cmd(
            [
                "gh",
                "release",
                "download",
                tag,
                "--repo",
                lib.github_repo,
                "--pattern",
                "SHA256SUMS",
                "--dir",
                str(tmp_path),
            ],
            check=False,
        )
        sums_file = tmp_path / "SHA256SUMS"
        if not sums_file.exists():
            print(f"  (no SHA256SUMS asset on {lib.github_repo} {tag} — skipping checksum verification)")
            return True
        expected: Optional[str] = None
        for line in sums_file.read_text().splitlines():
            parts = line.split()
            # `sha256sum` format: "<hex>  <name>" (binary mode prefixes '*')
            if len(parts) >= 2 and parts[-1].lstrip("*") == tarball.name:
                expected = parts[0]
                break
        if expected is None:
            print(f"  (SHA256SUMS has no entry for {tarball.name} — skipping checksum verification)")
            return True
        return _has_sum(tarball, expected)


def _has_sum(tarball: Path, expected: str) -> bool:
    actual = hashlib.sha256(tarball.read_bytes()).hexdigest()
    if actual != expected.strip().lower():
        print(f"  ERROR: SHA256 mismatch for {tarball.name}")
        print(f"    expected {expected}")
        print(f"    actual   {actual}")
        return False
    print(f" [OK] SHA256 verified: {tarball.name}")
    return True


def _report_download_failure(lib: SubstrateLib, version: str, platform_suffix: str) -> UpdateStatus:
    """Print the right failure message for a missing release tarball."""
    if lib.release_pending_note:
        tarball = f"{lib.tarball_prefix}-v{version}-{platform_suffix}.tar.gz"
        print(f"\n  PENDING: {lib.release_pending_note.format(tarball=tarball)}")
        return UpdateStatus.PENDING
    print(f"  ERROR: Failed to download {platform_suffix} tarball for {lib.name} v{version}")
    return UpdateStatus.FAILED


# ---------------------------------------------------------------------------
# Android
# ---------------------------------------------------------------------------


def install_jni_libs(lib: SubstrateLib, extract_dir: Path) -> bool:
    """Copy per-ABI .so files from extracted tarball into the Android app.

    Tarball layout: ``android/{abi}/{so_filename}``.
    Destination:    ``apps/android/src/main/jniLibs/{abi}/{so_filename}``.
    """
    print(f"\n  Installing JNI libs for {lib.name}...")
    any_installed = False
    for abi in lib.abis:
        src = extract_dir / "android" / abi / lib.so_filename
        if not src.exists():
            # Try with no leading 'android/' wrapper too — older tarballs
            # occasionally shipped flat.
            alt = extract_dir / abi / lib.so_filename
            if alt.exists():
                src = alt
            else:
                # Versioned top-dir wrapper (lens-core 1.0.1 pattern:
                # `{prefix}-v{ver}-android/{abi}/{so}`): probe any single
                # child directory that contains the ABI layout.
                wrapped = [
                    d / abi / lib.so_filename
                    for d in extract_dir.iterdir()
                    if d.is_dir() and (d / abi / lib.so_filename).exists()
                ]
                if wrapped:
                    src = wrapped[0]
                else:
                    print(f"  {abi}: MISSING ({src.relative_to(extract_dir)}) — skipping")
                    continue

        dest_dir = JNI_LIBS_DIR / abi
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / lib.so_filename
        shutil.copy2(src, dest)
        size_mb = dest.stat().st_size / 1024 / 1024
        print(f"  {abi}: {dest.relative_to(REPO_ROOT)} ({size_mb:.1f}MB)")
        any_installed = True

    if not any_installed:
        print(f"  ERROR: No JNI libs installed for {lib.name}")
        return False
    return True


def _install_android_wheels_from_pypi(lib: SubstrateLib, version: str) -> bool:
    """Pull per-ABI `android_24_*` wheels for `lib` straight from PyPI.

    ciris-server publishes its Chaquopy-shaped Android wheels to PyPI, not as a
    GitHub release asset. The release-tarball path finds nothing for it and
    returns a warning, which is how `apps/android/build.gradle` sat at an
    exact pin of ciris-server==0.5.138 while requirements.txt moved to 0.5.146:
    a SIXTH copy of a version that is supposed to have one source, and the only
    one no tool was updating. Every APK built from it shipped the stale wheel,
    so the node fold on-device ran eight releases behind the agent.

    PyPI publishes the sdist/wheel index per version, so the version is not
    discovered here — it comes from requirements.txt like every other lib.
    """
    import json as _json
    import urllib.request as _url

    url = f"https://pypi.org/pypi/{lib.pypi_package}/{version}/json"
    try:
        with _url.urlopen(url, timeout=60) as r:
            meta = _json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR: PyPI metadata for {lib.pypi_package}=={version}: {e}")
        return False

    android = [u for u in meta.get("urls", []) if "android_" in u["filename"]]

    # A NONEMPTY SET IS NOT A COMPLETE SET.
    #
    # Staging the downloads made a transient network failure harmless, but it did
    # not cover the other way to end up with a partial shipped set: an upstream
    # release that publishes SOME of the ABIs. `if not android` passes on one
    # wheel out of three, and the run would then prune the complete old set,
    # install the published subset, bump the gradle pin and report success —
    # shipping an APK that has no native module for the missing ABIs and fails at
    # import time on those devices, not at build time here.
    #
    # The wheel tag spells ABIs with underscores (`android_24_arm64_v8a`) where
    # `lib.abis` uses hyphens (`arm64-v8a`), so compare on a normalised form.
    published = {a for a in lib.abis if any(a.replace("-", "_") in u["filename"] for u in android)}
    missing = [a for a in lib.abis if a not in published]
    if android and missing:
        print(
            f"  ERROR: {lib.pypi_package}=={version} publishes Android wheels for "
            f"{sorted(published)} but NOT for {missing}.\n"
            f"         The app enables all of {lib.abis}, so installing this subset would\n"
            f"         ship an APK that fails at import on the missing ABI(s). The live\n"
            f"         wheels were NOT modified — this is an upstream release gap, so open\n"
            f"         an issue against {lib.github_repo} rather than shipping partial."
        )
        return False

    if not android:
        print(
            f"  ERROR: {lib.pypi_package}=={version} publishes NO android_* wheels on PyPI.\n"
            f"         The substrate trio reaches this repo only through ciris-server, so a\n"
            f"         missing ABI wheel is an upstream release gap — open an issue against\n"
            f"         {lib.github_repo} rather than vendoring a wheel by hand."
        )
        return False

    WHEELS_DIR.mkdir(parents=True, exist_ok=True)
    wheel_prefix = lib.pypi_package.replace("-", "_") + "-"

    # STAGE EVERY ABI BEFORE TOUCHING THE LIVE SET.
    #
    # This used to prune the old wheels first and then download the new ones one
    # at a time, returning False on the first failure. `WHEELS_DIR` is
    # `apps/android/wheels` — a SHIPPED directory in the checkout, not a cache —
    # so a network blip on the second of three ABIs left the tree with the old
    # wheels deleted and the new set incomplete. There is no recovery path from
    # inside the tool: the pruned wheels came from PyPI and the run has already
    # failed. Worse, the caller turned that False into a warning and still
    # reported SUCCESS, so a half-populated wheels directory was a green run.
    #
    # Downloading into a temp dir first makes the failure harmless: if any ABI
    # does not land, the live directory has not been touched at all and the
    # existing (older, consistent) set still builds.
    staged: dict[str, pathlib.Path] = {}
    with tempfile.TemporaryDirectory(prefix="ciris-android-wheels-") as tmp:
        tmpdir = pathlib.Path(tmp)
        for u in android:
            live = WHEELS_DIR / u["filename"]
            if live.exists() and live.stat().st_size == u.get("size", -1):
                print(f"  {live.relative_to(REPO_ROOT)} (cached)")
                continue
            dest = tmpdir / u["filename"]
            try:
                with _url.urlopen(u["url"], timeout=600) as r, open(dest, "wb") as f:
                    shutil.copyfileobj(r, f)
            except Exception as e:  # noqa: BLE001
                print(
                    f"  ERROR downloading {u['filename']}: {e}\n"
                    f"         The live wheels in {WHEELS_DIR.relative_to(REPO_ROOT)} were NOT modified."
                )
                return False

            # A truncated download is a valid file of the wrong length, and
            # Chaquopy would fail on it at APK build time rather than here.
            expected = u.get("size")
            if expected is not None and dest.stat().st_size != expected:
                print(
                    f"  ERROR: {u['filename']} is {dest.stat().st_size} bytes, expected {expected}.\n"
                    f"         The live wheels in {WHEELS_DIR.relative_to(REPO_ROOT)} were NOT modified."
                )
                return False
            staged[u["filename"]] = dest
            print(f"  staged {u['filename']} ({dest.stat().st_size / 1024 / 1024:.1f}MB)")

        # Every ABI is present and the right size. Only now is the live set
        # allowed to change.
        for stale in WHEELS_DIR.glob(f"{wheel_prefix}*.whl"):
            if version not in stale.name:
                stale.unlink()
                print(f"  pruned stale wheel: {stale.name}")
        for name, src in staged.items():
            shutil.move(str(src), str(WHEELS_DIR / name))
            print(f"  {(WHEELS_DIR / name).relative_to(REPO_ROOT)}")

    print(f"  {len(android)} Android wheel(s) from PyPI for {lib.pypi_package}=={version}")
    return True


def install_android_wheels(lib: SubstrateLib, version: str, skip_checksums: bool = False) -> bool:
    """Download `*-android-wheels.tar.gz` and drop wheels into wheels dir.

    Each wheel inside the tarball is Chaquopy-shaped — `cp310-…-
    android_24_{abi}` — and includes both `__init__.py` and the per-ABI
    `*.so` so `pip install` via Chaquopy's `--find-links wheels` resolves
    cleanly. Wheels for older versions of the same lib are pruned so
    Chaquopy doesn't try to satisfy a new pin from a stale candidate.
    """
    if not lib.has_android_wheels:
        return True
    print(f"\n  Installing Android wheels for {lib.name}...")
    if lib.android_wheels_from_pypi:
        return _install_android_wheels_from_pypi(lib, version)
    tag = _release_tag(version)
    pattern = f"{lib.tarball_prefix}-v{version}-android-wheels.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        dl_dir = Path(tmp)
        run_cmd(
            [
                "gh",
                "release",
                "download",
                tag,
                "--repo",
                lib.github_repo,
                "--pattern",
                pattern,
                "--dir",
                str(dl_dir),
            ],
            check=False,
        )
        tarball = next((p for p in dl_dir.iterdir() if p.name == pattern), None)
        if not tarball:
            print(f"  WARNING: no {pattern} on the release; skipping wheels install")
            return False

        if not verify_tarball_checksum(lib, version, tarball, skip=skip_checksums):
            return False

        extract_dir = dl_dir / "extracted"
        extract_dir.mkdir()
        run_cmd(["tar", "-xzf", str(tarball), "-C", str(extract_dir)])

        WHEELS_DIR.mkdir(parents=True, exist_ok=True)
        # Prune older wheels for this package so Chaquopy doesn't see two
        # candidates. Wheel naming convention is `{pkg}-{version}-…whl`,
        # where {pkg} is the wheel-distribution name (underscored, e.g.
        # `ciris_persist` for `ciris-persist`).
        wheel_prefix = lib.pypi_package.replace("-", "_") + "-"
        for stale in WHEELS_DIR.glob(f"{wheel_prefix}*.whl"):
            if version not in stale.name:
                stale.unlink()
                print(f"  pruned stale wheel: {stale.name}")

        installed = 0
        for src in extract_dir.rglob("*.whl"):
            dest = WHEELS_DIR / src.name
            shutil.copy2(src, dest)
            size_mb = dest.stat().st_size / 1024 / 1024
            print(f"  {dest.relative_to(REPO_ROOT)} ({size_mb:.1f}MB)")
            installed += 1
        if installed == 0:
            print("  WARNING: tarball had no wheels inside")
            return False
    return True


def update_gradle_pin(lib: SubstrateLib, version: str) -> None:
    """Pin ``install "{pkg}==X"`` in apps/android/build.gradle.

    Chaquopy resolves the substrate wheels from wheels/ via --find-links;
    the gradle pin MUST match the wheel version dropped there or the build
    falls back to a stale candidate / fails resolution (version skew breaks
    cohabitation — CIRISEdge#16/#43 etc.). Three cases:

      - active ``install "pkg==X"`` line   -> rewrite the version
      - commented ``// install "pkg==X"``  -> uncomment + pin (fires the
        first time upstream ships Android wheels, e.g. ciris-lens-core)
      - no line at all                      -> insert after the last
        ``install "ciris-*"`` line with an explanatory comment

    Only called after the wheels actually landed in wheels/, so an
    activated pin is always satisfiable at gradle build time.
    """
    if not lib.has_android_wheels:
        return
    if not ANDROID_BUILD_GRADLE.exists():
        print(f"  WARNING: {ANDROID_BUILD_GRADLE.relative_to(REPO_ROOT)} not found; gradle pin not updated")
        return

    pkg = lib.pypi_package
    text = ANDROID_BUILD_GRADLE.read_text()
    pin_line = f'install "{pkg}=={version}"'
    active_re = re.compile(rf'^(?P<indent>[ \t]*)install "{re.escape(pkg)}==[^"]*"', re.MULTILINE)
    commented_re = re.compile(rf'^(?P<indent>[ \t]*)//[ \t]*install "{re.escape(pkg)}==[^"]*"', re.MULTILINE)

    if active_re.search(text):
        new_text = active_re.sub(lambda m: f'{m.group("indent")}{pin_line}', text)
        action = "updated"
    elif commented_re.search(text):
        new_text = commented_re.sub(lambda m: f'{m.group("indent")}{pin_line}', text)
        action = "ACTIVATED (uncommented — upstream Android wheels have landed)"
    else:
        # Insert after the last existing ciris-* install line (active or
        # commented) so the substrate pins stay grouped together.
        anchor_re = re.compile(r'^[ \t]*(?://[ \t]*)?install "ciris-[^"]*"[^\n]*$', re.MULTILINE)
        anchors = list(anchor_re.finditer(text))
        if not anchors:
            print(f'  WARNING: no `install "ciris-*"` anchor in build.gradle; ' f"add `{pin_line}` manually")
            return
        last = anchors[-1]
        indent_match = re.match(r"[ \t]*", last.group(0))
        indent = indent_match.group(0) if indent_match else "                "
        insertion = (
            f"\n{indent}// {pkg} wheels land in wheels/ via"
            f"\n{indent}// tools/update_substrate_libs.py; pin MUST match"
            f"\n{indent}// requirements.txt (version skew breaks cohabitation)."
            f"\n{indent}{pin_line}"
        )
        new_text = text[: last.end()] + insertion + text[last.end() :]
        action = "added"

    if new_text != text:
        ANDROID_BUILD_GRADLE.write_text(new_text)
        print(f"  gradle pin {action}: `{pin_line}` in {ANDROID_BUILD_GRADLE.relative_to(REPO_ROOT)}")
    else:
        print(f"  gradle pin already `{pin_line}`")


def update_python_bindings_android(lib: SubstrateLib, version: str) -> bool:
    """Extract the wheel's Python bindings into the agent's adapter dir.

    Only runs when ``lib.has_adapter`` is True. The agent-side
    ``ciris_adapters/{adapter_name}/ffi_bindings/`` location is shared across
    platforms (only the .so changes per platform).
    """
    if not lib.has_adapter or not lib.adapter_name:
        print(f"\n  Skipping Python bindings for {lib.name} (no in-tree adapter)")
        return True

    print(f"\n  Updating Python bindings from PyPI ({lib.pypi_package}=={version})...")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        run_cmd(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                f"{lib.pypi_package}=={version}",
                "--no-deps",
                "-d",
                str(tmpdir),
            ],
            check=False,
        )

        wheel = next((f for f in tmpdir.iterdir() if f.suffix == ".whl"), None)
        if not wheel:
            print(f"  WARNING: No wheel found for {lib.pypi_package}=={version}")
            return False
        print(f"  Downloaded: {wheel.name}")

        # Agent-managed __init__.py / client.py are skipped — the agent ships
        # enhanced versions; only their __version__ is bumped by
        # update_version_string() below.
        agent_managed = {"__init__.py", "client.py"}

        pkg_dir = REPO_ROOT / "ciris_adapters" / lib.adapter_name / "ffi_bindings"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(wheel, "r") as zf:
            for name in zf.namelist():
                if not name.startswith(f"{lib.bindings_package}/"):
                    continue
                if not (name.endswith(".py") or name.endswith(".pyi")):
                    continue
                basename = Path(name).name
                if basename in agent_managed:
                    print(f"  -> {basename} (SKIPPED — agent-managed enhanced version)")
                    continue
                (pkg_dir / basename).write_bytes(zf.read(name))
                print(f"  -> {basename}")

        # py.typed marker so mypy picks up the .pyi stubs.
        (pkg_dir / "py.typed").touch()

    return True


def update_version_string(lib: SubstrateLib, version: str, include_ios_copy: bool) -> None:
    """Update ``__version__`` in the adapter's ffi_bindings/__init__.py.

    When ``include_ios_copy`` is True the iOS Resources mirror of the adapter
    __init__ is bumped too (Android doesn't keep a per-platform mirror).
    """
    if not lib.has_adapter or not lib.adapter_name:
        return

    agent_init = REPO_ROOT / "ciris_adapters" / lib.adapter_name / "ffi_bindings" / "__init__.py"
    if agent_init.exists():
        content = agent_init.read_text()
        new_content = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{version}"', content)
        if new_content != content:
            agent_init.write_text(new_content)
            print(f"  Updated __version__ in {agent_init.relative_to(REPO_ROOT)}")

    if not include_ios_copy:
        return

    ios_init = (
        IOS_RESOURCES_DIR
        / "app"
        / "ciris_adapters"
        / (lib.adapter_name or lib.bindings_package)
        / "ffi_bindings"
        / "__init__.py"
    )
    if ios_init.exists():
        content = ios_init.read_text()
        new_content = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{version}"', content)
        if new_content != content:
            ios_init.write_text(new_content)
            print("  Updated __version__ in iOS Resources copy")


def verify_so_version(lib: SubstrateLib, version: str) -> bool:
    """Verify each per-ABI .so embeds the expected version string.

    Best-effort ``strings`` grep. A library that doesn't embed its version
    literally won't fail the run; it just won't print a ✓.
    """
    all_ok = True
    for abi in lib.abis:
        so = JNI_LIBS_DIR / abi / lib.so_filename
        if not so.exists():
            print(f" [FAIL] {lib.name}/{abi}: {lib.so_filename} missing")
            all_ok = False
            continue
        result = subprocess.run(["strings", str(so)], capture_output=True, text=True)
        if any(line.strip() == version for line in result.stdout.splitlines()):
            print(f" [OK] {lib.name}/{abi}: {lib.so_filename} embeds v{version}")
        else:
            # Some libs don't include a literal version string in the .so —
            # don't fail solely on that. Report it and move on.
            print(
                f"  ? {lib.name}/{abi}: {lib.so_filename} does not contain "
                f"literal '{version}' (may be normal — verify the build "
                f"contract before relying on this)"
            )
    return all_ok


def update_lib_android(
    lib: SubstrateLib, version: str, skip_bindings: bool = False, skip_checksums: bool = False
) -> UpdateStatus:
    """Full Android update flow for a single library."""
    print(f"\n{'='*60}")
    print(f"  Updating {lib.name} to v{version} (Android)")
    print(f"  Repo: {lib.github_repo}")
    print(f"{'='*60}")

    # Wheel-only libs (ciris-server) publish no `-android.tar.gz`; their .so
    # rides inside the Chaquopy wheel. Attempting the jniLibs download first
    # made the whole update FAIL before it ever reached the wheels step.
    if lib.has_jni_libs:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)

            tarball = download_release_tarball(lib, version, "android", dl_dir)
            if not tarball:
                return _report_download_failure(lib, version, "android")

            if not verify_tarball_checksum(lib, version, tarball, skip=skip_checksums):
                return UpdateStatus.FAILED

            extract_dir = dl_dir / "extracted"
            extract_dir.mkdir()
            run_cmd(["tar", "-xzf", str(tarball), "-C", str(extract_dir)])

            if not install_jni_libs(lib, extract_dir):
                return UpdateStatus.FAILED

    # Chaquopy-shaped Android wheels go into apps/android/wheels/ for
    # PyO3 libs the agent has to `import` from Python (separate release
    # asset). Failure here is non-fatal so a transient gh / network blip
    # doesn't trash the run, but logged loudly. The gradle pin is only
    # touched when the wheels actually landed.
    if lib.has_android_wheels:
        if install_android_wheels(lib, version, skip_checksums=skip_checksums):
            update_gradle_pin(lib, version)
        else:
            # NOT a warning-and-carry-on. This was non-fatal on the theory that a
            # transient blip should not trash the run, but the run has nothing
            # left to accomplish: the gradle pin is deliberately not bumped, so
            # the tool would exit SUCCESS having moved requirements.txt while
            # apps/android stayed on the old version — the exact four-site skew
            # `tools/dev/check_version_alignment.py` exists to fail on. Reporting
            # success for a state a later gate rejects just moves the discovery.
            print(
                f"  ERROR: android wheels NOT installed for {lib.name}; the Chaquopy "
                f"import path would be broken, so the gradle pin was left at its old "
                f"version and this update is being reported as FAILED. Re-run to retry."
            )
            return UpdateStatus.FAILED

    if not skip_bindings:
        # Same reasoning as the iOS side: the .so is already in place, so a
        # wrapper that failed to refresh is a mixed install, not a warning.
        if not update_python_bindings_android(lib, version):
            print(
                f"  ERROR: Android python bindings NOT updated for {lib.name}; the .so is "
                f"new but the wrapper is not. Reporting FAILED rather than verifying a "
                f"mixed install — re-run to retry."
            )
            return UpdateStatus.FAILED
        update_version_string(lib, version, include_ios_copy=False)

    return UpdateStatus.SUCCESS


# ---------------------------------------------------------------------------
# iOS
# ---------------------------------------------------------------------------


_PLIST_SHORT_VERSION_RE = re.compile(
    r"^(?P<indent>[ \t]*)<key>CFBundleShortVersionString</key><string>(?P<v>[^<]+)</string>[ \t]*$",
    re.MULTILINE,
)


def repair_xcframework_info_plists() -> int:
    """Idempotently add a missing CFBundleVersion key to every XCFramework's
    inner framework Info.plist under apps/ios/Frameworks/.

    Apple App Store validation (error 90056) requires every framework bundle
    Info.plist to carry both CFBundleShortVersionString AND CFBundleVersion.
    This tool's plist template writes both; this function repairs any
    already-checked-in artifacts produced by older template versions so a
    single tool run produces a fully-correct tree.

    Behavior: when a plist has CFBundleShortVersionString but no
    CFBundleVersion, insert a CFBundleVersion line with the same value
    immediately after the short-version line. No-op when CFBundleVersion is
    already present (or when there is no short-version string to mirror).
    Returns the number of plists modified.
    """
    if not IOS_FRAMEWORKS_DIR.exists():
        return 0
    patched = 0
    for info_plist in sorted(IOS_FRAMEWORKS_DIR.glob("*.xcframework/*/*.framework/Info.plist")):
        text = info_plist.read_text(encoding="utf-8")
        if "<key>CFBundleVersion</key>" in text:
            continue
        m = _PLIST_SHORT_VERSION_RE.search(text)
        if not m:
            continue
        new_line = f"{m['indent']}<key>CFBundleVersion</key><string>{m['v']}</string>"
        new_text = _PLIST_SHORT_VERSION_RE.sub(
            lambda mm: mm.group(0) + "\n" + new_line,
            text,
            count=1,
        )
        info_plist.write_text(new_text, encoding="utf-8")
        rel = info_plist.relative_to(REPO_ROOT)
        print(f"  REPAIRED {rel}: added CFBundleVersion={m['v']}")
        patched += 1
    return patched


def ios_toolchain_available() -> bool:
    """XCFramework builds need macOS with xcodebuild/otool/install_name_tool."""
    return sys.platform == "darwin" and shutil.which("xcodebuild") is not None


def build_xcframework(lib: SubstrateLib, extract_dir: Path, version: str) -> bool:
    """Build XCFramework from extracted iOS tarball (ctypes FFI libs only)."""
    print(f"\n  Building {lib.framework_name}.xcframework...")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)

        for label, src_subdir, xcfw_slice in [
            ("device", lib.device_dir, "ios-arm64"),
            ("simulator", lib.simulator_dir, "ios-arm64-simulator"),
        ]:
            src_dylib = extract_dir / src_subdir / lib.dylib_filename
            if not src_dylib.exists():
                print(f"  {label}: dylib not found at {src_dylib}")
                # Try without subdirectory
                src_dylib = extract_dir / lib.dylib_filename
                if not src_dylib.exists():
                    print(f"  {label}: MISSING — skipping")
                    continue

            size_mb = src_dylib.stat().st_size / 1024 / 1024
            print(f"  {label}: using dylib ({size_mb:.1f}MB)")

            # Create framework bundle
            platform = "iPhoneOS" if label == "device" else "iPhoneSimulator"
            fw_dir = tmpdir / xcfw_slice / f"{lib.framework_name}.framework"
            fw_dir.mkdir(parents=True)
            (fw_dir / "Headers").mkdir()

            shutil.copy2(src_dylib, fw_dir / lib.framework_name)

            # Set install name
            expected_id = f"@rpath/{lib.framework_name}.framework/{lib.framework_name}"
            current = run_cmd(["otool", "-D", str(fw_dir / lib.framework_name)], check=False)
            if expected_id not in (current.stdout or ""):
                run_cmd(["install_name_tool", "-id", expected_id, str(fw_dir / lib.framework_name)])
                print(f"  {label}: set install name")
            else:
                print(f"  {label}: install name correct")

            # Info.plist
            plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key><string>{lib.framework_name}</string>
    <key>CFBundleIdentifier</key><string>ai.ciris.{lib.name}</string>
    <key>CFBundlePackageType</key><string>FMWK</string>
    <key>CFBundleShortVersionString</key><string>{version}</string>
    <key>CFBundleVersion</key><string>{version}</string>
    <key>MinimumOSVersion</key><string>16.0</string>
    <key>CFBundleSupportedPlatforms</key>
    <array><string>{platform}</string></array>
</dict>
</plist>"""
            (fw_dir / "Info.plist").write_text(plist)
            print(f"  {label}: framework prepared")

        # Build XCFramework
        fw_args: List[str] = []
        for slice_name in ["ios-arm64", "ios-arm64-simulator"]:
            fw = tmpdir / slice_name / f"{lib.framework_name}.framework"
            if fw.exists():
                fw_args.extend(["-framework", str(fw)])

        if not fw_args:
            print(f"  ERROR: No frameworks produced for {lib.framework_name}")
            return False

        xcfw_dest = IOS_FRAMEWORKS_DIR / f"{lib.framework_name}.xcframework"
        if xcfw_dest.exists():
            shutil.rmtree(xcfw_dest)

        result = run_cmd(
            ["xcodebuild", "-create-xcframework"] + fw_args + ["-output", str(xcfw_dest)],
            check=False,
        )
        if result.returncode != 0:
            print(f"  ERROR: xcodebuild failed: {result.stderr}")
            return False

        print(f"  -> XCFramework: {xcfw_dest.relative_to(REPO_ROOT)}")

        # Copy device dylib as fallback
        device_dylib = None
        for slice_name in ["ios-arm64"]:
            fw = tmpdir / slice_name / f"{lib.framework_name}.framework" / lib.framework_name
            if fw.exists():
                device_dylib = fw
                break

        if device_dylib:
            pkg_dir = IOS_RESOURCES_DIR / "app_packages" / lib.bindings_package
            pkg_dir.mkdir(parents=True, exist_ok=True)
            dest = pkg_dir / lib.dylib_filename
            shutil.copy2(device_dylib, dest)
            size_mb = dest.stat().st_size / 1024 / 1024
            print(f"  -> Fallback dylib: {dest.name} ({size_mb:.1f}MB)")

    return True


def bundle_pyo3_module(lib: SubstrateLib, extract_dir: Path) -> bool:
    """Bundle a PyO3 extension module for iOS.

    PyO3 modules load via Python's import mechanism, NOT xcframework.
    The .abi3.so goes into app_packages_native/{name}/ and a .fwork
    redirect in Resources/app_packages/{name}/ tells BeeWare's Python
    where to find the framework-wrapped binary at runtime.

    The embed_native_frameworks.sh build script converts the .so into
    a signed .framework bundle during xcodebuild.
    """
    print(f"\n  Bundling PyO3 module for {lib.name}...")

    device_so = extract_dir / lib.device_dir / lib.dylib_filename
    if not device_so.exists():
        print(f"  ERROR: {lib.dylib_filename} not found in {lib.device_dir}")
        return False

    size_mb = device_so.stat().st_size / 1024 / 1024
    print(f"  Device .so: {size_mb:.1f}MB")

    # 1. Copy to app_packages_native (embed script picks it up at build time).
    #    This is the DEVICE (iphoneos) slice — the App Store archive path.
    native_dir = IOS_APP_DIR / "app_packages_native" / lib.bindings_package
    native_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(device_so, native_dir / lib.dylib_filename)
    print(f"  -> app_packages_native/{lib.bindings_package}/{lib.dylib_filename}")

    # 1b. Copy the SIMULATOR slice to app_packages_native_sim/ so the Debug
    #     simulator build can boot the substrate too. embed_native_frameworks.sh's
    #     simulator branch converts these into ad-hoc-signed frameworks the same
    #     way it does the device slice for a Release build. Without this the
    #     simulator has no ciris_server._native and `import ciris_server` fails
    #     (falling back to a `ciris_persist` that is not bundled either).
    sim_so = extract_dir / lib.simulator_dir / lib.dylib_filename
    if sim_so.exists():
        sim_dir = IOS_APP_DIR / "app_packages_native_sim" / lib.bindings_package
        sim_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sim_so, sim_dir / lib.dylib_filename)
        sim_mb = sim_so.stat().st_size / 1024 / 1024
        print(f"  Simulator .so: {sim_mb:.1f}MB")
        print(f"  -> app_packages_native_sim/{lib.bindings_package}/{lib.dylib_filename}")
    else:
        print(f"  (no simulator slice at {lib.simulator_dir}/ — simulator boot will lack {lib.name})")

    # 2. Create .fwork redirect in Resources/app_packages
    # The framework name follows BeeWare convention: {package}.{module}.framework
    pkg_dir = IOS_RESOURCES_DIR / "app_packages" / lib.bindings_package
    pkg_dir.mkdir(parents=True, exist_ok=True)

    # Remove any bare .so (must go through framework pipeline)
    bare_so = pkg_dir / lib.dylib_filename
    if bare_so.exists():
        bare_so.unlink()

    # .fwork content: path to the framework binary inside Frameworks/
    fw_name = pyo3_framework_name(lib)
    fwork_content = f"Frameworks/{fw_name}.framework/{fw_name}"
    fwork_file = pkg_dir / f"{lib.dylib_filename.replace('.so', '.fwork')}"
    fwork_file.write_text(fwork_content)
    print(f"  -> {fwork_file.name} → {fwork_content}")

    return True


def pyo3_framework_name(lib: SubstrateLib) -> str:
    """The framework name the .fwork redirect must point at.

    Extracted so the gate can assert on THIS, not on a second copy of the
    formula. A test that recomputed the stem would agree with itself and stay
    green through a revert — the failure mode #1011 is itself an instance of.

    The stem comes from the ARTIFACT, not from the package name repeated.
    ``embed_native_frameworks.sh`` derives the framework name from the path under
    ``app_packages_native``: ``ciris_server/_native.abi3.so`` -> strip
    ``.abi3.so`` -> ``/``->``.`` -> ``ciris_server._native``. Building it here as
    ``{pkg}.{pkg}`` agreed with that only because persist, edge and lens name
    their module after their package. CIRISServer's is an in-package submodule
    (``module-name = "ciris_server._native"``, exporting ``PyInit__native``), so
    ``{pkg}.{pkg}`` yielded ``ciris_server.ciris_server`` and the redirect
    pointed at a framework that is never built.

    The failure mode is the bad one: the iOS asset exists, the refresh
    workflow's asset check passes, CI goes green, and the dangling redirect
    surfaces only at app launch on a device. Deriving the stem from the artifact
    makes both sides agree BY CONSTRUCTION rather than by both being edited
    correctly — which is what matters here, since each side is individually
    valid and only the pair was wrong. Unchanged for persist, edge and lens.
    """
    fw_stem = (
        lib.dylib_filename[: -len(".abi3.so")]
        if lib.dylib_filename.endswith(".abi3.so")
        else Path(lib.dylib_filename).stem
    )
    return f"{lib.bindings_package}.{fw_stem}"


def update_python_bindings_ios(lib: SubstrateLib, version: str) -> bool:
    """Update Python bindings into iOS Resources/app_packages from PyPI wheel."""
    print(f"\n  Updating Python bindings from PyPI ({lib.pypi_package}=={version})...")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        run_cmd(
            [sys.executable, "-m", "pip", "download", f"{lib.pypi_package}=={version}", "--no-deps", "-d", str(tmpdir)],
            check=False,
        )

        wheel = next((f for f in tmpdir.iterdir() if f.suffix == ".whl"), None)
        if not wheel and RELEASE_TAG_OVERRIDE:
            # A prerelease under test is not on PyPI. Its release carries the same version's wheels, whose Python
            # files are the same in every platform's wheel; take the iOS device wheel, else any.
            stem = lib.pypi_package.replace("-", "_")
            print(f"  {lib.pypi_package}=={version} is not on PyPI; taking its wheel from {RELEASE_TAG_OVERRIDE}")
            for pattern in (f"{stem}-{version}-*iphoneos.whl", f"{stem}-{version}-*.whl"):
                run_cmd(
                    ["gh", "release", "download", RELEASE_TAG_OVERRIDE, "--repo", lib.github_repo,
                     "--pattern", pattern, "--dir", str(tmpdir), "--skip-existing"],
                    check=False,
                )
                wheel = next((f for f in sorted(tmpdir.iterdir()) if f.suffix == ".whl"), None)
                if wheel:
                    break
        if not wheel:
            print(f"  WARNING: No wheel found for {lib.pypi_package}=={version}")
            return False

        print(f"  Downloaded: {wheel.name}")

        # Extract Python files
        pkg_dir = IOS_RESOURCES_DIR / "app_packages" / lib.bindings_package
        pkg_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(wheel, "r") as zf:
            for name in zf.namelist():
                if name.startswith(f"{lib.bindings_package}/") and (name.endswith(".py") or name.endswith(".pyi")):
                    basename = Path(name).name
                    (pkg_dir / basename).write_bytes(zf.read(name))
                    print(f"  -> {basename}")

        # Ensure py.typed marker
        (pkg_dir / "py.typed").touch()

    return True


#: A rebuild may legitimately shrink the bundle a little; losing most of it is
#: never legitimate. Set well below any real change and well above the disaster.
_ZIP_SHRINK_FLOOR = 0.75


def agent_files_the_manifest_leaves_out(names: List[str]) -> List[str]:
    """Of a bundle's entries, the agent's Python files that the canonical staging does not ship.

    The build manifest is made from that staging (tools/dev/stage_runtime.py), which leaves
    `tests/` and `examples/` out. Verify 27.7.0 refuses an install that holds Python files its
    manifest doesn't list; the bundle of 3.1.6 held three test files of the Verify adapter
    (CIRISAgent#1573).
    """
    if str(REPO_ROOT) not in sys.path:  # run as a script, `tools` is not a package on the path
        sys.path.insert(0, str(REPO_ROOT))
    from tools.dev.stage_runtime import CANONICAL_RULES

    ours = ("app/ciris_engine/", "app/ciris_adapters/")
    return sorted(
        name
        for name in names
        if name.startswith(ours) and name.endswith(".py") and CANONICAL_RULES.is_exempt(Path(name[len("app/") :]))
    )


#: Records which substrate versions the iOS bundle was actually built from.
#:
#: `Resources.zip` carries no version information — `app_packages/ciris_server/`
#: declares no `__version__`, and the `.so` embeds no version literal (the
#: updater's own probe says so). So NOTHING outside a macOS host could tell which
#: substrate iOS was shipping, and it drifted a full release behind while every
#: other platform moved. This file is the answer to "what is in there", and it is
#: tracked so any runner can check it against requirements.txt.
IOS_SUBSTRATE_LOCK = IOS_APP_DIR / "substrate.lock.json"


def write_ios_substrate_lock(lib: str, version: str) -> None:
    """Record `lib` -> `version` for the iOS bundle, preserving other libs."""
    import datetime as _dt

    data = {}
    if IOS_SUBSTRATE_LOCK.exists():
        try:
            data = json.loads(IOS_SUBSTRATE_LOCK.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
    libs = dict(data.get("libs") or {})
    libs[lib] = version
    IOS_SUBSTRATE_LOCK.write_text(
        json.dumps(
            {
                "_comment": (
                    "What the iOS Resources.zip was BUILT FROM. Written by "
                    "tools/update_substrate_libs.py --platform ios. The bundle itself "
                    "records no version, so this is the only thing a non-macOS runner "
                    "can check against requirements.txt."
                ),
                "libs": dict(sorted(libs.items())),
                "updated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"  -> substrate.lock.json: {lib}={version}")


#: Optional-dependency packages that have drawn a BLOCKING supply-chain alert
#: purely by being named in a vendored METADATA. Add only with a real alert to
#: point at — every entry costs a bundle-integrity edit (METADATA + RECORD).
_FLAGGED_EXTRA_PKGS = {"lxml"}


def prune_unsatisfiable_extras() -> int:
    """Drop optional-dependency declarations naming packages not in the bundle.

    WHY. Socket read `fonttools-4.61.1.dist-info/METADATA` in the vendored iOS
    tree, found

        Provides-Extra: lxml
        Requires-Dist: lxml>=4.0; extra == "lxml"

    and raised a **Block/High** alert: "pypi lxml is 86.0% likely malicious"
    (confidence 0.86). `lxml` is not vendored here, is in no requirements file,
    and is imported nowhere. The verdict's own notes — eval() on untrusted
    `.xml` during "parsing/translation", writes derived outputs to disk — read
    as an analysis of **fonttools** (TTX is XML), attached to the extra it
    happens to declare. A misattribution, but a blocking one.

    An `extra` is a promise that `pip install pkg[extra]` can pull something
    later. A sealed iOS bundle installs nothing at runtime, so an extra naming
    an absent package is unsatisfiable by construction: it cannot be exercised,
    only misread. Removing the declaration changes no executable byte.

    Deliberately NOT removing fonttools itself. Nothing first-party imports it,
    but it arrives under `toga_iOS`, and `Resources/app/ciris_ios/app.py` does
    `import toga` at startup — so toga is load-bearing and fonttools may be
    reached lazily for font handling. Cutting it to silence a false positive
    would risk iOS at runtime, on the platform where shipping a fix is slowest.

    SCOPED ON PURPOSE. Run unrestricted this prunes ~247 declaration lines across
    two dozen packages — correct in principle, but every edited METADATA is
    sha256'd in its sibling `RECORD`, so each one is a bundle-integrity edit on
    an artifact this tool cannot test. `_FLAGGED_EXTRA_PKGS` keeps the blast
    radius at the packages actually causing a blocking alert. Widen it
    deliberately, not by default.

    RECORD is rewritten alongside, so the bundle stays self-consistent.

    Idempotent, and re-applied on every refresh so a later substrate bump does
    not quietly reintroduce the alert.
    """
    pkgs_dir = IOS_RESOURCES_DIR / "app_packages"
    if not pkgs_dir.is_dir():
        return 0

    present = {
        d.name.split("-")[0].replace("_", "-").lower()
        for d in pkgs_dir.iterdir()
        if d.is_dir() and d.name.endswith(".dist-info")
    }
    targets = {p for p in _FLAGGED_EXTRA_PKGS if p not in present}
    if not targets:
        return 0

    extra_re = re.compile(r'^Requires-Dist:\s*([A-Za-z0-9._-]+).*;\s*extra\s*==\s*["\']([^"\']+)["\']')
    pruned = 0

    for meta in sorted(pkgs_dir.glob("*.dist-info/METADATA")):
        try:
            lines = meta.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        except OSError:
            continue

        drop_extras = {
            m.group(2)
            for line in lines
            if (m := extra_re.match(line)) and m.group(1).replace("_", "-").lower() in targets
        }
        if not drop_extras:
            continue

        # Pass 1: drop only the Requires-Dist lines naming a flagged package.
        kept = []
        for line in lines:
            m = extra_re.match(line)
            if m and m.group(2) in drop_extras and m.group(1).replace("_", "-").lower() in targets:
                pruned += 1
                continue
            kept.append(line)

        # Pass 2: retire a Provides-Extra ONLY if nothing still requires it.
        #
        # An umbrella extra like fonttools' `all` names lxml AND a dozen other
        # packages. Removing its declaration while its surviving Requires-Dist
        # lines still say `extra == "all"` leaves metadata referencing an extra
        # that no longer exists — trading a false-positive alert for a real
        # inconsistency. Only extras left with no requirements at all are dropped.
        still_used = {m.group(2) for line in kept if (m := extra_re.match(line))}
        final = []
        for line in kept:
            if (
                line.startswith("Provides-Extra:")
                and line.split(":", 1)[1].strip() in drop_extras
                and line.split(":", 1)[1].strip() not in still_used
            ):
                pruned += 1
                continue
            final.append(line)
        kept = final

        body = "".join(kept)
        meta.write_text(body, encoding="utf-8")
        _rewrite_record_entry(meta)
        print(f"  pruned unsatisfiable extras {sorted(drop_extras)} from {meta.parent.name}")

    return pruned


def _rewrite_record_entry(target: Path) -> None:
    """Refresh `target`'s line in its sibling RECORD (wheel PEP 376 format).

    A dist-info RECORD stores `path,sha256=<urlsafe-b64, unpadded>,<size>`.
    Editing METADATA without this leaves the bundle self-inconsistent, which is
    the kind of quiet breakage that surfaces much later as an install/verify
    failure rather than here.
    """
    import base64

    record = target.parent / "RECORD"
    if not record.exists():
        return

    raw = target.read_bytes()
    digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
    rel = f"{target.parent.name}/{target.name}"

    out = []
    for line in record.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True):
        if line.split(",", 1)[0] == rel:
            eol = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            out.append(f"{rel},sha256={digest},{len(raw)}{eol}")
        else:
            out.append(line)
    record.write_text("".join(out), encoding="utf-8")


def ios_legs_that_failed(results: List[Tuple[str, str, "UpdateStatus"]]) -> List[str]:
    """The iOS libraries whose update FAILED.

    Split out of `main()` so the finalisation rule is testable on its own. The
    rule it feeds is subtle enough to deserve that: `Resources.zip` is ONE tree
    that every library writes into, so a per-library SUCCESS is not permission to
    rebuild it. A leg that failed has already copied its new native module into
    that shared tree, and zipping it because a DIFFERENT library succeeded
    commits a mixed bundle — new module, stale wrapper — over a committed
    artifact. The nonzero exit afterwards does not undo that.
    """
    return [name for name, plat, status in results if plat == "ios" and status is UpdateStatus.FAILED]


def materialize_resources_tree() -> None:
    """Unpack Resources.zip into Resources/ so the refresh has something to edit.

    THE BUG THIS FIXES. `Resources.zip` is a committed artifact, but the tree it
    is built from is gitignored build output: of ~5,862 entries, `app_packages/`
    (2,741) and `python/` (1,210) are not in git. A fresh checkout has ~50 files
    there. This tool writes into `Resources/app_packages/...` and then zips the
    whole directory — so on ANY clean checkout it edited a near-empty tree and
    rebuilt a 66-entry shell over a 5,862-entry bundle.

    That is not a local-environment quirk. The macOS CI runner does a plain
    `git checkout` too, and hit it identically:

        REFUSING to replace Resources.zip: the rebuild has 66 entries
        against the existing 5862.

    So the iOS refresh could not have worked on any runner, and would have
    destroyed the bundle on each attempt if the shrink guard had not stopped it.

    Extracting first makes the operation self-contained: unpack the committed
    artifact, modify it, re-zip. Idempotent — if the tree is already fuller than
    the archive (someone ran a real iOS build), leave it alone.
    """
    zip_path = IOS_APP_DIR / "Resources.zip"
    if not zip_path.exists():
        return

    with zipfile.ZipFile(zip_path) as z:
        archived = len(z.namelist())
        present = sum(1 for _ in IOS_RESOURCES_DIR.rglob("*")) if IOS_RESOURCES_DIR.exists() else 0
        if present >= archived:
            print(f"  Resources/ already materialised ({present} entries) — not unpacking")
            return
        print(f"  Materialising Resources/ from Resources.zip ({archived} entries; tree had {present})...")
        IOS_RESOURCES_DIR.mkdir(parents=True, exist_ok=True)

        # THE WORKING TREE WINS — and it is never written to get there.
        #
        # The archive also carries copies of files that ARE in git — localization
        # bundles, ffi_bindings — as old as the last iOS refresh. Unpacking over
        # them silently reverts real work: it once reverted an en.json string
        # added earlier the same day, which would then have been re-zipped and
        # shipped as the current bundle.
        #
        # The first fix for that extracted everything and then ran
        # `git checkout -- <tracked>` to put the committed copies back. That
        # traded a revert for something worse: `git checkout --` discards
        # UNCOMMITTED edits too, so running this updater in a normal checkout
        # with local edits under Resources/ destroyed them irrecoverably — 2,512
        # tracked files, no confirmation, no backup, no undo. A tool that can eat
        # a morning of unpushed localization work is not one anybody should run.
        #
        # So nothing tracked is extracted in the first place. The archive supplies
        # ONLY what git does not track, which is exactly the build output the
        # materialisation exists for (`app_packages/`, `python/`). Tracked paths
        # are never written, so there is nothing to restore and no dirty-tree case
        # to refuse: committed and uncommitted content both survive untouched.
        # FAIL CLOSED. The whole protection above rests on knowing which paths git
        # tracks, and an unchecked `subprocess.run` answers "none" for every way
        # the query can fail — dubious-ownership rejection, a missing git, a
        # detached or corrupt index. Empty means "nothing is tracked", which
        # means every tracked file becomes extractable again and the data loss
        # returns through the back door, in exactly the environment (an unusual
        # checkout) where the caller is least likely to expect it.
        #
        # An empty result is only trustworthy when git said so successfully.
        ls = subprocess.run(
            ["git", "ls-files", "-z", str(IOS_RESOURCES_DIR.relative_to(REPO_ROOT))],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        if ls.returncode != 0:
            raise RuntimeError(
                "Cannot list git-tracked files under "
                f"{IOS_RESOURCES_DIR.relative_to(REPO_ROOT)} (git exited {ls.returncode}: "
                f"{ls.stderr.strip() or 'no stderr'}).\n"
                "Refusing to unpack Resources.zip: without that list this would extract the "
                "archive's stale copies over tracked files, discarding uncommitted work. "
                "Fix the git query (e.g. `git config --global --add safe.directory <repo>`) "
                "and re-run."
            )
        tracked = {
            pathlib.PurePosixPath(f).relative_to(IOS_RESOURCES_DIR.relative_to(REPO_ROOT).as_posix()).as_posix()
            for f in ls.stdout.split("\0")
            if f
        }
        members = [m for m in z.namelist() if m.rstrip("/") not in tracked]
        z.extractall(IOS_RESOURCES_DIR, members=members)
        skipped = len(z.namelist()) - len(members)
        if skipped:
            print(f"  -> left {skipped} git-tracked file(s) as they are on disk; the archive supplied the rest")

    # A tracked file that git knows about but that is not on disk is the caller's
    # working-tree state, not ours to overwrite — restoring it would undo a
    # deliberate deletion just as surely as the checkout did. Say so instead.
    absent = [f for f in tracked if not (IOS_RESOURCES_DIR / f).exists()]
    if absent:
        print(
            f"  NOTE: {len(absent)} git-tracked resource(s) are missing from the working tree "
            f"(e.g. {absent[0]}).\n"
            f"        They were NOT restored from the archive — its copies are stale, and the\n"
            f"        deletion may be intentional. `git checkout -- apps/ios/Resources` if not."
        )
    print("  -> Resources/ ready")


def rebuild_resources_zip() -> None:
    """Rebuild Resources.zip from the Resources directory — refusing to gut it.

    `Resources.zip` is a COMMITTED ARTIFACT, and most of what it contains is not
    in git: of its ~5,862 entries, `app_packages/` (2,741) and `python/` (1,210)
    are build outputs that exist only on a machine that has run iOS packaging.
    A fresh checkout has ~50 tracked files under `Resources/`.

    So `zip -r Resources.zip .` in a checkout without those outputs produces a
    bundle missing 94% of the payload — and this function used to report
    `SUCCESS` for it. Measured, on exactly that path:

        committed   5,862 entries   94.6 MB uncompressed
        rebuilt        66 entries   17.5 MB uncompressed

    An iOS build shipped from that zip would be missing its Python runtime and
    every vendored package. Nothing downstream would catch it: the file exists,
    the version pin is right, and the updater's own `.so` version probe is
    inconclusive by design.

    Now the entry count is compared against the bundle being replaced and the
    rebuild is REFUSED on a collapse, leaving the existing artifact untouched.
    Run the iOS refresh on a host where the Resources tree is materialised.
    """
    print("\nRebuilding Resources.zip...")
    zip_path = IOS_APP_DIR / "Resources.zip"

    prior_entries = 0
    if zip_path.exists():
        try:
            with zipfile.ZipFile(zip_path) as z:
                prior_entries = len(z.namelist())
        except zipfile.BadZipFile:
            prior_entries = 0

    os.chdir(IOS_RESOURCES_DIR)
    staged = zip_path.with_suffix(".zip.rebuild")
    staged.unlink(missing_ok=True)
    run_cmd(["zip", "-q", "-r", str(staged), "."], check=True)

    with zipfile.ZipFile(staged) as z:
        names = z.namelist()
    new_entries = len(names)

    unlisted = agent_files_the_manifest_leaves_out(names)
    if unlisted:
        staged.unlink(missing_ok=True)
        shown = "\n".join(f"  {name}" for name in unlisted[:20])
        raise SystemExit(
            f"\nREFUSING to replace Resources.zip: it would hold {len(unlisted)} Python file(s) of the agent "
            f"that the build manifest does not list (CIRISAgent#1573):\n{shown}\n"
            f"The existing artifact has been left untouched. Remove them from "
            f"apps/ios/Resources/app (tests/ and examples/ do not ship) and run again."
        )

    if prior_entries and new_entries < prior_entries * _ZIP_SHRINK_FLOOR:
        staged.unlink(missing_ok=True)
        raise SystemExit(
            f"\nREFUSING to replace Resources.zip: the rebuild has {new_entries} entries "
            f"against the existing {prior_entries}.\n"
            f"Most of this bundle is build output that is NOT in git "
            f"(app_packages/, python/), so a checkout without it rebuilds an empty shell.\n"
            f"The existing artifact has been left untouched. Run the iOS refresh on a host "
            f"where the Resources tree is materialised."
        )

    zip_path.unlink(missing_ok=True)
    staged.rename(zip_path)
    size_mb = zip_path.stat().st_size / 1024 / 1024
    print(f"  -> Resources.zip ({size_mb:.1f}MB, {new_entries} entries)")


def verify_dylib_version(lib: SubstrateLib, version: str) -> bool:
    """Verify the iOS native library contains the expected version string."""
    if lib.is_pyo3:
        dylib = IOS_APP_DIR / "app_packages_native" / lib.bindings_package / lib.dylib_filename
    else:
        dylib = IOS_RESOURCES_DIR / "app_packages" / lib.bindings_package / lib.dylib_filename
    if not dylib.exists():
        print(f" [FAIL] Native library missing: {dylib.name}")
        return False

    result = subprocess.run(["strings", str(dylib)], capture_output=True, text=True)
    for line in result.stdout.splitlines():
        # Substring, not exact-line: ctypes FFI crates (verify) embed a bare
        # "X.Y.Z" line, but PyO3 crates (persist/edge) may embed it only as
        # part of a larger token (e.g. "CIRISPersist/4.0.1") or not at all.
        if version in line:
            print(f" [OK] {lib.name}: {dylib.name} embeds v{version}")
            return True

    # Not embedding the literal version is ADVISORY, not fatal — provenance is
    # already guaranteed by the tag-pinned `gh release download v{version}`
    # above. Several Rust crates (notably the PyO3 modules) don't write the
    # version into their string table, so an exact match was never reachable
    # for them. Same policy as the Android-side check.
    print(
        f"  ? {lib.name}: {dylib.name} does not embed literal '{version}' "
        f"(may be normal for PyO3 Rust crates — binary provenance is the "
        f"release-tag download, not this string check)"
    )
    return True


def update_lib_ios(
    lib: SubstrateLib,
    version: str,
    skip_checksums: bool = False,
    archive: Optional[Path] = None,
    archive_sha256: str = "",
) -> UpdateStatus:
    """Full iOS update flow for a single library.

    `archive` with its sum takes the place of the release page, which is complete only hours after the library is built.
    """
    print(f"\n{'='*60}")
    print(f"  Updating {lib.name} to v{version} (iOS)")
    print(f"  Repo: {lib.github_repo}")
    print(f"{'='*60}")

    if not lib.is_pyo3 and not ios_toolchain_available():
        print(
            f"  ERROR: {lib.name} needs an XCFramework build, which requires "
            f"macOS with xcodebuild (+ otool/install_name_tool).\n"
            f"  Run this on a Mac, or via the CI workflow: "
            f".github/workflows/refresh-ios-substrate.yml (macos-latest)."
        )
        return UpdateStatus.FAILED

    with tempfile.TemporaryDirectory() as tmp:
        dl_dir = Path(tmp)

        if archive is not None:
            if not _has_sum(archive, archive_sha256):
                return UpdateStatus.FAILED
            tarball: Optional[Path] = archive
        else:
            tarball = download_release_tarball(lib, version, "ios", dl_dir)
            if not tarball:
                return _report_download_failure(lib, version, "ios")

            if not verify_tarball_checksum(lib, version, tarball, skip=skip_checksums):
                return UpdateStatus.FAILED

        extract_dir = dl_dir / "extracted"
        extract_dir.mkdir()
        run_cmd(["tar", "-xzf", str(tarball), "-C", str(extract_dir)])

        if lib.is_pyo3:
            # PyO3: .abi3.so → app_packages_native + .fwork redirect
            if not bundle_pyo3_module(lib, extract_dir):
                return UpdateStatus.FAILED
        else:
            # ctypes FFI: build xcframework + fallback dylib
            if not build_xcframework(lib, extract_dir, version):
                return UpdateStatus.FAILED

    # NOT fire-and-forget. `IOS_APP_DIR` is the shipped `apps/ios` tree, and the
    # native module has already been copied in by this point. If the Python
    # wrapper cannot be refreshed (a `pip download` blip is enough), discarding
    # this False lets the run continue to `rebuild_resources_zip()` and
    # `write_ios_substrate_lock()` — which stamps the bundle as CURRENT for the
    # new version while it actually contains an old wrapper against a new native
    # API. The lock is what answers "which substrate is iOS shipping?", so a
    # wrong one is worse than none.
    #
    # Returning FAILED keeps this lib out of `ios_ok`, which is what gates both
    # the rebuild and the lock write.
    if not update_python_bindings_ios(lib, version):
        print(
            f"  ERROR: iOS python bindings NOT updated for {lib.name}; the native module "
            f"is new but the wrapper is not. Refusing to rebuild Resources.zip or record "
            f"{version} in substrate.lock.json — re-run to retry."
        )
        return UpdateStatus.FAILED

    if lib.has_adapter and lib.adapter_name:
        update_version_string(lib, version, include_ios_copy=True)

    return UpdateStatus.SUCCESS


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description="Update CIRIS substrate native libraries (Android + iOS) from GitHub Releases",
    )
    parser.add_argument(
        "--platform",
        choices=["android", "ios", "all"],
        default="all",
        help="Which platform(s) to refresh (default: all)",
    )
    parser.add_argument("--lib", choices=list(LIBS.keys()), help="Update a specific library")
    parser.add_argument(
        "version",
        nargs="?",
        help="Version to update to (default: from requirements.txt)",
    )
    parser.add_argument(
        "--skip-bindings",
        action="store_true",
        help="(Android) Skip Python bindings + __version__ refresh (only update jniLibs)",
    )
    parser.add_argument(
        "--rebuild-zip-only",
        action="store_true",
        help="(iOS) Only rebuild Resources.zip",
    )
    parser.add_argument(
        "--repair-info-plists",
        action="store_true",
        help="(iOS) Only repair missing CFBundleVersion keys in checked-in XCFramework Info.plists, then exit",
    )
    parser.add_argument("--skip-checksums", action="store_true", help="Skip SHA256SUMS verification")
    parser.add_argument(
        "--release-tag",
        help="Download the tarballs from this release tag instead of v<version> (a prerelease under test). "
        "The version argument is still the version the assets are named for.",
    )
    parser.add_argument(
        "--requirements-note",
        help="With --lib and an explicit version: also rewrite the requirements.txt pin to "
        "`pkg==VERSION  # VERSION <note>. Previously: <old note>`",
    )
    parser.add_argument(
        "--ios-archive",
        type=Path,
        help="(iOS, with --lib and a version) Take the library from this archive, for example from its build run, and "
        "not from the release page. Needs --ios-archive-sha256.",
    )
    parser.add_argument("--ios-archive-sha256", help="The sum of --ios-archive, as whoever built it gives it")
    args = parser.parse_args(argv)
    if args.ios_archive and not (args.ios_archive_sha256 and args.lib and args.version and args.platform == "ios"):
        parser.error("--ios-archive needs --ios-archive-sha256, --platform ios, --lib and a version")
    global RELEASE_TAG_OVERRIDE
    RELEASE_TAG_OVERRIDE = args.release_tag or None

    do_android = args.platform in ("android", "all")
    do_ios = args.platform in ("ios", "all")

    if args.repair_info_plists:
        n = repair_xcframework_info_plists()
        print(
            f"\n  Repaired {n} Info.plist(s)" if n else "\n  All XCFramework Info.plists already have CFBundleVersion"
        )
        return

    # Always run the idempotent Info.plist repair before any iOS download/build
    # work so a checked-in artifact missing CFBundleVersion gets fixed even when
    # the caller doesn't think to ask. App Store error 90056 is hard to recover
    # from late in the upload flow.
    if do_ios:
        # BEFORE anything touches the tree. Resources/ is gitignored build output,
        # so a clean checkout has ~50 files where the archive has ~5,862 — and the
        # refresh then edits an almost-empty tree and rebuilds a shell over the
        # real bundle. Unpack the committed artifact first so there is something
        # real to modify.
        materialize_resources_tree()
        # Re-apply after every materialisation: extracting the committed archive
        # restores the pruned declarations, so without this the next substrate
        # bump quietly reintroduces the blocking Socket alert.
        prune_unsatisfiable_extras()
        repair_xcframework_info_plists()

    if args.rebuild_zip_only:
        # Same reason: rebuilding from an unmaterialised tree is how a 5,862-entry
        # bundle became 66.
        materialize_resources_tree()
        prune_unsatisfiable_extras()
        rebuild_resources_zip()
        return

    explicit = args.lib is not None
    names = [args.lib] if explicit else list(LIBS.keys())

    if args.requirements_note:
        if not (explicit and args.version):
            print("ERROR: --requirements-note needs --lib and an explicit version")
            sys.exit(1)
        req_file = REPO_ROOT / "requirements.txt"
        req_file.write_text(
            pin_requirement_line(
                req_file.read_text(), LIBS[args.lib].pypi_package, args.version, args.requirements_note
            )
        )
        print(f"  -> requirements.txt: {LIBS[args.lib].pypi_package}=={args.version}")

    versions: Dict[str, str] = {}
    results: List[Tuple[str, str, UpdateStatus]] = []  # (lib_name, platform, status)

    for name in names:
        lib = LIBS[name]
        version = args.version or get_pinned_version(lib.pypi_package)
        if not version:
            if explicit:
                print(f"ERROR: No version specified and no pin found for {lib.pypi_package}")
                sys.exit(1)
            print(f"  SKIP {name}: no version pin found")
            continue
        versions[name] = version

        if do_android:
            status = update_lib_android(
                lib, version, skip_bindings=args.skip_bindings, skip_checksums=args.skip_checksums
            )
            results.append((name, "android", status))
        if do_ios:
            status = update_lib_ios(
                lib,
                version,
                skip_checksums=args.skip_checksums,
                archive=args.ios_archive,
                archive_sha256=args.ios_archive_sha256 or "",
            )
            results.append((name, "ios", status))

    android_ok = [n for n, p, s in results if p == "android" and s is UpdateStatus.SUCCESS]
    ios_ok = [n for n, p, s in results if p == "ios" and s is UpdateStatus.SUCCESS]
    failed = [(n, p) for n, p, s in results if s is UpdateStatus.FAILED]
    pending = [(n, p) for n, p, s in results if s is UpdateStatus.PENDING]

    verify_ok = True

    if android_ok:
        print("\nVerifying bundled .so files embed expected versions...")
        for name in android_ok:
            if not verify_so_version(LIBS[name], versions[name]):
                verify_ok = False

    # ANY failed iOS leg poisons the SHARED bundle, so success on another leg is
    # not permission to finalise.
    #
    # `rebuild_resources_zip()` re-zips one tree that every library writes into.
    # A leg that failed its binding refresh has ALREADY copied its new native
    # module in, so the tree holds that module beside its stale wrapper. Zipping
    # it because a different library succeeded replaces the committed bundle with
    # a mixed release — and then writes substrate.lock.json saying the successful
    # library is current in it. The run exits nonzero afterwards, but the damage
    # is to a committed artifact and the nonzero exit does not undo it.
    ios_failed = ios_legs_that_failed(results)
    if ios_ok and ios_failed:
        print(
            f"\n  SKIPPING iOS finalisation: {len(ios_ok)} library(ies) succeeded but "
            f"{ios_failed} failed.\n"
            f"         Resources.zip is ONE tree shared by every library, so rebuilding it now "
            f"would\n         commit a mixed bundle. Left untouched — re-run once the failure "
            f"above is resolved."
        )
    elif ios_ok:
        rebuild_resources_zip()
        # Record what went in, BEFORE the inconclusive binary probes below. The
        # bundle carries no version of its own, so without this the only way to
        # answer "which substrate is iOS shipping?" is to have been the machine
        # that built it.
        for name in ios_ok:
            write_ios_substrate_lock(name, versions[name])
        print("\nVerifying bundled iOS binaries...")
        for name in ios_ok:
            if not verify_dylib_version(LIBS[name], versions[name]):
                verify_ok = False

    print(f"\n{'='*60}")
    for name, plat, status in results:
        print(f"  {name:8s} {plat:8s} {status.value.upper()}")
    if failed or not verify_ok:
        print("  WARNING: Some library updates failed or are unverifiable")
    elif pending:
        print("  Updates complete (some upstream release artifacts still pending)")
    else:
        print("  All substrate libraries updated successfully")
    print(f"{'='*60}")

    if android_ok:
        print("\nAndroid next steps:")
        # Each line must work on its own from the repo root. The first version
        # of this printed `cd apps && ./gradlew ...` followed by a repo-root
        # APK path — but the `cd` persists in the user's shell, so step 3
        # resolved as `apps/apps/android/...` and found nothing. A subshell
        # keeps step 1 from moving the caller, so all three paste independently.
        print("  1. (cd apps && ./gradlew :android:assembleDebug)")
        print("  2. adb shell am force-stop ai.ciris.mobile.debug")
        print("  3. adb install -r apps/android/build/outputs/apk/debug/android-debug.apk")

    # Exit policy: hard failures (and verification misses) always fail the
    # run. PENDING (upstream hasn't published artifacts yet — lens) fails the
    # run only when that lib was explicitly requested via --lib; in registry-
    # wide runs it's a loud warning so the other libs' refresh still lands.
    if failed or not verify_ok:
        sys.exit(1)
    if pending and explicit:
        sys.exit(1)


if __name__ == "__main__":
    main()
