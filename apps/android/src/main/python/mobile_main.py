"""
Android on-device entrypoint for CIRIS.

This module starts the full CIRIS runtime on-device with the API adapter,
with all LLM calls routed to a remote OpenAI-compatible endpoint.

Architecture:
- Python runtime: On-device (via Chaquopy)
- CIRIS Runtime: Full 22 services + agent processor
- FastAPI server: On-device (localhost:8080)
- Web UI: On-device (bundled assets)
- LLM provider: Remote (OpenAI-compatible endpoint)
- Database: On-device SQLite
"""

import asyncio
import importlib.util
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

# Set once the runtime is up, so Android's memory-pressure callback -- which
# arrives on whatever thread Chaquopy calls from -- can report into the running
# resource monitor without holding a reference to anything else.
_event_loop: Optional[asyncio.AbstractEventLoop] = None
_runtime_ref = None

# Constants to avoid string duplication (SonarCloud S1192)
PYDANTIC_CORE_SO_PATTERN = "_pydantic_core*.so"


# Dynamically detect package name from current path (supports .debug suffix)
def _detect_package_name() -> str:
    """Detect Android package name from the current Python path."""
    # Path looks like: /data/data/ai.ciris.mobile.debug/files/chaquopy/...
    current_file = Path(__file__).resolve()
    for part in current_file.parts:
        if part.startswith("ai.ciris.mobile"):
            return part
    return "ai.ciris.mobile"  # Fallback


ANDROID_PACKAGE_NAME = _detect_package_name()
CHAQUOPY_BASE_PATH = f"/data/data/{ANDROID_PACKAGE_NAME}/files/chaquopy"

# Configure logging for Android (logcat-friendly)
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(name)s: %(message)s",
    stream=sys.stdout,
)

logger = logging.getLogger(__name__)

# Before anything that opens a connection is imported: see the module. Only on Android, where `java` is Chaquopy's.
if importlib.util.find_spec("java") is not None:
    try:
        import trusted_issuers

        logger.info("TLS: %s", trusted_issuers.use_certifis())
    except Exception as e:  # noqa: BLE001 - the app starts all the same, on Chaquopy's own list
        logger.error("TLS: Chaquopy's own list of certificate issuers stays in use: %s: %s", type(e).__name__, e)


# =============================================================================
# PYDANTIC_CORE NATIVE LIBRARY LOADER
# =============================================================================
# Chaquopy's extractPackages directive isn't extracting the .so file from .imy
# archives in Python 3.10. This workaround manually extracts and loads it.
#
# ROOT CAUSE: Chaquopy serves packages from .imy (zip) files via AssetFinder,
# but native .so files require real filesystem paths for dlopen(). Additionally,
# Chaquopy's AssetFinder uses sys.meta_path hooks that take precedence over
# sys.path, so we must install our own finder BEFORE AssetFinder.
#
# SYMPTOMS:
#   - "No module named 'pydantic_core._pydantic_core'"
#   - extract-packages directory is empty/missing
#   - pydantic_core found in AssetFinder but .so won't load
#   - ctypes.CDLL succeeds but import fails (AssetFinder interference)
#
# FIX: Extract to filesystem, install meta_path finder BEFORE AssetFinder
# =============================================================================


