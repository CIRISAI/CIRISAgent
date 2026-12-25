"""After a reset the desktop launcher starts the agent again; after any other stop it does not."""

import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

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


class Agent:
    """A process that ends when it is asked to, or doesn't."""

    def __init__(self, status, stops_when_asked=True, stops_at_a_signal=True):
        self.events, self.code = [], None
        agent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                agent.events.append(self.path)
                if status == 200 and stops_when_asked:
                    agent.code = 0
                self.send_response(status)
                self.end_headers()

            def log_message(self, *_):
                pass

        self.listener = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.listener.server_address[1]
        self.stops_at_a_signal = stops_at_a_signal
        threading.Thread(target=self.listener.serve_forever, args=(0.01,), daemon=True).start()

    def poll(self):
        return self.code

    def terminate(self):
        self.events.append("terminate")
        if self.stops_at_a_signal:
            self.code = 1

    def kill(self):
        self.events.append("kill")

    def wait(self, timeout):
        if self.code is None:
            raise subprocess.TimeoutExpired("agent", timeout)
        return self.code


@pytest.mark.parametrize(
    "windows, agent, events",
    [
        (True, dict(status=200), ["ask"]),
        (True, dict(status=202, stops_when_asked=False), ["ask", "terminate"]),  # stops already, but not in time
        (True, dict(status=503), ["ask", "terminate"]),  # still starting: nothing to stop cleanly yet
        (True, dict(status=200, stops_when_asked=False, stops_at_a_signal=False), ["ask", "terminate", "kill"]),
        (False, dict(status=200), ["terminate"]),  # elsewhere the signal is the request
    ],
)
def test_closing_the_window_asks_the_agent_on_windows_and_signals_it_elsewhere(monkeypatch, windows, agent, events):
    monkeypatch.setattr(desktop_server, "WINDOWS", windows)
    process = Agent(**agent)
    try:
        desktop_server.end(process, process.port, 0.01)
    finally:
        process.listener.shutdown()
        process.listener.server_close()
    assert [{"/v1/system/local-shutdown": "ask"}.get(e, e) for e in process.events] == events


def test_an_agent_that_is_gone_is_left_alone(monkeypatch):
    monkeypatch.setattr(desktop_server, "WINDOWS", True)
    gone = Process()
    gone.code = 0
    desktop_server.end(gone, 1, 0.01)
    assert desktop_server.ask_to_stop(1) is False, "nobody there is an answer, not an error"
