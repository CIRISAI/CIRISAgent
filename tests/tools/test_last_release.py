"""The newest released version is found among tags, and a version is not updated from itself (CIRISAgent#1559)."""

import subprocess
import sys
from pathlib import Path

from tools.release.last_release import newest, released

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "release" / "last_release.py"

AS_GIT_PRINTS = [
    "6f1c0d2a9b3e4f5a6b7c8d9e0f1a2b3c4d5e6f70\trefs/tags/v3.1.4-stable",
    "7a2d1e3b0c4f5a6b7c8d9e0f1a2b3c4d5e6f7081\trefs/tags/v3.1.10-stable",
    "8b3e2f4c1d5a6b7c8d9e0f1a2b3c4d5e6f708192\trefs/tags/v3.1.9-stable",
    "9c4f3a5d2e6b7c8d9e0f1a2b3c4d5e6f70819203\trefs/tags/v3.0.12-stable",
]


def test_the_newest_is_found_by_its_numbers_not_by_its_letters() -> None:
    """As text, 3.1.9 comes after 3.1.10."""
    assert newest(AS_GIT_PRINTS) == "v3.1.10-stable"


def test_bare_names_are_read_too() -> None:
    assert newest(["v2.9.9-stable", "v3.0.0-stable\n"]) == "v3.0.0-stable"


def test_one_tag_can_be_left_out() -> None:
    assert newest(AS_GIT_PRINTS, leave_out="v3.1.10-stable") == "v3.1.9-stable"


def test_leaving_out_a_tag_that_is_not_there_changes_nothing() -> None:
    assert newest(AS_GIT_PRINTS, leave_out="v3.2.0-stable") == "v3.1.10-stable"


def test_what_is_no_release_is_passed_over() -> None:
    lines = [
        "v3.2.0-rc1",
        "v3.2.0",
        "3.1.6-stable",
        "v3.1.6-stable-signed",
        "latest",
        "",
        "   ",
        "abc\trefs/tags/v9.9.9-beta",
        "v3.1.6-stable",
    ]
    assert released(lines) == ["v3.1.6-stable"]


def test_each_release_is_named_once_and_the_oldest_comes_first() -> None:
    assert released(["v3.1.6-stable", "x\trefs/tags/v3.1.6-stable", "v3.1.5-stable"]) == [
        "v3.1.5-stable",
        "v3.1.6-stable",
    ]


def test_none_at_all_is_none() -> None:
    assert newest([]) is None and newest(["v3.1.6-stable"], leave_out="v3.1.6-stable") is None


def _run(given: str, *arguments: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-I", str(TOOL), *arguments], input=given, capture_output=True, text=True, timeout=60
    )


def test_the_command_prints_the_tag_alone() -> None:
    done = _run("\n".join(AS_GIT_PRINTS) + "\n", "--not", "v3.1.10-stable")
    assert done.returncode == 0 and done.stdout == "v3.1.9-stable\n"


def test_the_command_fails_when_nothing_was_released() -> None:
    """An empty answer from the remote must stop the check, not start it from nothing."""
    done = _run("")
    assert done.returncode == 1 and done.stdout == "" and "no released version" in done.stderr
