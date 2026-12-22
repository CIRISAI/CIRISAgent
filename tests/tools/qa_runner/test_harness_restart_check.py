"""The restart check: what it hides from the new process, what it says when the agent stays down, and the logs."""

import pytest

from tools.qa_runner import harness_restart_check as rc


def test_the_machines_provider_keys_do_not_reach_the_new_agent(tmp_path):
    env = rc.restart_env({"OPENROUTER_API_KEY": "k", "OPENAI_API_KEY": "k", "PATH": "/bin"}, tmp_path)
    assert "PATH" in env and env["CIRIS_HOME"] == str(tmp_path)
    assert not [k for k in env if k.endswith("_API_KEY")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "leg" / "ciris-home"
    (home / "logs").mkdir(parents=True)
    (home / "logs" / "incidents_latest.log").write_text("first start\n")
    (home / ".env").write_text('OPENAI_API_KEY=""\n')
    (home.parent / rc.host.AGENT_PID).write_text("1")
    monkeypatch.setattr(rc.host, "_stop", lambda pidfile, grace_s=20.0: "stopped")
    monkeypatch.setattr(rc.host, "_free_ports", lambda timeout_s, label: (True, ""))
    return home


class _Process:
    def __init__(self, code):
        self.returncode = code

    def poll(self):
        return self.returncode


def test_an_agent_that_does_not_start_again_fails_and_the_first_logs_are_put_back(home, tmp_path, monkeypatch):
    def start(argv, env, log, pidfile, root, cwd):
        (home / "logs" / "incidents_latest.log").write_text("second start\n")
        log.write_text("LLM API KEY REQUIRED\n")
        return _Process(1)

    monkeypatch.setattr(rc.host, "_start", start)
    report = rc.check("python", home, tmp_path / "agent-restart.log", "openrouter", "m")
    last = report.tests[-2]
    assert report.tests[-1].name == "last_stop"
    assert (last.name, last.status) == ("started_again", "failed")
    assert "exited (1)" in last.why and "OPENAI_API_KEY=empty" in last.why and "LLM API KEY REQUIRED" in last.why
    assert (home / "logs" / "incidents_latest.log").read_text() == "first start\n"


def test_an_agent_that_starts_again_is_asked_the_live_questions(home, tmp_path, monkeypatch):
    asked = rc.probe.Report()
    asked.add("answered", True, "Paris")
    monkeypatch.setattr(rc.host, "_start", lambda *a, **k: _Process(None))
    monkeypatch.setattr(rc.host, "_http_ok", lambda url: True)
    monkeypatch.setattr(rc.probe, "probe", lambda *a: asked)
    report = rc.check("python", home, tmp_path / "agent-restart.log", "openrouter", "m")
    assert [(t.name, t.status) for t in report.tests][-3:] == [
        ("started_again", "passed"), ("answered", "passed"), ("last_stop", "passed"),
    ]
