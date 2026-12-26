import pytest


@pytest.fixture(autouse=True)
def _no_settings_file_in_the_checkout(monkeypatch):
    """`APIServerManager.start()` writes a `.env` with the mock LLM into the project folder. In a checkout that is the
    agent's own settings file, so every later test of the agent would read it: about thirty of them then failed, or not,
    depending on the order."""
    monkeypatch.setattr("tools.qa_runner.server._ensure_env_file", lambda *_args, **_kwargs: True)
