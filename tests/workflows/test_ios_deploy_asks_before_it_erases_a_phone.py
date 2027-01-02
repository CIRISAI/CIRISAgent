"""Putting a build on a real phone does not delete the app's home there unless that was asked for (CIRISAgent#1558).

`rebuild_and_deploy.sh --device` uninstalled the app before it installed the new one. With the app goes its home on
that phone: what the assistant remembers and the keys kept there. Nothing asked, and nothing said so.
"""

import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "apps" / "ios" / "scripts" / "rebuild_and_deploy.sh"

# On a Mac with the build tools the script would go on to build; these tests only look at where it stops.
not_on_a_mac = pytest.mark.skipif(sys.platform == "darwin", reason="would start a real build")


def _run(*arguments: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["bash", str(DEPLOY), *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin"},
    )


def _lines() -> List[str]:
    return DEPLOY.read_text(encoding="utf-8").splitlines()


def test_the_script_is_sound() -> None:
    assert subprocess.run(["bash", "-n", str(DEPLOY)], capture_output=True).returncode == 0


@not_on_a_mac
def test_a_phone_without_a_choice_is_refused_before_anything_is_done() -> None:
    done = _run("--device")
    assert done.returncode == 1
    assert "--keep-home" in done.stdout and "--erase-home" in done.stdout
    assert "Nothing was built or installed" in done.stdout
    assert "Checking prerequisites" not in done.stdout, "it stops before the first step"


@not_on_a_mac
def test_both_choices_at_once_are_refused() -> None:
    done = _run("--device", "--keep-home", "--erase-home")
    assert done.returncode == 1 and "both given" in done.stdout


@not_on_a_mac
@pytest.mark.parametrize("choice", ["--keep-home", "--erase-home"])
def test_with_a_choice_the_script_goes_on(choice: str) -> None:
    """Here it then stops at the first tool a Linux machine lacks, which shows that the choice was taken."""
    done = _run("--device", choice)
    assert "Checking prerequisites" in done.stdout
    assert "--device needs" not in done.stdout


@not_on_a_mac
def test_the_simulator_is_asked_nothing() -> None:
    """Only a real phone has a home worth asking about; CI installs to the simulator with no such flag."""
    done = _run("--quick", "--no-launch")
    assert "Checking prerequisites" in done.stdout and "--device needs" not in done.stdout


def test_the_uninstall_stands_only_under_the_choice_to_erase() -> None:
    lines = _lines()
    uninstalls = [number for number, line in enumerate(lines) if "devicectl device uninstall app" in line]
    assert len(uninstalls) == 1
    above = [line.strip() for line in lines[: uninstalls[0]] if line.strip().startswith(("if ", "else", "fi"))]
    assert above[-1] == "if $ERASE_HOME; then", "the nearest condition above the uninstall is the choice to erase"


def test_the_install_itself_is_not_under_that_choice() -> None:
    """Keeping the home must still install: the new build goes over the old one."""
    lines = _lines()
    uninstall = next(number for number, line in enumerate(lines) if "devicectl device uninstall app" in line)
    install = next(number for number, line in enumerate(lines) if "devicectl device install app" in line)
    between = [line.strip() for line in lines[uninstall:install]]
    assert "fi" in between, "the condition is closed before the install"
