"""A test that passes on its second try still says why it failed the first time.

The test groups run with --reruns=2, and a first failure left the word RERUN and nothing else. On the 3.2 candidate one
test was run again in both whole runs of the suite (PR #1570) and its cause could not be read from either log.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from tests.fixtures import second_try

ROOT = Path(__file__).resolve().parents[2]

CONFTEST = """
import importlib.util
spec = importlib.util.spec_from_file_location("second_try", {path!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
pytest_runtest_logreport = module.pytest_runtest_logreport
"""

#: One test fails the first time it runs and passes then; one passes at once; one fails every time.
SUITE = """
import logging, pathlib

def test_fails_once():
    seen = pathlib.Path(__file__).with_name("seen")
    if not seen.exists():
        seen.touch()
        logging.getLogger("somebody.else").info("a quiet line")
        logging.getLogger("somebody.else").error("a line nobody expected")
        counted = 4
        assert counted == 3, "Should have 3 ERROR logs"

def test_passes_at_once():
    assert True

def test_fails_every_time():
    assert 1 == 2
"""


def _run(tmp_path: Path, *more: str) -> str:
    (tmp_path / "conftest.py").write_text(CONFTEST.format(path=str(ROOT / "tests" / "fixtures" / "second_try.py")))
    (tmp_path / "test_few.py").write_text(SUITE)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    # A worker of the outer run must not lend its name to the inner one.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "COVERAGE_"))}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", ".", "--reruns=1", "-p", "no:cacheprovider", "-p", "no:randomly", "-q", *more],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    said = run.stdout + run.stderr
    assert run.returncode == 1, said[-3000:]  # test_fails_every_time
    assert "1 failed, 2 passed" in said, said[-3000:]
    return said


def _first_tries(said: str) -> List[str]:
    return [line for line in said.splitlines() if line.startswith("[first try]")]


def _needs(plugin: str) -> None:
    if importlib.util.find_spec(plugin) is None:
        pytest.skip(f"{plugin} is not installed here")


def test_the_first_failure_is_in_the_log(tmp_path: Path) -> None:
    _needs("pytest_rerunfailures")
    lines = _first_tries(_run(tmp_path))
    once = [line for line in lines if "test_fails_once" in line]
    assert once == ["[first try] test_few.py::test_fails_once (call) failed and is run again:"], lines
    assert any("Should have 3 ERROR logs" in line for line in lines), lines
    assert any("assert 4 == 3" in line for line in lines), lines


def test_the_loud_lines_the_test_heard_are_in_the_log_too(tmp_path: Path) -> None:
    """A test that counts log lines fails on one it did not expect: which one is what has to be read."""
    _needs("pytest_rerunfailures")
    lines = _first_tries(_run(tmp_path, "--log-level=INFO"))
    heard = [line for line in lines if line.startswith("[first try]   heard: ")]
    assert len(heard) == 1 and "ERROR" in heard[0] and "a line nobody expected" in heard[0], lines
    assert not [line for line in lines if "a quiet line" in line], lines


def test_it_is_said_once_when_workers_run_the_tests(tmp_path: Path) -> None:
    """Each worker hears of its own test and the run's own process hears of all: one of them speaks."""
    _needs("pytest_rerunfailures")
    _needs("xdist")
    lines = _first_tries(_run(tmp_path, "-n", "2", "--log-level=INFO"))
    assert len([line for line in lines if "test_fails_once" in line]) == 1, lines
    assert any("assert 4 == 3" in line for line in lines), lines
    assert len([line for line in lines if "a line nobody expected" in line]) == 1, lines


def test_a_test_that_passes_at_once_is_not_named(tmp_path: Path) -> None:
    _needs("pytest_rerunfailures")
    lines = _first_tries(_run(tmp_path))
    assert not [line for line in lines if "test_passes_at_once" in line], lines


def test_a_test_that_fails_every_time_names_its_first_try_too(tmp_path: Path) -> None:
    """Its last failure is in pytest's own report; the first may have been another one."""
    _needs("pytest_rerunfailures")
    lines = _first_tries(_run(tmp_path))
    assert any("test_fails_every_time" in line for line in lines), lines
    assert any("assert 1 == 2" in line for line in lines), lines


def test_the_failures_own_lines_are_kept_and_cut() -> None:
    text = "def test():\n>       assert counted == 3\nE       AssertionError: Should have 3\nE       assert 4 == 3\n"
    assert second_try.what_it_said(text) == ["E       AssertionError: Should have 3", "E       assert 4 == 3"]
    long = "E " + "x" * 1000
    assert [len(line) for line in second_try.what_it_said(long)] == [300]
    assert len(second_try.what_it_said("\n".join(f"E line {i}" for i in range(40)))) == 8


def test_a_failure_without_marked_lines_gives_its_last_three() -> None:
    assert second_try.what_it_said("one\ntwo\n\nthree\nfour\n") == ["two", "three", "four"]
    assert second_try.what_it_said("") == []


def test_of_the_log_only_the_last_loud_lines_are_kept() -> None:
    log = "\n".join(
        ["INFO     a:b.py:1 quiet", "WARNING  a:b.py:2 first"]
        + [f"ERROR    a:b.py:{i} number {i}" for i in range(20)]
        + ["DEBUG    a:b.py:3 a quiet line that has the word ERROR in what it says"]
        + ["2027-01-02 06:25:30 - INFO - a - another format, and it says WARNING"]
    )
    heard = second_try.what_it_heard(log)
    assert len(heard) == 12 and heard[0].endswith("number 8") and heard[-1].endswith("number 19")
    assert second_try.what_it_heard("") == []
    assert second_try.what_it_heard("2027-01-02 06:25:30 - ERROR - a - another format") != []


def test_only_a_second_try_is_spoken_of(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    for outcome in ("passed", "failed", "skipped"):
        second_try.pytest_runtest_logreport(SimpleNamespace(outcome=outcome, nodeid="a::b", when="call"))
    assert "[first try]" not in capsys.readouterr().err
    second_try.pytest_runtest_logreport(SimpleNamespace(outcome="rerun", nodeid="a::b", when="call", longreprtext=""))
    assert (
        "[first try] a::b (call) failed and is run again:\n[first try]   (it left no text)" in capsys.readouterr().err
    )


def test_a_worker_leaves_it_to_the_runs_own_process(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    second_try.pytest_runtest_logreport(
        SimpleNamespace(outcome="rerun", nodeid="a::b", when="call", longreprtext="E x")
    )
    assert "[first try]" not in capsys.readouterr().err


def test_the_shared_setup_carries_the_hook() -> None:
    """The check above would be green for nothing if the tests' shared setup did not load it."""
    text = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "from tests.fixtures.second_try import pytest_runtest_logreport" in text
