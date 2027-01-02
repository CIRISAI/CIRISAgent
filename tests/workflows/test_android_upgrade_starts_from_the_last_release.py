"""The check of an update on Android starts from the newest release, not from a version written into it (CIRISAgent#1559).

The workflow named `v3.1.0-stable` as the version to update from. Five releases later it still did, so the check said
nothing about the phones people had.
"""

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "android-upgrade.yml"
A_RELEASE = re.compile(r"v\d+\.\d+\.\d+-stable")


def _workflow() -> Dict[Any, Any]:
    loaded: Dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return loaded


def _steps() -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = _workflow()["jobs"]["upgrade"]["steps"]
    return steps


def _from_step() -> Dict[str, Any]:
    return next(step for step in _steps() if step.get("id") == "from")


def test_no_released_version_is_written_into_the_workflow() -> None:
    lines = [line for line in WORKFLOW.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]
    named = [line.strip() for line in lines if A_RELEASE.search(line)]
    assert named == [], f"a version written here goes stale: {named}"


def test_by_hand_the_version_is_empty_unless_named() -> None:
    # yaml reads the key `on` as True
    asked = _workflow()[True]["workflow_dispatch"]["inputs"]["from_version"]
    assert asked["default"] == ""


def test_the_old_app_is_built_from_what_the_step_found() -> None:
    steps = _steps()
    found = next(number for number, step in enumerate(steps) if step.get("id") == "from")
    old = next(number for number, step in enumerate(steps) if step.get("with", {}).get("path") == "old")
    assert found < old, "the version is found before the old app is checked out"
    assert steps[old]["with"]["ref"] == "${{ steps.from.outputs.from }}"


def test_the_repository_is_there_before_the_step_reads_it() -> None:
    """The step reads this tree's version and the tool, so the tree has to be checked out first."""
    steps = _steps()
    found = next(number for number, step in enumerate(steps) if step.get("id") == "from")
    assert any("actions/checkout" in step.get("uses", "") and "with" not in step for step in steps[:found])


def test_nothing_reaches_the_script_except_through_the_environment() -> None:
    """What a person types by hand is text, and text set into a script runs (CIRISAgent#964)."""
    step = _from_step()
    assert "${{" not in step["run"]
    assert step["env"] == {"NAMED": "${{ inputs.from_version }}"}


def _run_the_step(tmp_path: Path, named: str, tags: str) -> "subprocess.CompletedProcess[str]":
    """The step's own script, with a `git` that answers the given tags in place of the network."""
    tools = tmp_path / "bin"
    tools.mkdir()
    listed = tmp_path / "tags.txt"
    listed.write_text(tags, encoding="utf-8")
    git = tools / "git"
    git.write_text(f'#!/bin/sh\ncat "{listed}"\n', encoding="utf-8")
    git.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_text(_from_step()["run"], encoding="utf-8")
    (tmp_path / "output").write_text("", encoding="utf-8")
    environment = {
        "PATH": f"{tools}:{os.environ['PATH']}",
        "NAMED": named,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    return subprocess.run(
        ["bash", "-e", str(script)], cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60
    )


TAGS = "a\trefs/tags/v3.1.5-stable\nb\trefs/tags/v3.1.6-stable\nc\trefs/tags/v3.1.10-stable\n"


def test_with_nothing_named_the_newest_release_is_taken(tmp_path: Path) -> None:
    done = _run_the_step(tmp_path, "", TAGS)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text(encoding="utf-8") == "from=v3.1.10-stable\n"
    assert "v3.1.10-stable" in (tmp_path / "summary").read_text(encoding="utf-8"), "the run's page says from where"


def test_this_trees_own_version_is_not_taken(tmp_path: Path) -> None:
    """After a release its own tag is the newest: an update from itself would show nothing."""
    from tools.release.last_release import newest

    own = re.search(r'^CIRIS_VERSION = "(.*)"$', (ROOT / "ciris_engine" / "constants.py").read_text(), re.M)
    assert own is not None
    tags = TAGS + f"d\trefs/tags/v{own.group(1)}\n"
    assert newest(tags.splitlines()) == f"v{own.group(1)}", "the tree's own version is a release in this list"
    done = _run_the_step(tmp_path, "", tags)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text(encoding="utf-8") == "from=v3.1.10-stable\n"


def test_a_named_version_is_taken_as_named(tmp_path: Path) -> None:
    done = _run_the_step(tmp_path, "v3.1.5-stable", TAGS)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "output").read_text(encoding="utf-8") == "from=v3.1.5-stable\n"


@pytest.mark.parametrize("named", ["main", "v3.1.5", "v3.1.5-stable; echo more", "$(id)"])
def test_what_is_no_released_version_stops_the_run(tmp_path: Path, named: str) -> None:
    done = _run_the_step(tmp_path, named, TAGS)
    assert done.returncode == 1
    assert (tmp_path / "output").read_text(encoding="utf-8") == ""


def test_no_release_at_all_stops_the_run(tmp_path: Path) -> None:
    """A remote that answers nothing must not start the check from an empty name."""
    done = _run_the_step(tmp_path, "", "")
    assert done.returncode != 0
    assert (tmp_path / "output").read_text(encoding="utf-8") == ""
