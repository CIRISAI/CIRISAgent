"""The long jump starts from the oldest data this code must read, and never from none."""

import importlib.util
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
    assert "-name ciris_engine.db" in fetch and "exit 1" in fetch.split("-name ciris_engine.db", 1)[1]
