"""The long jump starts from the oldest data this code must read, and never from none."""

import importlib.util
import io
import zipfile
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "pick_upgrade_fixture", _ROOT / "tools" / "dev" / "pick_upgrade_fixture.py"
)
assert _spec and _spec.loader
picker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(picker)

TAGS = [
    "refs/tags/v3.0.10-stable",
    "refs/tags/v2.24.4-stable",
    "refs/tags/v3.0.2-stable",
    "refs/tags/v3.1.0-stable",
    "refs/tags/v3.2.0-stable",
    "refs/tags/v3.0.2-rc1",
]


def _kept(*artifacts):
    return lambda name: [a for a in artifacts if a["name"] == name]


def _artifact(name, number, expired=False):
    return {"name": name, "id": number, "expired": expired}


def test_the_longest_jump_is_asked_for_first_and_versions_compare_as_numbers():
    assert picker.names(TAGS, (3, 1, 0)) == [
        "upgrade-fixture-3.0.2-stable-qa-full",
        "upgrade-fixture-3.0.2-stable-memory-burst",
        "upgrade-fixture-3.0.10-stable-qa-full",
        "upgrade-fixture-3.0.10-stable-memory-burst",
        "upgrade-fixture-3.1.0-stable-qa-full",
        "upgrade-fixture-3.1.0-stable-memory-burst",
    ]


def test_neither_a_newer_version_nor_one_before_3_0_is_asked_for():
    wanted = " ".join(picker.names(TAGS, (3, 1, 0)))
    assert "3.2.0" not in wanted, "a newer one tests a downgrade"
    assert "2.24.4" not in wanted, "3.0 was a new installation"


def test_an_expired_one_is_passed_over_and_the_id_comes_along():
    old, new = "upgrade-fixture-3.0.2-stable-qa-full", "upgrade-fixture-3.0.10-stable-qa-full"
    kept = _kept(_artifact(old, 1, expired=True), _artifact(new, 2, expired=True), _artifact(new, 3))
    assert picker.pick([old, new], kept) == (new, 3)


def test_nothing_kept_is_no_answer():
    assert picker.pick(["upgrade-fixture-3.0.2-stable-qa-full"], _kept()) is None


def test_reads_the_repo_version():
    assert picker.current_version() >= (3, 1, 0)


def test_the_job_stops_when_the_fixture_brought_no_database():
    """With an empty folder the agent starts as new, everything is green and no upgrade was tested."""
    steps = yaml.safe_load((_ROOT / ".github/workflows/upgrade-longjump.yml").read_text(encoding="utf-8"))["jobs"]
    [fetch] = [s["run"] for job in steps.values() for s in job["steps"] if s.get("id") == "fixture"]
    # The tool says no (below), and the shell stops at a plain assignment that failed.
    assert fetch.startswith("set -euo pipefail\n") and "\nNAME=$(python3 tools/dev/pick_upgrade_fixture.py " in fetch


def test_a_fixture_is_unpacked_into_its_own_folder_and_has_to_bring_a_database(tmp_path):
    def archive(**files):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            for name, data in files.items():
                z.writestr(name.replace("__", "/") + ".db", data)
        return buffer.getvalue()

    assert picker.unpack(archive(data__ciris_engine=b"x", audit=b"y"), tmp_path / "a")
    assert (tmp_path / "a" / "data" / "ciris_engine.db").read_bytes() == b"x"
    assert not picker.unpack(archive(ciris_engine=b""), tmp_path / "b"), "an empty one would start as a new agent"
    assert not picker.unpack(archive(audit=b"y"), tmp_path / "c")


def test_the_tool_fails_when_the_fixture_brought_no_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(picker, "_ask", lambda path: {"artifacts": [_artifact("one", 7)]})
    monkeypatch.setattr(picker, "_download", lambda repo, artifact: b"")
    for brought, code in ((False, 1), (True, 0)):
        monkeypatch.setattr(picker, "unpack", lambda archive, into, brought=brought: brought)
        assert picker.main(["x", "--repo", "a/b", "--name", "one", "--into", str(tmp_path)]) == code
    assert capsys.readouterr().out == "one\n"
