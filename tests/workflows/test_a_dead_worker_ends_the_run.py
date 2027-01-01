"""One dead test worker costs one test, not the run.

xdist 3.8.0 handed a dead worker's finished tests out again under --dist=loadgroup. Whoever got them had nothing to run,
reported nothing and was never given more, so the run stood still until its time was up (pytest-xdist#1323, #1327;
3.9.0). It cost a shard for months, and 3.1.3's release run 40 minutes.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

CONFTEST = """
import importlib.util
spec = importlib.util.spec_from_file_location("dead_worker", {path!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
pytest_testnodedown = module.pytest_testnodedown
"""

#: A worker is killed once, as the system does when memory runs out. xdist gives the test that was running to another
#: worker, where it passes. (One that kills every worker ends the run at the third, whatever is left then.)
SUITE = """
import os, signal, pathlib, pytest

@pytest.mark.parametrize("i", range(120))
def test_a(i):
    killed = pathlib.Path(__file__).with_name("killed")
    if i == 60 and not killed.exists():
        killed.touch()
        os.kill(os.getpid(), signal.SIGKILL)
"""


def _pinned(package: str) -> str:
    pin = re.search(rf"^{package}==(\S+)", (ROOT / "requirements-dev.txt").read_text(encoding="utf-8"), re.M)
    assert pin, f"requirements-dev.txt does not pin {package}"
    return pin[1]


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
def test_the_run_goes_on_and_says_who_died_and_how(tmp_path: Path) -> None:
    installed = importlib.metadata.version("pytest-xdist")
    if installed != _pinned("pytest-xdist"):
        pytest.skip(f"this machine has xdist {installed}, not the pinned one")
    (tmp_path / "conftest.py").write_text(CONFTEST.format(path=str(ROOT / "tests" / "fixtures" / "dead_worker.py")))
    (tmp_path / "test_many.py").write_text(SUITE)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    # A worker of the outer run must not lend its name to the inner one.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "COVERAGE_"))}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", ".", "-n", "3", "--dist=loadgroup", "--max-worker-restart=2"]
        + ["-p", "no:cacheprovider", "-p", "no:randomly", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    said = run.stdout + run.stderr
    assert run.returncode == 1, said[-3000:]
    assert re.search(r"1 failed, 120 passed", said), said[-3000:]
    assert "crashed while running" in said, said[-3000:]
    assert re.search(r"\[dead worker\] gw\d+: ended by SIGKILL; .*GB", said), said[-3000:]
