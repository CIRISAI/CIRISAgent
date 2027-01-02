"""The iOS Resources.zip carries the engine this release ships, not an old one.

The zip is a committed artifact, and CI signs the iOS build manifest from the
engine inside it. Through 2.21.0 its ciris_engine was still 2.18.0: every
release since registered a stale tree as its iOS build, while the zip's
localization and native libraries were refreshed. Sync it with
tools/build_mobile.sh's rsync step, then
`python3 tools/update_substrate_libs.py --platform ios --rebuild-zip-only`.
"""

import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ZIP = ROOT / "apps" / "ios" / "Resources.zip"


def _version(text: str) -> str:
    match = re.search(r'^CIRIS_VERSION = "([^"]+)"', text, re.M)
    assert match, "no CIRIS_VERSION"
    return match.group(1)


def test_the_bundled_engine_version_matches_the_source():
    with zipfile.ZipFile(ZIP) as z:
        bundled = _version(z.read("app/ciris_engine/constants.py").decode("utf-8"))
    assert bundled == _version((ROOT / "ciris_engine" / "constants.py").read_text(encoding="utf-8"))


def test_the_bundle_carries_no_build_secrets():
    with zipfile.ZipFile(ZIP) as z:
        assert not [n for n in z.namelist() if "_build_secrets" in n]


def _python_files_the_manifest_leaves_out(names):
    """Of a bundle's files, the Python files of the agent that the canonical staging does not ship.

    The build manifest is made from that staging. Verify 27.7.0 refuses an install that holds Python files its
    manifest doesn't list (CIRISAgent#1573: three test files of the Verify adapter were in the bundle of 3.1.6).
    """
    from tools.dev.stage_runtime import CANONICAL_RULES

    ours = ("app/ciris_engine/", "app/ciris_adapters/")
    return sorted(
        name
        for name in names
        if name.startswith(ours) and name.endswith(".py") and CANONICAL_RULES.is_exempt(Path(name[len("app/") :]))
    )


def test_the_bundle_holds_no_python_file_that_its_manifest_leaves_out():
    with zipfile.ZipFile(ZIP) as z:
        assert not _python_files_the_manifest_leaves_out(z.namelist())


def test_a_test_file_in_a_bundle_is_found():
    """The check above would be green for nothing if it could not see one."""
    names = [
        "app/ciris_engine/constants.py",
        "app/ciris_adapters/ciris_verify/tests/test_loader.py",
        "app/ciris_adapters/weather/examples/ask.py",
        "python/lib/python3.10/distutils/tests/test_util.py",  # not ours: Python's own
    ]
    assert _python_files_the_manifest_leaves_out(names) == [
        "app/ciris_adapters/ciris_verify/tests/test_loader.py",
        "app/ciris_adapters/weather/examples/ask.py",
    ]


def test_the_scripts_that_fill_the_bundle_leave_tests_out():
    """Each copy of the agent's code into the bundle names `tests/` among what it leaves out."""
    for script in ("apps/ios/scripts/rebuild_resources_zip.sh", "tools/build_mobile.sh"):
        text = (ROOT / script).read_text(encoding="utf-8")
        commands = text.replace("\\\n", " ").splitlines()  # a command over several lines is one
        ours = [c for c in commands if "rsync -a --delete" in c and ("ciris_engine/" in c or "ciris_adapters/" in c)]
        assert len(ours) >= 2, f"{script}: the copies of the agent's code were not found"
        for copy in ours:
            assert "--exclude='tests/'" in copy and "--exclude='examples/'" in copy, f"{script}: {copy}"
