"""`ciris-agent` told to stop: the app's window and the agent end with it, and the agent has its own stop.

Up to 3.1.4 SIGTERM ended the launcher where it stood, with the agent and the window left behind, and Ctrl-C sent to the
launcher alone left the window open with nothing behind it (seen on Ubuntu, 2026-12-28).
"""

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

AGENT = """
import signal, sys, time
from pathlib import Path
home = Path({home!r})
def stop(signum, frame):
    (home / "agent.stopped").write_text(signal.Signals(signum).name)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
(home / "agent.pid").write_text(str(__import__("os").getpid()))
time.sleep(60)
"""

LAUNCHER = """
import sys
from pathlib import Path
from ciris_engine import cli, desktop_launcher, upgrade
home = Path({home!r})
cli.__file__ = str(home / "installed" / "ciris_engine" / "cli.py")
cli._wait_for_server_health = lambda *_a, **_k: True
desktop_launcher.find_desktop_jar = lambda: home / "app.jar"
desktop_launcher.find_java = lambda: str(home / "java")
desktop_launcher._check_java_version = lambda _java: (True, "17")
desktop_launcher._run_from_private_copy = lambda jar: jar
upgrade.start_watch = lambda *_a, **_k: None
sys.argv = ["ciris-agent"]
cli._run_desktop_mode()
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _until(what: Callable[[], bool], secs: float = 30.0) -> None:
    end = time.monotonic() + secs
    while not what():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.05)


@pytest.fixture
def started(tmp_path: Path) -> Tuple["subprocess.Popen[bytes]", Dict[str, int], Path]:
    """The real launcher, with a small agent and a small app that say what happens to them."""
    installed = tmp_path / "installed"
    (installed / "ciris_engine").mkdir(parents=True)
    (installed / "main.py").write_text(AGENT.format(home=str(tmp_path)))
    (tmp_path / "app.jar").write_bytes(b"")
    java = tmp_path / "java"
    java.write_text(f"#!/bin/sh\necho $$ > '{tmp_path}/app.pid'\nexec sleep 60\n")
    java.chmod(0o755)
    env = {
        **os.environ,
        "CIRIS_HOME": str(tmp_path / "home"),
        "PYTHONPATH": f"{ROOT}:{os.environ.get('PYTHONPATH', '')}",
    }
    (tmp_path / "home").mkdir()
    log = open(tmp_path / "launcher.log", "wb")
    launcher = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(LAUNCHER.format(home=str(tmp_path)))],
        **{"env": env, "stdout": log, "stderr": subprocess.STDOUT, "start_new_session": True},
    )
    pids: Dict[str, int] = {}
    try:
        for name in ("agent", "app"):
            file = tmp_path / f"{name}.pid"
            _until(lambda: file.is_file() and file.read_text().strip() != "")
            pids[name] = int(file.read_text())
        yield launcher, pids, tmp_path
    finally:
        for pid in (*pids.values(), launcher.pid):
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)
        launcher.wait(10)
        log.close()


@pytest.mark.parametrize("told", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_told_alone_it_takes_the_window_and_the_agent_with_it(started, told: signal.Signals) -> None:
    launcher, pids, home = started
    os.kill(launcher.pid, told)
    assert launcher.wait(20) == 0, (home / "launcher.log").read_text()
    _until(lambda: not _alive(pids["app"]) and not _alive(pids["agent"]), 5)
    assert (home / "agent.stopped").read_text() == "SIGTERM"  # its own stop, not the end where it stood


def test_told_while_the_app_is_being_started_it_does_not_stay_open(monkeypatch, tmp_path: Path) -> None:
    from ciris_engine import desktop_launcher

    told = threading.Event()
    told.set()
    assert desktop_launcher.launch_desktop_app(told_to_stop=told) == 0  # before anything of it was looked for
    java = tmp_path / "java"
    java.write_text("#!/bin/sh\nexec sleep 60\n")
    java.chmod(0o755)
    monkeypatch.setattr(desktop_launcher, "find_desktop_jar", lambda: tmp_path / "app.jar")
    monkeypatch.setattr(desktop_launcher, "find_java", lambda: str(java))
    monkeypatch.setattr(desktop_launcher, "_check_java_version", lambda _java: (True, "17"))
    late = threading.Event()
    monkeypatch.setattr(desktop_launcher, "_run_from_private_copy", lambda jar: late.set() or jar)  # told just now
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    began = time.monotonic()
    assert desktop_launcher.launch_desktop_app(told_to_stop=late) == -signal.SIGTERM
    assert time.monotonic() - began < 20
