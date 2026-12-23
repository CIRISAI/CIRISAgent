"""With --by-wizard the live suite judges what the wizard saved; it never writes it."""

import pytest

from tools.qa_runner import harness_live_probe as probe

MODEL = "qwen/qwen3.6-35b-a3b"
RIGHT = {"llm_base_url": "https://openrouter.ai/api/v1", "llm_model": MODEL, "llm_api_key_set": True}


@pytest.fixture
def agent(monkeypatch):
    calls = []

    def answers(config, status=200):
        import json

        def call(method, url, body=None, token="", timeout=0):
            calls.append((method, url))
            return status, json.dumps({"data": config})

        monkeypatch.setattr(probe, "_call", call)
        return calls

    return answers


def test_the_right_setup_passes_and_nothing_is_written(agent):
    calls = agent(RIGHT)
    ok, _ = probe._wizard_saved("http://a", "t", "openrouter", MODEL)
    assert ok and {method for method, _ in calls} == {"GET"}


@pytest.mark.parametrize(
    "wrong",
    [
        {"llm_base_url": None},
        {"llm_base_url": "https://api.openai.com/v1"},
        {"llm_base_url": "http://localhost:11434/v1"},
        {"llm_model": "gpt-4o-mini"},
        {"llm_model": None},
        {"llm_api_key_set": False},
    ],
)
def test_a_wizard_that_saved_something_else_fails(agent, wrong):
    agent({**RIGHT, **wrong})
    ok, said = probe._wizard_saved("http://a", "t", "openrouter", MODEL)
    assert not ok and f"asked openrouter:{MODEL}" in said


def test_a_refused_read_fails(agent):
    agent(RIGHT, status=401)
    assert not probe._wizard_saved("http://a", "t", "openrouter", MODEL)[0]


def test_the_saved_names_say_set_or_empty_and_never_a_value(tmp_path):
    (tmp_path / ".env").write_text('OPENAI_API_KEY="sk-secret"\n# OPENAI_MODEL="x"\nLLM_PROVIDER="other"\nOPENAI_API_KEY=""\n')
    said = probe._saved_names(str(tmp_path))
    assert said == "; .env has ['OPENAI_API_KEY=set', 'LLM_PROVIDER=set', 'OPENAI_API_KEY=empty']"
    assert "secret" not in said
    assert probe._saved_names("") == "" and "not read" in probe._saved_names(str(tmp_path / "none"))


def test_a_failed_save_check_still_asks_the_question(monkeypatch):
    import json

    answers = {
        "/v1/system/health": {},
        "/v1/auth/login": {"access_token": "t"},
        "/v1/telemetry/unified": {},
        "/v1/setup/config": {**RIGHT, "llm_api_key_set": False},
        "/v1/agent/status": {"cognitive_state": "WORK"},
        "/v1/agent/interact": {"response": "Paris."},
    }
    monkeypatch.setattr(
        probe, "_call", lambda method, url, *a: (200, json.dumps({"data": answers[url.removeprefix("http://a")]}))
    )
    got = {t.name: t.status for t in probe.probe("http://a", 5, 5, "openrouter", MODEL, "", True).tests}
    assert got["wizard_saved"] == "failed" and got["answered"] == "passed"