class PydanticCoreFinder:
    """
    Custom finder that intercepts ALL pydantic_core imports BEFORE Chaquopy's AssetFinder.
    This ensures Python loads from our extracted location, including native extensions.

    Chaquopy's AssetFinder intercepts imports before PathFinder checks sys.path,
    so we must handle both .py files AND native extensions (.so files) ourselves.
    """

    def __init__(self, extract_path: str):
        self.extract_path = extract_path
        self.pydantic_core_dir = os.path.join(extract_path, "pydantic_core")
        # Find the .so file pattern for this platform
        import glob

        so_files = glob.glob(os.path.join(self.pydantic_core_dir, PYDANTIC_CORE_SO_PATTERN))
        self.so_path = so_files[0] if so_files else None

    def find_module(self, fullname, path=None):
        """Return self for all pydantic_core imports."""
        if not fullname.startswith("pydantic_core"):
            return None

        if fullname == "pydantic_core":
            init_path = os.path.join(self.pydantic_core_dir, "__init__.py")
            return self if os.path.exists(init_path) else None

        # For submodules
        parts = fullname.split(".")
        rel_name = parts[-1]

        # Handle native extension (_pydantic_core)
        if rel_name == "_pydantic_core" and self.so_path:
            return self

        # Handle .py files
        py_path = os.path.join(self.pydantic_core_dir, rel_name + ".py")
        return self if os.path.exists(py_path) else None

    def load_module(self, fullname):
        """Load pydantic_core module from our extracted location."""
        import importlib.machinery
        import importlib.util

        if fullname in sys.modules:
            return sys.modules[fullname]

        parts = fullname.split(".")
        rel_name = parts[-1] if len(parts) > 1 else None

        # Handle the main pydantic_core package
        if fullname == "pydantic_core":
            module_path = os.path.join(self.pydantic_core_dir, "__init__.py")
            spec = importlib.util.spec_from_file_location(
                fullname, module_path, submodule_search_locations=[self.pydantic_core_dir]
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[fullname] = module
            spec.loader.exec_module(module)
            return module

        # Handle native extension
        if rel_name == "_pydantic_core" and self.so_path:
            loader = importlib.machinery.ExtensionFileLoader(fullname, self.so_path)
            spec = importlib.util.spec_from_loader(fullname, loader, origin=self.so_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[fullname] = module
            spec.loader.exec_module(module)
            return module

        # Handle .py submodules
        module_path = os.path.join(self.pydantic_core_dir, rel_name + ".py")
        if os.path.exists(module_path):
            spec = importlib.util.spec_from_file_location(fullname, module_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[fullname] = module
            spec.loader.exec_module(module)
            return module

        raise ImportError(f"PydanticCoreFinder: {fullname} not found")


# =============================================================================
# SETUP HELPER FUNCTIONS (extracted for cognitive complexity reduction)
# =============================================================================


def _detect_architecture() -> str:
    """Detect the Android CPU architecture OF THIS PYTHON PROCESS.

    Returns one of: 'arm64-v8a', 'armeabi-v7a', 'x86_64'

    Must NOT use platform.machine()/uname alone: under ndk_translation (arm64
    APK on an x86_64 emulator image) uname reports the HOST arch (x86_64) while
    the interpreter and every bundled .so are arm64 — picking the .imy by
    uname then extracts x86_64 natives into an arm64 process (dlopen:
    EM_X86_64 instead of EM_AARCH64). The interpreter's own build triplet
    (sysconfig MULTIARCH / HOST_GNU_TYPE) is the process-ABI ground truth.
    """
    import platform

    # 1) OS ground truth: the ABI directory Android actually installed for this
    #    app (ends in /arm64, /arm, /x86_64). Survives ndk_translation, and
    #    unlike sysconfig's MULTIARCH/HOST_GNU_TYPE it can't be polluted by the
    #    chaquopy cross-compile build host.
    try:
        from java import jclass  # type: ignore[import-not-found]

        native_dir = (
            jclass("com.chaquo.python.Python").getPlatform().getApplication().getApplicationInfo().nativeLibraryDir
        )
        leaf = str(native_dir).rstrip("/").rsplit("/", 1)[-1].lower()
        if leaf in ("arm64", "arm64-v8a"):
            return "arm64-v8a"
        if leaf in ("arm", "armeabi-v7a"):
            return "armeabi-v7a"
        if leaf in ("x86_64", "x86"):
            return "x86_64"
    except Exception:
        pass

    # 2) Last resort: uname (WRONG under ndk_translation — reports host arch).
    machine = platform.machine().lower()
    if "aarch64" in machine or "arm64" in machine:
        return "arm64-v8a"
    if "armv7" in machine or ("arm" in machine and "64" not in machine):
        return "armeabi-v7a"
    return "x86_64"


def _find_existing_so(pydantic_core_dir: Path) -> Optional[str]:
    """Find an existing pydantic_core .so file.

    Returns the path to the .so file or None if not found.
    """
    import glob

    so_pattern = str(pydantic_core_dir / PYDANTIC_CORE_SO_PATTERN)
    existing_so = glob.glob(so_pattern)
    return existing_so[0] if existing_so else None


def _clear_pydantic_modules() -> List[str]:
    """Remove any cached pydantic_core modules from sys.modules.

    Returns the list of modules that were removed.
    """
    modules_to_remove = [k for k in sys.modules.keys() if k.startswith("pydantic_core")]
    for mod in modules_to_remove:
        del sys.modules[mod]
    return modules_to_remove


def _configure_import_system(extract_path: str) -> None:
    """Configure sys.path and sys.meta_path for pydantic_core loading."""
    # Add our path FIRST in sys.path
    if extract_path in sys.path:
        sys.path.remove(extract_path)
    sys.path.insert(0, extract_path)

    # Install our finder FIRST in sys.meta_path (before AssetFinder)
    our_finder = PydanticCoreFinder(extract_path)

    # Remove any existing PydanticCoreFinder
    sys.meta_path = [f for f in sys.meta_path if not isinstance(f, PydanticCoreFinder)]
    sys.meta_path.insert(0, our_finder)


def _test_ctypes_load(so_path: str) -> bool:
    """Test loading the native library with ctypes.

    Returns True if successful, False otherwise.
    """
    import ctypes

    try:
        ctypes.CDLL(so_path)
        print("[6/6] ctypes.CDLL: SUCCESS")
        return True
    except Exception as e:  # half a file is no OSError to Chaquopy's loader, which reads it first
        print(f"[6/6] ctypes.CDLL: FAILED - {e}")
        _print_ctypes_failure_diagnosis()
        return False


def _print_ctypes_failure_diagnosis() -> None:
    """Print diagnosis information for ctypes load failure."""
    print("=" * 60)
    print("DIAGNOSIS: The .so file exists but cannot be loaded.")
    print("Possible causes:")
    print("  - Missing dependency libraries")
    print("  - ABI mismatch (wrong Python version or architecture)")
    print("  - SELinux blocking execution from app data dir")
    print("=" * 60)


def _test_python_import() -> bool:
    """Test importing pydantic_core via Python.

    Returns True if successful, False otherwise.
    """
    try:
        import pydantic_core

        print(f"[6/6] import pydantic_core: SUCCESS (v{pydantic_core.__version__})")
        print(f"[6/6] Location: {pydantic_core.__file__}")
        print("=" * 60)
        print("PYDANTIC_CORE READY")
        print("=" * 60)
        return True
    except ImportError as e:
        print(f"[6/6] import pydantic_core: FAILED - {e}")
        return False


def _print_import_failure_debug(extract_path: str) -> None:
    """Print debug information when Python import fails."""
    print("=" * 60)
    print("DIAGNOSIS: ctypes loaded .so but Python import failed.")
    print("This may be an import path or meta_path issue.")
    print(f"sys.path[0:3]: {sys.path[0:3]}")
    print(f"sys.meta_path[0:3]: {[type(f).__name__ for f in sys.meta_path[0:3]]}")

    # Extra debug: list what's in our extract dir
    print(f"Contents of {extract_path}:")
    _print_extract_dir_contents(extract_path)
    print("=" * 60)


def _print_extract_dir_contents(extract_path: str) -> None:
    """Print contents of the extract directory for debugging."""
    for item in os.listdir(extract_path):
        item_path = os.path.join(extract_path, item)
        if os.path.isdir(item_path):
            print(f"  {item}/")
            for sub in os.listdir(item_path)[:5]:
                print(f"    {sub}")
        else:
            print(f"  {item}")


def setup_pydantic_core() -> bool:
    """
    Extract and load pydantic_core native library for Android.

    Returns True if pydantic_core is ready to use, False otherwise.
    """
    import platform

    print("=" * 60)
    print("PYDANTIC_CORE NATIVE LIBRARY SETUP")
    print("=" * 60)

    # Step 1: Detect architecture
    arch = _detect_architecture()
    print(f"[1/6] Architecture: {arch} (machine={platform.machine().lower()})")

    # Step 2: Define paths - use Chaquopy's expected extract-packages location
    chaquopy_base = Path(CHAQUOPY_BASE_PATH)
    extract_dir = chaquopy_base / "extract-packages"
    pydantic_core_dir = extract_dir / "pydantic_core"
    print(f"[2/6] Extract target: {extract_dir}")

    # Step 3: Check if already extracted
    so_path = _find_existing_so(pydantic_core_dir)
    found = bool(so_path)
    if so_path:
        print(f"[3/6] Found existing .so: {Path(so_path).name}")
    else:
        print("[3/6] No existing .so found, extracting from .imy...")
        so_path = _extract_from_imy(arch, chaquopy_base.parent, extract_dir)
        if not so_path:
            print("[FAILED] Could not extract pydantic_core from .imy")
            return False

    # Step 4: Remove any cached pydantic_core modules
    modules_removed = _clear_pydantic_modules()
    if modules_removed:
        for mod in modules_removed:
            print(f"[4/6] Cleared cached module: {mod}")
    else:
        print("[4/6] No cached modules to clear")

    # Step 5: Configure import system
    extract_path = str(extract_dir)
    _configure_import_system(extract_path)
    print(f"[5/6] sys.path[0] = {extract_path}")
    print("[5/6] Installed PydanticCoreFinder at meta_path[0]")

    # Step 6: Test loading the native library
    print("[6/6] Testing native library load...")

    if not _test_ctypes_load(so_path):
        if not found:
            return False
        # Kept from a start that ended in the middle of writing it: without this, no start would ever get past here.
        print("[6/6] Extracting it once more...")
        so_path = _extract_from_imy(arch, chaquopy_base.parent, extract_dir)
        if not so_path or not _test_ctypes_load(so_path):
            return False

    if _test_python_import():
        return True

    _print_import_failure_debug(extract_path)
    return False


def _copy_asset(stream: Any, target: Path) -> int:
    """Write an open asset to a file without its bytes passing through Python. Returns how many there were."""
    from java import jclass

    source = jclass("java.nio.channels.Channels").newChannel(stream)
    out = jclass("java.io.FileOutputStream")(str(target))
    try:
        written = 0
        while True:
            more = out.getChannel().transferFrom(source, written, 1 << 24)
            if more <= 0:
                return written
            written += more
    finally:
        out.close()
        source.close()


def _extract_from_imy(arch: str, data_dir: Path, extract_dir: Path) -> str:
    """Extract pydantic_core from .imy asset to filesystem."""
    import glob
    import shutil
    import zipfile

    try:
        from java import jclass

        # Get Android context
        ActivityThread = jclass("android.app.ActivityThread")
        context = ActivityThread.currentApplication()

        if context is None:
            print("    ActivityThread.currentApplication() returned None")
            return ""

        # Get AssetManager and read .imy
        asset_manager = context.getAssets()
        imy_asset_path = f"chaquopy/requirements-{arch}.imy"
        print(f"    Opening: {imy_asset_path}")

        # Java copies it, in a few calls. Read into memory these 43 MB took more than 100 MB of it for a moment, too much
        # for some phones, and in pieces of 8 KB through Python 6 to 15 s on a test machine.
        temp_imy = data_dir / f"temp_requirements_{arch}.imy"
        size = _copy_asset(asset_manager.open(imy_asset_path), temp_imy)
        print(f"    Copied {size:,} bytes of .imy")

        # Beside its place first, then moved there whole: a start that is ended here leaves nothing that looks finished.
        fresh = extract_dir / "fresh"
        shutil.rmtree(fresh, ignore_errors=True)
        fresh.mkdir(parents=True)
        with zipfile.ZipFile(temp_imy, "r") as zf:
            extracted_files = [name for name in zf.namelist() if name.startswith("pydantic_core/")]
            zf.extractall(fresh, extracted_files)
        shutil.rmtree(extract_dir / "pydantic_core", ignore_errors=True)
        os.replace(fresh / "pydantic_core", extract_dir / "pydantic_core")
        shutil.rmtree(fresh, ignore_errors=True)

        # Clean up temp file
        temp_imy.unlink()

        print(f"    Extracted {len(extracted_files)} files")

        # Find the .so file
        so_files = glob.glob(str(extract_dir / "pydantic_core" / PYDANTIC_CORE_SO_PATTERN))
        if so_files:
            so_path = so_files[0]
            so_size = Path(so_path).stat().st_size
            print(f"    Found: {Path(so_path).name} ({so_size:,} bytes)")
            return so_path
        else:
            print("    ERROR: No .so file found after extraction!")
            for f in extracted_files:
                print(f"      - {f}")
            return ""

    except Exception as e:
        print(f"    Extraction error: {e}")
        import traceback

        traceback.print_exc()
        return ""


# Run setup before any pydantic imports (only on Android where 'java' module exists)
_pydantic_ready = False
try:
    # Check if we're running on Android (java module available via Chaquopy)
    import importlib.util

    if importlib.util.find_spec("java") is not None:
        _pydantic_ready = setup_pydantic_core()
    else:
        # Not on Android (e.g., running tests on desktop) - skip native setup
        _pydantic_ready = True  # Assume pydantic_core is available via pip on desktop
except Exception as e:
    print(f"PYDANTIC_CORE SETUP ERROR: {e}")
    import traceback

    traceback.print_exc()

if not _pydantic_ready:
    print("")
    print("!" * 60)
    print("WARNING: pydantic_core native library not loaded!")
    print("CIRIS will fail to start. Check the logs above for diagnosis.")
    print("!" * 60)
    print("")


# =============================================================================
# DEBUG HELPER FUNCTIONS (extracted for cognitive complexity reduction)
# =============================================================================


def _debug_print_sys_path() -> None:
    """Print all sys.path entries for debugging."""
    print("DEBUG: sys.path entries:")
    for i, p in enumerate(sys.path):
        print(f"  [{i}] {p}")


def _debug_check_arch_requirements(asset_finder: Path) -> None:
    """Check architecture-specific requirements directories."""
    for arch in ["arm64-v8a", "armeabi-v7a", "x86_64"]:
        arch_reqs = asset_finder / f"requirements-{arch}"
        if arch_reqs.exists():
            print(f"DEBUG: Found arch-specific requirements: {arch_reqs}")
            _debug_print_pydantic_core_contents(arch_reqs / "pydantic_core", arch)


def _debug_print_pydantic_core_contents(pcore: Path, arch: str) -> None:
    """Print contents of a pydantic_core directory."""
    if not pcore.exists():
        return
    print(f"DEBUG: pydantic_core in {arch}:")
    for f in pcore.iterdir():
        size_info = f.stat().st_size if f.is_file() else "dir"
        print(f"    - {f.name} ({size_info})")


def _debug_check_extract_packages(extract_dir: Path) -> None:
    """Check the extract-packages directory."""
    if extract_dir.exists():
        print(f"DEBUG: extract-packages exists: {extract_dir}")
        for item in extract_dir.rglob("*"):
            print(f"    - {item}")
    else:
        print(f"DEBUG: extract-packages directory MISSING: {extract_dir}")


def _debug_check_user_data_location() -> None:
    """Check alternative user data location for pydantic files."""
    user_data = Path(f"/data/user/0/{ANDROID_PACKAGE_NAME}/files/chaquopy")
    if not user_data.exists():
        return
    print(f"DEBUG: user_data chaquopy exists: {user_data}")
    for subdir in user_data.iterdir():
        print(f"  - {subdir.name}")
        if "extract" in subdir.name.lower() or "native" in subdir.name.lower():
            _debug_find_pydantic_in_subdir(subdir)


def _debug_find_pydantic_in_subdir(subdir: Path) -> None:
    """Find pydantic files in a subdirectory."""
    for item in subdir.rglob("*pydantic*"):
        print(f"    pydantic found: {item}")


def _debug_check_importlib_spec() -> None:
    """Check if pydantic_core can be found via importlib."""
    import importlib.util

    spec = importlib.util.find_spec("pydantic_core")
    if not spec:
        print("DEBUG: pydantic_core not found by importlib")
        return

    print(f"DEBUG: pydantic_core found at: {spec.origin}")
    print(f"DEBUG: pydantic_core submodule_search_locations: {spec.submodule_search_locations}")

    if spec.submodule_search_locations:
        _debug_print_spec_locations(spec.submodule_search_locations)


def _debug_print_spec_locations(locations: List[str]) -> None:
    """Print contents of spec submodule search locations."""
    for loc in locations:
        loc_path = Path(loc)
        if loc_path.exists():
            print(f"DEBUG: Contents of {loc}:")
            for f in loc_path.iterdir():
                size_info = f.stat().st_size if f.is_file() else "dir"
                print(f"  - {f.name} ({size_info})")


def _debug_list_chaquopy_subdirs(chaquopy_base: Path) -> None:
    """List all subdirectories in chaquopy base."""
    if not chaquopy_base.exists():
        return
    print("DEBUG: All chaquopy subdirs:")
    for subdir in chaquopy_base.iterdir():
        print(f"  - {subdir.name}")


# Legacy debug function (kept for reference)
def debug_pydantic_core() -> None:
    """Debug function to check pydantic_core loading issues.

    Refactored to use helper functions for reduced cognitive complexity.
    """
    _debug_print_sys_path()

    # Check architecture-specific requirements paths
    chaquopy_base = Path(CHAQUOPY_BASE_PATH)
    asset_finder = chaquopy_base / "AssetFinder"
    _debug_check_arch_requirements(asset_finder)

    # Check for extract-packages directory
    extract_dir = chaquopy_base / "extract-packages"
    _debug_check_extract_packages(extract_dir)

    # Check alternative locations
    _debug_check_user_data_location()

    # Try to find pydantic_core via importlib
    _debug_check_importlib_spec()

    # List ALL chaquopy subdirs
    _debug_list_chaquopy_subdirs(chaquopy_base)


# Note: debug_pydantic_core() is kept for manual debugging but not called automatically
# The new setup_pydantic_core() handles everything with clear logging


# =============================================================================
# PYTHON CODE INTEGRITY VERIFICATION
# =============================================================================
# Verifies ciris_engine Python modules at startup by hashing their source.
# This catches tampering of bundled Python code inside the APK.
# Saves hashes to startup_python_hashes.json for CIRISVerify to use.
# =============================================================================


def _get_module_source(modname: str, spec) -> Optional[bytes]:
    """Get module source bytes, handling Chaquopy's AssetFinder.

    Tries multiple methods:
    1. Direct file read if spec.origin is a .py file
    2. Loader's get_data() method (works with AssetFinder)
    3. Loader's get_source() method
    """
    import importlib.util

    # Method 1: Direct file read
    if spec and spec.origin and spec.origin.endswith(".py"):
        try:
            with open(spec.origin, "rb") as f:
                return f.read()
        except (OSError, IOError):
            pass

    # Method 2: Use loader's get_data (works with Chaquopy AssetFinder)
    if spec and spec.loader and hasattr(spec.loader, "get_data"):
        try:
            # For AssetFinder, origin might be like /data/.../app/ciris_engine/foo.py
            if spec.origin:
                return spec.loader.get_data(spec.origin)
        except (OSError, IOError):
            pass

    # Method 3: Use loader's get_source
    if spec and spec.loader and hasattr(spec.loader, "get_source"):
        try:
            source = spec.loader.get_source(modname)
            if source:
                return source.encode("utf-8")
        except (OSError, IOError, TypeError):
            pass

    return None


def _fetch_manifest_modules(package_prefix: str = "ciris_engine") -> Optional[set]:
    """Fetch module names from registry manifest.

    Args:
        package_prefix: Package prefix to filter (e.g., "ciris_engine")

    Returns:
        Set of module names (e.g., "ciris_engine.logic.adapters.discord.adapter")
    """
    import json
    import re
    import urllib.request

    try:
        # Get version from ciris_engine
        from ciris_engine import __version__

        # Strip any suffix like -stable, -beta, etc. (registry uses base version)
        version = re.split(r"[-+]", __version__)[0]

        url = f"https://api.registry.ciris-services-1.ai/v1/builds/{version}"
        logger.info(f"[code-integrity] Fetching manifest from registry for version {version}")

        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read().decode())
            manifest_json = data.get("file_manifest_json", {})
            if isinstance(manifest_json, dict):
                files = manifest_json.get("files", {})
                # Convert file paths to module names
                # e.g., "ciris_engine/logic/adapters/discord/adapter.py" -> "ciris_engine.logic.adapters.discord.adapter"
                modules = set()
                for file_path in files.keys():
                    if file_path.startswith(package_prefix) and file_path.endswith(".py"):
                        # Skip __init__.py for now (handled separately as packages)
                        if file_path.endswith("__init__.py"):
                            # Convert to package name
                            pkg_path = file_path[:-12]  # Remove "/__init__.py"
                            modname = pkg_path.replace("/", ".")
                        else:
                            # Convert to module name
                            modname = file_path[:-3].replace("/", ".")  # Remove ".py"
                        modules.add(modname)
                logger.info(f"[code-integrity] Manifest has {len(modules)} {package_prefix} modules")
                return modules
    except Exception as e:
        logger.warning(f"[code-integrity] Failed to fetch manifest: {e}")
    return None


def _save_hashes_to_file(results: dict) -> None:
    """Save module hashes to JSON file for CIRISVerify integration.

    Writes to CIRIS_HOME/startup_python_hashes.json with format:
    {
        "version": "1.1",
        "generated_at": "ISO timestamp",
        "packages": ["ciris_engine", "ciris_adapters"],
        "modules_hashed": int,
        "modules_checked": int,
        "unavailable_count": int,
        "total_hash": "sha256 hex",
        "module_hashes": {"module.name": "sha256 hex", ...},
        "unavailable_modules": ["module.name: reason", ...]
    }
    """
    import json
    from datetime import datetime, timezone

    try:
        import time

        # Get CIRIS_HOME for save location using path_resolution
        from ciris_engine.logic.utils.path_resolution import get_ciris_home

        ciris_home = get_ciris_home()
        output_path = ciris_home / "startup_python_hashes.json"

        # Get agent version from ciris_engine
        try:
            from ciris_engine import __version__ as agent_version
        except ImportError:
            agent_version = "unknown"

        output_data = {
            "version": "1.2",  # Bumped for new format with file paths
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "computed_at": int(time.time()),
            "agent_version": agent_version,
            "packages": ["ciris_engine", "ciris_adapters"],
            "modules_checked": results.get("modules_checked", 0),
            "modules_hashed": results["modules_hashed"],
            "unavailable_count": len(results.get("unavailable_modules", [])),
            "total_hash": results["total_hash"],
            "module_hashes": results["module_hashes"],
            "unavailable_modules": results.get("unavailable_modules", []),
        }

        with open(output_path, "w") as f:
            json.dump(output_data, f, indent=2, sort_keys=True)

        logger.info(f"Saved {results['modules_hashed']} module hashes to {output_path}")

    except Exception as e:
        logger.error(f"Failed to save hashes to file: {e}")


def verify_code_integrity(package_names: list = None, save_to_file: bool = True) -> Tuple[bool, dict]:
    """Verify integrity of Python modules by hashing ALL .py files on disk.

    Walks the filesystem to find ALL .py files in the specified packages,
    not just importable modules. This ensures we hash files that may not
    be importable due to missing dependencies.

    Emits progress to stdout in format: [PREP 7/8] Hashing ciris_engine...
    This is parsed by the Android logcat reader for UI updates.

    Args:
        package_names: List of packages to verify (default: ["ciris_engine", "ciris_adapters"])
        save_to_file: Whether to save hashes to JSON file (default: True)

    Returns:
        Tuple of (success: bool, results: dict) where results contains:
        - modules_checked: int
        - modules_hashed: int
        - total_hash: str (combined hash of all module hashes)
        - errors: list of error messages
    """
    import hashlib
    import importlib

    if package_names is None:
        package_names = ["ciris_engine", "ciris_adapters"]

    results = {
        "modules_checked": 0,
        "modules_hashed": 0,
        "total_hash": "",
        "module_hashes": {},
        "errors": [],
    }

    all_hashes = []

    # PREP steps 7 and 8 are for code integrity (steps 1-6 are pydantic setup)
    prep_step = 7

    # Both PREP progress lines go out when hashing STARTS: it runs in the background now, and the client's splash
    # moves on at [8/8], so a late [8/8] would send it back to STARTING_SERVER after services had begun.
    for step, name in enumerate(package_names, start=prep_step):
        print(f"[{step}/8] Hashing {name}...", flush=True)

    for package_name in package_names:
        try:

            # Import the package to find its location
            package = importlib.import_module(package_name)
            if not hasattr(package, "__path__"):
                results["errors"].append(f"{package_name} is not a package")
                prep_step += 1
                continue

            # Get the package root directory
            package_path = Path(package.__path__[0])
            # Get parent directory to compute relative paths like "ciris_engine/core.py"
            root_dir = package_path.parent

            # Walk ALL .py files in the package directory
            file_count = 0
            for py_file in package_path.rglob("*.py"):
                results["modules_checked"] += 1
                try:
                    # Compute relative path from root (e.g., "ciris_engine/logic/core.py")
                    rel_path = str(py_file.relative_to(root_dir))
                    # Normalize path separators for cross-platform consistency
                    rel_path = rel_path.replace("\\", "/")

                    # Read and hash the file
                    with open(py_file, "rb") as f:
                        file_hash = hashlib.sha256(f.read()).hexdigest()

                    results["module_hashes"][rel_path] = file_hash
                    all_hashes.append(f"{rel_path}:{file_hash}")
                    results["modules_hashed"] += 1
                    file_count += 1

                except Exception as e:
                    if len(results["errors"]) < 20:
                        results["errors"].append(f"{py_file}: {e}")

            # Emit completion for this package
            print(f"Code integrity: {package_name}: {file_count} files hashed", flush=True)
            prep_step += 1

        except ImportError as e:
            results["errors"].append(f"Cannot import {package_name}: {e}")
            prep_step += 1
        except Exception as e:
            results["errors"].append(f"Failed to verify {package_name}: {e}")
            prep_step += 1

    # Compute combined hash of all files (deterministic order)
    if all_hashes:
        combined = "\n".join(sorted(all_hashes))
        results["total_hash"] = hashlib.sha256(combined.encode()).hexdigest()

    logger.info(
        f"Code integrity check: {results['modules_hashed']}/{results['modules_checked']} "
        f"files hashed, total_hash={results['total_hash'][:16] if results['total_hash'] else 'none'}..."
    )

    if results["errors"]:
        logger.warning(f"Code integrity errors: {results['errors'][:5]}...")

    # Save hashes to JSON file for CIRISVerify
    if save_to_file and results["module_hashes"]:
        _save_hashes_to_file(results)

    return True, results


def _start_background_integrity() -> "threading.Thread":
    """Hash the agent's files on a thread while the runtime starts (~3.5 s off the phone's startup path).

    Called after setup_android_environment (saving needs CIRIS_HOME). Attestation, the file's only reader, waits on
    hashes.expect_startup_hashes() for this boot's file instead of reading the last boot's.
    """
    import threading

    from ciris_engine.logic.services.infrastructure.authentication.attestation.hashes import expect_startup_hashes

    written = expect_startup_hashes()

    def run() -> None:
        try:
            ok, results = verify_code_integrity(save_to_file=True)
            if ok:
                logger.info(
                    f"Code integrity verified: {results['modules_hashed']} modules, hash={results['total_hash'][:16]}..."
                )
            else:
                logger.warning(f"Code integrity check failed: {results['errors']}")
        except Exception as e:  # never take the runtime down; attestation reports the missing file
            logger.error(f"Code integrity hashing failed: {e}", exc_info=True)
        finally:
            written.set()

    thread = threading.Thread(target=run, name="ciris-code-integrity", daemon=True)
    thread.start()
    return thread


# =============================================================================
# HARNESS PROPERTIES (debuggable builds only)
# =============================================================================
# An Android app takes no environment from its launcher (`am start` extras reach the Kotlin activity, not this
# Python), so a QA harness writes `debug.ciris.*` system properties with `adb shell setprop` -- the channel
# mock_llm_guard.ANDROID_RUN_KIND_PROP already uses for the run kind. Two more, read here before the runtime (and
# the embedded ciris-server node) starts:
#   debug.ciris.node_identity_ttl_s -> CIRIS_NODE_IDENTITY_TTL_S  (the node's identity lifetime; whole seconds >= 600,
#                                                                   the node's floor, CIRISServer src/identity_ttl.rs)
#   debug.ciris.mock_llm            -> CIRIS_MOCK_LLM              (exactly "true" or "1")
#   debug.ciris.rust_log            -> RUST_LOG                    (a tracing filter, e.g. "info,leviculum=debug", for
#                                                                   a packet trace; the phone's default is INFO)
# Honoured ONLY on a debuggable build: a release build never takes its identity lifetime, or a mock model, from a
# property. The mock LLM never loads unless explicitly requested; on a debug build this property is that request,
# and each honoured property is logged at INFO with its name and value so it is never silent. An environment
# variable already set wins.
HARNESS_TTL_PROP = "debug.ciris.node_identity_ttl_s"
HARNESS_MOCK_LLM_PROP = "debug.ciris.mock_llm"
HARNESS_RUST_LOG_PROP = "debug.ciris.rust_log"
#: What a tracing filter is made of: levels and `target=level` pairs, comma-separated.
_RUST_LOG_SHAPE = re.compile(r"[A-Za-z0-9_:=,.\-]{1,400}")
IDENTITY_TTL_ENV = "CIRIS_NODE_IDENTITY_TTL_S"
IDENTITY_TTL_FLOOR_S = 600
_FLAG_DEBUGGABLE = 0x2  # android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE


def _getprop(name: str) -> str:
    """One system property, empty when absent or unreadable."""
    try:
        import subprocess

        return (subprocess.run(["getprop", name], capture_output=True, text=True, timeout=5).stdout or "").strip()
    except Exception:  # noqa: BLE001 - absence is the normal case
        return ""


def _build_is_debuggable() -> Tuple[bool, str]:
    """(a build for tests, which check said so): ApplicationInfo.FLAG_DEBUGGABLE through Chaquopy's Java bridge, or the
    package name's `.debug` suffix. The build type `shrunk` is made like a release and has only the second; the
    released app's package never ends in it."""
    try:
        from java import jclass  # type: ignore[import-not-found]  # Chaquopy's bridge, on-device only

        app = jclass("com.chaquo.python.Python").getPlatform().getApplication()
        if app.getApplicationInfo().flags & _FLAG_DEBUGGABLE:
            return True, "ApplicationInfo.FLAG_DEBUGGABLE"
    except Exception:  # noqa: BLE001 - off-device, or a bridge without getApplication()
        pass
    return ANDROID_PACKAGE_NAME.endswith(".debug"), f"package name {ANDROID_PACKAGE_NAME!r}"


def apply_harness_properties(
    environ: "os._Environ[str] | dict[str, str]",
    getprop: Callable[[str], str] = _getprop,
    debuggable: Optional[Tuple[bool, str]] = None,
) -> List[str]:
    """Map the harness's debug.ciris.* properties into `environ`. Returns the variables it set."""
    wanted = {
        name: getprop(prop)
        for name, prop in (
            (IDENTITY_TTL_ENV, HARNESS_TTL_PROP),
            ("CIRIS_MOCK_LLM", HARNESS_MOCK_LLM_PROP),
            ("RUST_LOG", HARNESS_RUST_LOG_PROP),
        )
    }
    if not any(wanted.values()):
        return []
    is_debug, check = debuggable if debuggable is not None else _build_is_debuggable()
    if not is_debug:
        logger.warning(f"debug.ciris.* harness properties ignored: not a debuggable build ({check})")
        return []
    applied: List[str] = []
    ttl = wanted[IDENTITY_TTL_ENV]
    if ttl:
        if environ.get(IDENTITY_TTL_ENV, "").strip():
            logger.info(f"{HARNESS_TTL_PROP}={ttl!r} ignored: {IDENTITY_TTL_ENV} is already set in the environment")
        elif ttl.isdigit() and int(ttl) >= IDENTITY_TTL_FLOOR_S:
            environ[IDENTITY_TTL_ENV] = ttl
            applied.append(IDENTITY_TTL_ENV)
            logger.info(f"harness property honoured ({check}): {HARNESS_TTL_PROP}={ttl} -> {IDENTITY_TTL_ENV}")
        else:
            logger.warning(f"{HARNESS_TTL_PROP}={ttl!r} ignored: not whole seconds >= {IDENTITY_TTL_FLOOR_S}")
    mock = wanted["CIRIS_MOCK_LLM"]
    if mock:
        if environ.get("CIRIS_MOCK_LLM", "").strip():
            logger.info(f"{HARNESS_MOCK_LLM_PROP}={mock!r} ignored: CIRIS_MOCK_LLM is already set in the environment")
        elif mock in ("true", "1"):
            environ["CIRIS_MOCK_LLM"] = "true"
            applied.append("CIRIS_MOCK_LLM")
            logger.info(f"harness property honoured ({check}): {HARNESS_MOCK_LLM_PROP}={mock} -> CIRIS_MOCK_LLM=true "
                        "(the MOCK LLM, explicitly requested)")
        else:
            logger.warning(f"{HARNESS_MOCK_LLM_PROP}={mock!r} ignored: only \"true\" or \"1\" request the mock LLM")
    rust_log = wanted["RUST_LOG"]
    if rust_log:
        if environ.get("RUST_LOG", "").strip():
            logger.info(f"{HARNESS_RUST_LOG_PROP}={rust_log!r} ignored: RUST_LOG is already set in the environment")
        elif _RUST_LOG_SHAPE.fullmatch(rust_log):
            environ["RUST_LOG"] = rust_log
            applied.append("RUST_LOG")
            logger.info(f"harness property honoured ({check}): {HARNESS_RUST_LOG_PROP}={rust_log} -> RUST_LOG "
                        "(the node's log filter, raised for this run)")
        else:
            logger.warning(f"{HARNESS_RUST_LOG_PROP}={rust_log!r} ignored: not a tracing filter "
                           "(levels and target=level pairs, comma-separated)")
    return applied


def setup_android_environment():
    """Configure environment for Android on-device operation.

    Uses the centralized ensure_ciris_home_env() for cross-platform CIRIS_HOME setup,
    then loads .env if present.

    First-run detection is handled by is_first_run() which is Android-aware.
    """
    from dotenv import load_dotenv

    if "ANDROID_DATA" not in os.environ:
        logger.warning("ANDROID_DATA not set - not running on Android?")
        return

    # Use centralized path resolution for CIRIS_HOME setup
    # This handles all platforms: Android, iOS, Linux, macOS, Windows, Docker
    from ciris_engine.logic.utils.path_resolution import ensure_ciris_home_env, get_data_dir, get_logs_dir

    # This sets CIRIS_HOME, CIRIS_DATA_DIR, and creates directories
    ciris_home = ensure_ciris_home_env()

    # Before the .env is read and before a log or the store is open: see the module.
    from ciris_engine.logic.setup.pending_reset import finish_pending_reset

    finish_pending_reset(ciris_home)

    data_dir = get_data_dir()
    logs_dir = get_logs_dir()

    # Ensure logs directory exists (ensure_ciris_home_env creates home and data)
    logs_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Android paths: CIRIS_HOME={ciris_home}, data={data_dir}, logs={logs_dir}")

    # Load .env file if it exists (sets OPENAI_API_KEY, OPENAI_API_BASE, etc.)
    env_file = ciris_home / ".env"
    if env_file.exists():
        logger.info(f"Loading configuration from {env_file}")
        # The run-mode override is ENVIRONMENT-WINS by contract (node_only.py:
        # CIRIS_RUN_WITHOUT_AI=false in the environment vetoes a recorded true,
        # for one run). override=True would replace the process value with the
        # file's before node_only_config() ever reads it, so the documented
        # override silently did nothing on-device. Carry the process values across.
        _run_mode_overrides = {
            k: os.environ[k] for k in ("CIRIS_RUN_WITHOUT_AI", "CIRIS_NODE_KEY_ID") if k in os.environ
        }
        load_dotenv(env_file, override=True)
        for k, v in _run_mode_overrides.items():
            if os.environ.get(k) != v:
                logger.info(f"{k}={v!r} from the process environment wins over the .env value {os.environ.get(k)!r}")
                os.environ[k] = v
        # The data dir is <home>/data, whatever .env says: setup before 3.0.4 recorded <home> there, which
        # points the node's keyring away from its sealed seed (the iOS no-AI start failure).
        if os.environ.get("CIRIS_DATA_DIR") != str(data_dir):
            logger.info(f"CIRIS_DATA_DIR {os.environ.get('CIRIS_DATA_DIR')!r} from .env replaced by {str(data_dir)!r}")
            os.environ["CIRIS_DATA_DIR"] = str(data_dir)
        logger.info(f"Loaded .env - OPENAI_API_KEY set: {bool(os.environ.get('OPENAI_API_KEY'))}")
        logger.info(f"Loaded .env - OPENAI_API_BASE set: {bool(os.environ.get('OPENAI_API_BASE'))}")
    else:
        logger.info(f"No .env file at {env_file} - is_first_run() will detect this")

    # Disable ciris.ai cloud components
    os.environ["CIRIS_OFFLINE_MODE"] = "true"
    os.environ["CIRIS_CLOUD_SYNC"] = "false"

    # An offline mobile node has no registry entry, so skip the Agent-build-record
    # fetch: it blocks ~27s to reach exactly the L4-skipped state an unregistered
    # build lands in anyway (CIRISVerify#212). Skipping is free correctness, not a
    # relaxation.
    os.environ.setdefault("CIRIS_ATTESTATION_SKIP_REGISTRY", "true")
    #
    # The budget is NOT relaxed here. It used to set 45 as belt-and-suspenders,
    # and that was wrong twice over. First, it never applied: the value was read
    # into a module-level constant when authentication.service was imported,
    # which happens before this line runs, so the runtime enforced 20 while the
    # log claimed we had asked for 45. Second, and the reason it is not simply
    # moved earlier — an attestation always completes within 20s, registry entry
    # or not. A build that cannot is a verifier bug to file, and buying it 25
    # more seconds only converts a fast degrade into a slow one. The wait is now
    # bounded by the budget itself (verifier_runner.attestation_deadline_seconds),
    # so exceeding it degrades to an unverified attestation instead of hanging.

    # The QA harness's debug.ciris.* properties (debuggable builds only), after .env so a value set there wins too,
    # and before the filter default below so `debug.ciris.rust_log` can raise it.
    apply_harness_properties(os.environ)

    # The node's log filter (Rust `tracing`). Whoever initialises tracing first reads RUST_LOG, the agent
    # (substrate_logging.install_substrate_tracing passes no filter when RUST_LOG is set) or the node itself, so
    # what is set here is what the whole process logs at.
    #
    # INFO for every target. This used to be `ciris_edge=debug,leviculum=debug,reticulum_core=debug`, widened to
    # watch one delivery path on-device (CIRISAgent#927). At debug the transport emits an event per packet, and
    # every layer formats an admitted event before Python drops it by level: a real cost on a call's media path
    # (see PHONE_RUST_LOG). Everything diagnosed from a phone's log since was INFO or WARN.
    #
    # `setdefault`: a RUST_LOG in the process environment or the home's .env wins, on any build. For a packet
    # trace on a DEBUGGABLE build: `adb shell setprop debug.ciris.rust_log info,leviculum=debug`, then restart
    # the app (apply_harness_properties above; a release build ignores the property).
    from ciris_engine.logic.utils.substrate_logging import PHONE_RUST_LOG

    os.environ.setdefault("RUST_LOG", PHONE_RUST_LOG)

    # Optimize for low-resource devices
    os.environ.setdefault("CIRIS_MAX_WORKERS", "1")
    os.environ.setdefault("CIRIS_LOG_LEVEL", "INFO")
    # Loopback: the app is this API's only caller, and it was reachable from the whole Wi-Fi. `setdefault`, so
    # a CIRIS_API_HOST in the process environment or the home's .env still wins. The shell's
    # `http://localhost:8080` is unaffected: uvicorn on 127.0.0.1 is IPv4 only, exactly as it was on 0.0.0.0.
    from ciris_engine.constants import PHONE_API_BIND_HOST

    os.environ.setdefault("CIRIS_API_HOST", PHONE_API_BIND_HOST)
    os.environ.setdefault("CIRIS_API_PORT", "8080")


async def start_mobile_runtime():
    """Start the full CIRIS runtime with API adapter for Android.

    Auto-loads adapters based on platform capabilities:
    - api: Always loaded (core functionality)
    - ciris_hosted_tools: Loaded when Google Play Services available (web search, etc.)
    """
    from ciris_engine.config.ciris_services import get_billing_url, get_proxy_url
    from ciris_engine.logic.adapters.api.config import ANDROID_API_IDENTITY_HOST, phone_api_config
    from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
    from ciris_engine.logic.utils.runtime_utils import load_config
    from ciris_engine.schemas.runtime.adapter_management import AdapterConfig

    logger.info("Starting CIRIS on-device runtime...")
    logger.info(f"LLM endpoint configured: {bool(os.environ.get('OPENAI_API_BASE'))}")

    # On Android, we skip file-based config loading and use defaults directly
    # since the app doesn't have access to config/essential.yaml
    # The path resolution in EssentialConfig will use CIRIS_HOME env var
    # which was set by setup_android_environment()
    from ciris_engine.logic.utils.path_resolution import get_ciris_home, get_data_dir
    from ciris_engine.schemas.config.essential import DatabaseConfig, EssentialConfig, SecurityConfig

    # Get Android-specific paths
    ciris_home = get_ciris_home()
    data_dir = get_data_dir()

    # Create security config with absolute paths (Android CWD is read-only)
    security_config = SecurityConfig(
        secrets_key_path=ciris_home / ".ciris_keys",
    )

    # Create database config with absolute paths
    db_config = DatabaseConfig(
        main_db=data_dir / "ciris_engine.db",
        secrets_db=data_dir / "secrets.db",
        audit_db=data_dir / "ciris_audit.db",
    )

    # Create config with Android-specific paths
    app_config = EssentialConfig(
        security=security_config,
        database=db_config,
        template_directory=ciris_home / "ciris_templates",
    )
    logger.info(f"Using Android config - CIRIS_HOME: {ciris_home}, data_dir: {data_dir}")

    # The API adapter. It LISTENS on loopback (or where CIRIS_API_HOST says); a browser on this phone reaches
    # an OAuth callback at http://127.0.0.1:8080 either way. Its IDENTITY stays the one every Android install
    # has had since its first start, `api_0.0.0.0_8080`: stored memories, adapter settings and the observer
    # certificate name that string (APIAdapterConfig.identity_host), so it does not follow the listener.
    api_config = phone_api_config(ANDROID_API_IDENTITY_HOST, port=8080)
    logger.info("API endpoint: http://%s:%s (identity %s)", api_config.host, api_config.port, api_config.identity())

    # Bootstrap with API adapter only
    # Other adapters (ciris_hosted_tools, ciris_accord_metrics, etc.) are loaded from:
    # 1. Graph config via load_saved_adapters_from_graph (normal restart)
    # 2. CIRIS_ADAPTER env via load_post_setup_adapters_for_resume (first restart after setup)
    adapter_types = ["api"]
    adapter_configs = {"api": AdapterConfig(adapter_type="api", enabled=True, settings=api_config.model_dump())}
    logger.info("Bootstrap adapters: ['api'] - additional adapters loaded from graph/resume")

    startup_channel_id = api_config.get_home_channel_id()

    # Create the full CIRIS runtime
    runtime = CIRISRuntime(
        adapter_types=adapter_types,
        essential_config=app_config,
        startup_channel_id=startup_channel_id,
        adapter_configs=adapter_configs,
        interactive=False,  # No interactive CLI on Android
        host=api_config.host,
        port=8080,
    )
    global _event_loop, _runtime_ref
    _event_loop = asyncio.get_running_loop()
    _runtime_ref = runtime

    # Initialize all services (22 services, buses, etc.)
    logger.info("Initializing CIRIS services...")
    await runtime.initialize()
    logger.info("CIRIS runtime initialized successfully")

    # Run the runtime (includes API server and agent processor)
    try:
        await runtime.run()
    except KeyboardInterrupt:
        logger.info("Runtime interrupted, shutting down...")
        runtime.request_shutdown("User interrupt")
    except Exception as e:
        logger.error(f"Runtime error: {e}", exc_info=True)
        runtime.request_shutdown(f"Error: {e}")
    finally:
        await runtime.shutdown()


def clear_signing_key() -> bool:
    """Clear the agent signing key from CIRISVerify.

    This properly deletes both the encrypted key file AND the AES wrapper
    key from Android Keystore. Called from Kotlin when user requests
    "Re-run Setup Wizard".

    Returns:
        True if key was deleted, False if no key existed or deletion failed.
    """
    try:
        from ciris_engine.logic.services.infrastructure.authentication.verifier_singleton import get_verifier

        verifier = get_verifier()
        if verifier is None:
            logger.warning("[clear_signing_key] CIRISVerify not initialized, nothing to clear")
            return True  # Nothing to clear is success

        if not verifier.has_key_sync():
            logger.info("[clear_signing_key] No signing key present, nothing to clear")
            return True

        logger.info("[clear_signing_key] Deleting signing key via CIRISVerify FFI...")
        result = verifier.delete_key_sync()
        logger.info(f"[clear_signing_key] delete_key_sync returned: {result}")
        return result
    except Exception as e:
        logger.error(f"[clear_signing_key] Failed to clear signing key: {e}", exc_info=True)
        return False


def on_trim_memory(level: str) -> str:
    """Android asked for memory back (ComponentCallbacks2.onTrimMemory).

    Called by PythonRuntimeService on a background thread. The release itself
    is done right here, synchronously, on this thread: it must work even when
    the event loop is wedged, and on a budget phone the alternative to
    answering the OS is being killed by it. The running resource monitor is
    told afterwards so the release shows in telemetry and the next limit check
    sees the post-release figure. Works in run-without-AI too, where there is
    no runtime to tell.
    """
    from ciris_engine.logic.utils.memory_release import release_memory

    result = release_memory(trigger=f"host:{level}")
    logger.warning(
        "onTrimMemory(%s): rss %d -> %d MB, reclaimed %d MB via %s in %d ms",
        level,
        result.rss_before_mb,
        result.rss_after_mb,
        result.reclaimed_mb,
        result.platform_call,
        result.duration_ms,
    )
    loop, runtime = _event_loop, _runtime_ref
    if loop is not None and runtime is not None and not loop.is_closed():
        monitor = getattr(runtime, "resource_monitor_service", None) or getattr(
            getattr(runtime, "service_initializer", None), "resource_monitor_service", None
        )
        if monitor is not None:
            loop.call_soon_threadsafe(monitor.record_release, result)
    return result.model_dump_json()


def node_enter_background(deadline_secs: float = 5.0) -> str:
    """The app has been in the background past the callback grace: put the node to sleep.

    Called by the Kotlin shell (NodeLifecycle) on its one lifecycle thread, in
    the order the lifecycle events happened; blocks for up to the deadline.
    Everything that matters is in ciris_engine.logic.utils.node_lifecycle,
    which never raises. Returns the result as JSON.
    """
    from ciris_engine.logic.utils.node_lifecycle import sleep_node

    return sleep_node(float(deadline_secs), "host:android").model_dump_json()


def node_live_calls() -> str:
    """Whether a call is live, asked at the moment the app is left. In the words `node_enter_background` uses."""
    from ciris_engine.logic.utils.node_lifecycle import SKIPPED_CALL_LIVE, live_call_counts
    from ciris_engine.schemas.runtime.node_lifecycle import NodeLifecycleAction, NodeLifecycleResult

    calls = live_call_counts()
    return NodeLifecycleResult(
        action=NodeLifecycleAction.BACKGROUND,
        trigger="host:android",
        called=False,
        ok=False,
        duration_ms=0,
        skipped=SKIPPED_CALL_LIVE if calls.total else None,
        calls_joined=calls.joined,
        calls_ringing=calls.ringing,
    ).model_dump_json()


def node_enter_foreground() -> str:
    """The app is in use again: wake the node, if it was put to sleep. Same thread, same rules."""
    from ciris_engine.logic.utils.node_lifecycle import wake_node

    return wake_node("host:android").model_dump_json()


def _say_if_storage_is_full(error: Exception) -> None:
    """Whatever failed: with nowhere left to write, that is the reason, and one the person can do something about.

    An update unpacks its libraries again, so it meets this too. The engine says it by itself (DiskSpaceError).
    """
    import shutil

    if type(error).__name__ == "DiskSpaceError":
        return
    try:
        free_mb = shutil.disk_usage(CHAQUOPY_BASE_PATH if os.path.isdir(CHAQUOPY_BASE_PATH) else "/data").free / 1048576
    except OSError:
        return  # not known; what failed is said all the same
    if free_mb < 100:
        print(f"[FATAL_CODE] disk_space free_mb={free_mb:.1f} required_mb=250", flush=True)


def main():
    """Main entrypoint for Android app."""
    import threading

    global _pydantic_ready
    logger.info("CIRIS Mobile - Full On-Device Runtime (LLM Remote)")
    try:
        # Tried when this module was imported, and an import happens once in a process. Another start tries it again.
        if not _pydantic_ready:
            _pydantic_ready = setup_pydantic_core()
            if not _pydantic_ready:
                raise RuntimeError("one of its libraries could not be unpacked")
        setup_android_environment()
        # After the environment, never before: importing ciris_engine reads env at import time (see
        # setup_android_environment). Then hash in the background, overlapping the runtime's start instead of delaying it.
        _start_background_integrity()

        # "Run without AI" (CIRISAgent#1149): the owner chose a node with no brain.
        # The node serves in this thread on the wizard's home and key alias; no
        # runtime, no API adapter, no LLM. The client talks to the node on :4243.
        from ciris_engine import node_only

        _node_only = node_only.node_only_config()
        if _node_only is not None:
            logger.info("Run without AI: starting ciris-server node only (no runtime)")
            node_only.run_headless(_node_only)

        asyncio.run(start_mobile_runtime())
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        # An emergency stop does not raise: the agent stays up HELD until the owner resumes it
        # (ciris_engine/logic/utils/emergency_stop.py). Anything that reaches here is a real failure.
        logger.error(f"Server error: {e}", exc_info=True)
        # Output fatal error in a format the mobile UI can detect and display
        error_msg = str(e)
        _say_if_storage_is_full(e)
        print(f"[FATAL] {error_msg}", flush=True)
        print(f"[FATAL_EXIT] CIRIS cannot start: {error_msg}", flush=True)
        import sys

        sys.exit(1)


if __name__ == "__main__":
    main()
