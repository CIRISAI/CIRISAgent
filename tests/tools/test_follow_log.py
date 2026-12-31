"""The lines a benchmark keeps of the agent's log are followed through rotations and through a new start."""

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from tools.dev.follow_log import Follower

ROUND = re.compile(r"Work round [0-9]+: completed")


def test_what_was_there_before_is_not_copied_and_what_comes_is(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("Work round 1: completed\n")
    follower = Follower(str(log), ROUND)

    assert follower.look() == []
    with log.open("a") as f:
        f.write("something else\nWork round 2: completed\nWork round 3: comp")
    assert follower.look() == ["Work round 2: completed"]
    with log.open("a") as f:
        f.write("leted (27 thoughts)\n")
    assert follower.look() == ["Work round 3: completed (27 thoughts)"], "a line is taken when it is whole"


def test_a_rotation_loses_nothing(tmp_path):
    """As logging's RotatingFileHandler does it: the file is renamed and a new one takes the name."""
    log = tmp_path / "agent.log"
    log.write_text("")
    follower = Follower(str(log), ROUND)
    assert follower.look() == []

    with log.open("a") as f:
        f.write("Work round 1: completed\n")
    log.rename(tmp_path / "agent.log.1")
    log.write_text("Work round 2: completed\n")

    assert follower.look() == ["Work round 1: completed", "Work round 2: completed"]


def test_a_new_start_behind_the_latest_link_is_read_from_its_beginning(tmp_path):
    first, second, latest = tmp_path / "agent_1.log", tmp_path / "agent_2.log", tmp_path / "latest.log"
    first.write_text("Work round 9: completed\n")
    latest.symlink_to(first)
    follower = Follower(str(latest), ROUND)
    assert follower.look() == []

    second.write_text("Work round 1: completed\n")
    latest.unlink()
    latest.symlink_to(second)

    assert follower.look() == ["Work round 1: completed"]


def test_a_log_that_is_not_there_yet_is_waited_for(tmp_path):
    log = tmp_path / "agent.log"
    follower = Follower(str(log), ROUND)
    assert follower.look() == []

    log.write_text("Work round 1: completed\n")

    assert follower.look() == ["Work round 1: completed"], "it was not there at the first look, so nothing of it is old"


def test_a_file_cut_short_under_the_same_name_is_read_anew(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("a long line that was there before\n")
    follower = Follower(str(log), ROUND)
    assert follower.look() == []

    with log.open("r+") as f:
        f.truncate(0)
        f.write("Work round 1: completed\n")

    assert follower.look() == ["Work round 1: completed"]


def test_as_the_workflow_runs_it_the_file_is_not_empty(tmp_path):
    """The whole command, ended as the workflow ends it. The file it replaced was empty in every run."""
    log, kept = tmp_path / "latest.log", tmp_path / "rounds.log"
    log.write_text("")
    tool = Path(__file__).resolve().parents[2] / "tools" / "dev" / "follow_log.py"
    with kept.open("w") as out:
        running = subprocess.Popen(
            [sys.executable, "-u", str(tool), str(log), "--match", ROUND.pattern, "--every", "0.05"], stdout=out
        )
        try:
            time.sleep(0.5)  # its first look, after which lines count as new
            with log.open("a") as f:
                f.write("Work round 1: completed\nnot this\nWork round 2: completed\n")
            deadline = time.time() + 10
            while time.time() < deadline and kept.read_text().count("\n") < 2:
                time.sleep(0.05)
        finally:
            running.send_signal(signal.SIGTERM)
            assert running.wait(timeout=10) == 0

    assert kept.read_text() == "Work round 1: completed\nWork round 2: completed\n"
    assert os.path.getsize(kept) > 0
