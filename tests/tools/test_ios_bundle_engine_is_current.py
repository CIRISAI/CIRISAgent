"""The iOS Resources.zip carries the engine this release ships, not an old one.

The zip is a committed artifact, and CI signs the iOS build manifest from the
engine inside it. Through 2.21.0 its ciris_engine was still 2.18.0: every
release since registered a stale tree as its iOS build, while the zip's
localization and native libraries were refreshed. Sync it with
tools/build_mobile.sh's rsync step, then
`python3 tools/update_substrate_libs.py --platform ios --rebuild-zip-only`.
"""

import re
import subprocess
import zipfile
from pathlib import Path

import pytest

import tools.update_substrate_libs as usl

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


#: Of a bundle's files, the Python files of the agent that the canonical staging does not ship. The build manifest is
#: made from that staging, and Verify 27.7.0 refuses an install that holds Python files its manifest doesn't list
#: (CIRISAgent#1573: three test files of the Verify adapter were in the bundle of 3.1.6). The rule is the one the
#: rebuild itself refuses by.
_python_files_the_manifest_leaves_out = usl.agent_files_the_manifest_leaves_out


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


def test_the_script_takes_out_what_is_already_there_in_every_mode():
    """Leaving `tests/` out of a copy does not remove a copy an earlier run made, and `--no-sync` copies nothing. So
    the removal stands outside the copy's branch (at the start of a line), after the copies and before the zip."""
    lines = (ROOT / "apps/ios/scripts/rebuild_resources_zip.sh").read_text(encoding="utf-8").splitlines()
    last_copy = max(i for i, line in enumerate(lines) if "rsync -a" in line)
    loop = next(i for i, line in enumerate(lines) if line.startswith("for AGENT_CODE in"))
    removal = next(i for i, line in enumerate(lines) if "-name tests -o -name examples" in line and "rm -rf" in line)
    written = next(i for i, line in enumerate(lines) if line.startswith("zip -q -r"))
    assert last_copy < loop < removal < written


def test_no_tracked_copy_in_the_bundles_folder_is_one_the_manifest_leaves_out():
    """Copies of the Verify adapter are tracked under apps/ios/Resources/app, and the zip is written from that folder.
    A tracked test file there comes back with every checkout."""
    listed = subprocess.run(
        ["git", "ls-files", "apps/ios/Resources/app"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if listed.returncode != 0:
        pytest.skip("not a git checkout")
    names = [name[len("apps/ios/Resources/") :] for name in listed.stdout.splitlines()]
    assert not _python_files_the_manifest_leaves_out(names)


def _a_resources_folder(tmp_path, monkeypatch, with_a_test_file):
    """A small stand-in for apps/ios with a bundle from before, and Python's zipfile in place of the zip program."""
    ios = tmp_path / "ios"
    resources = ios / "Resources"
    (resources / "app/ciris_engine").mkdir(parents=True)
    (resources / "app/ciris_engine/constants.py").write_text("new", encoding="utf-8")
    if with_a_test_file:
        (resources / "app/ciris_adapters/ciris_verify/tests").mkdir(parents=True)
        (resources / "app/ciris_adapters/ciris_verify/tests/test_loader.py").write_text("x", encoding="utf-8")
    with zipfile.ZipFile(ios / "Resources.zip", "w") as z:
        z.writestr("app/ciris_engine/constants.py", "old")

    def zipped(cmd, check=True):
        assert cmd[:3] == ["zip", "-q", "-r"] and cmd[4] == "."
        with zipfile.ZipFile(cmd[3], "w") as z:
            for file in sorted(resources.rglob("*")):
                if file.is_file():
                    z.write(file, file.relative_to(resources).as_posix())

    monkeypatch.setattr(usl, "IOS_APP_DIR", ios)
    monkeypatch.setattr(usl, "IOS_RESOURCES_DIR", resources)
    monkeypatch.setattr(usl, "run_cmd", zipped)
    monkeypatch.chdir(tmp_path)  # the rebuild changes the folder it works in; this puts it back afterwards
    return ios


def test_a_rebuild_that_would_carry_a_test_file_is_refused(tmp_path, monkeypatch):
    ios = _a_resources_folder(tmp_path, monkeypatch, with_a_test_file=True)
    with pytest.raises(SystemExit) as refused:
        usl.rebuild_resources_zip()
    assert "app/ciris_adapters/ciris_verify/tests/test_loader.py" in str(refused.value)
    with zipfile.ZipFile(ios / "Resources.zip") as z:
        assert z.read("app/ciris_engine/constants.py") == b"old"  # the bundle from before is untouched
    assert not (ios / "Resources.zip.rebuild").exists()


def test_a_rebuild_without_one_replaces_the_bundle(tmp_path, monkeypatch):
    ios = _a_resources_folder(tmp_path, monkeypatch, with_a_test_file=False)
    usl.rebuild_resources_zip()
    with zipfile.ZipFile(ios / "Resources.zip") as z:
        assert z.read("app/ciris_engine/constants.py") == b"new"
