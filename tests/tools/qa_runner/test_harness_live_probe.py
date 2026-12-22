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
