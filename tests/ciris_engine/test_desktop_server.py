"""After a reset the desktop launcher starts the agent again; after any other stop it does not."""

import threading
import time

import pytest

from ciris_engine import desktop_server


class Process:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


@pytest.fixture
def server(tmp_path, monkeypatch):
    started = []

    def start():
        started.append(Process())
        return started[-1]

    s = desktop_server.DesktopServer(start, tmp_path)
    s.started = started
    thread = threading.Thread(target=s._watch, args=(0.01,), daemon=True)
    thread.start()
    yield s
    s.close()
    thread.join(5)


def _until(condition, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not condition():
        time.sleep(0.01)
    return condition()


def _set_up(home):
    (home / ".env").write_text("x=1\n")
    time.sleep(0.1)


def test_a_reset_starts_the_agent_again_every_time(server, tmp_path):
    for n in (2, 3):
        _set_up(tmp_path)
        (tmp_path / ".env").unlink()
        server.process.code = 0
        assert _until(lambda: len(server.started) == n)
        assert server.process is server.started[-1]


def test_a_stop_that_keeps_the_settings_stays_stopped(server, tmp_path):
    _set_up(tmp_path)
    server.process.code = 0
    time.sleep(0.3)
    assert len(server.started) == 1


def test_an_agent_that_was_never_set_up_is_not_started_again(server):
    server.process.code = 1
    time.sleep(0.3)
    assert len(server.started) == 1


def test_a_running_agent_is_never_doubled(server, tmp_path):
    _set_up(tmp_path)
    (tmp_path / ".env").unlink()
    time.sleep(0.3)
    assert len(server.started) == 1


def test_it_waits_while_the_window_is_still_deleting_files(server, tmp_path):
    _set_up(tmp_path)
    (tmp_path / ".env").unlink()
    server.process.code = 0
    for n in range(30):
        (tmp_path / f"f{n}").write_text("")
        time.sleep(0.01)
        assert len(server.started) == 1
    assert _until(lambda: len(server.started) == 2)


def test_closing_stops_new_starts(server, tmp_path):
    _set_up(tmp_path)
    server.close()
    (tmp_path / ".env").unlink()
    server.process.code = 0
    time.sleep(0.3)
    assert len(server.started) == 1
