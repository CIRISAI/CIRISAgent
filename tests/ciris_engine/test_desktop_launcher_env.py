"""The desktop JAR is launched with the local node as its one backend, and the agent named beside it.

Since ciris-server 0.7.4 the node passes every request it does not serve to the
agent, streams and WebSockets included (CIRISServer#1041), so the app talks to
the node directly (Eric 2026-12-19, node-direct only). The agent's buffering
node_proxy kept the call-ring event stream from ever reaching the app.
"""

import importlib

from ciris_engine import desktop_launcher


NODE = "http://127.0.0.1:4243"


def test_requests_go_to_the_local_node_and_the_agent_is_named():
    """The app reads CIRIS_API_URL only to know that an AI assistant is installed (client 0.6.19): without it, a
    reset made the app start a bare node in the agent's place."""
    for agent in ("http://localhost:8080", "http://127.0.0.1:18080", "http://[::1]:8080"):
        env = desktop_launcher.desktop_app_env(agent, base={})
        assert env["CIRIS_API_URL"] == agent
        assert env["CIRIS_NODE_URL"] == NODE, agent


def test_a_remote_agent_keeps_both_names_on_the_agent():
    env = desktop_launcher.desktop_app_env("https://agents.example.org/api/x", base={})
    assert env["CIRIS_API_URL"] == env["CIRIS_NODE_URL"] == "https://agents.example.org/api/x"


def test_no_node_fold_keeps_both_names_on_the_agent():
    for off in ("false", "0", "no", "OFF"):
        env = desktop_launcher.desktop_app_env("http://localhost:8080", base={"CIRIS_NODE_FOLD": off})
        assert env["CIRIS_API_URL"] == env["CIRIS_NODE_URL"] == "http://localhost:8080", off


def test_an_explicit_node_url_is_honoured_verbatim():
    """An operator attached to someone else's node (CIRISClient#26) keeps it."""
    env = desktop_launcher.desktop_app_env("http://localhost:8080", base={"CIRIS_NODE_URL": "http://10.0.0.7:4243"})
    assert env["CIRIS_API_URL"] == "http://localhost:8080"
    assert env["CIRIS_NODE_URL"] == "http://10.0.0.7:4243"


def test_blank_node_url_does_not_count_as_explicit():
    env = desktop_launcher.desktop_app_env("http://localhost:8080", base={"CIRIS_NODE_URL": "  "})
    assert (env["CIRIS_API_URL"], env["CIRIS_NODE_URL"]) == ("http://localhost:8080", NODE)


def test_process_environment_is_inherited_not_replaced():
    env = desktop_launcher.desktop_app_env("http://localhost:8080", base={"PATH": "/x", "JAVA_HOME": "/j"})
    assert env["PATH"] == "/x" and env["JAVA_HOME"] == "/j"


def test_qa_harness_launches_with_the_same_urls_as_the_product(monkeypatch):
    """The gate must exercise the environment users get. This is the parity the
    first real desktop user found missing."""
    monkeypatch.delenv("CIRIS_DESKTOP_API_URL", raising=False)
    monkeypatch.delenv("CIRIS_DESKTOP_NODE_URL", raising=False)
    monkeypatch.delenv("CIRIS_NODE_URL", raising=False)
    monkeypatch.delenv("CIRIS_NODE_FOLD", raising=False)
    web_ui = importlib.import_module("tools.qa_runner.modules.web_ui.__main__")
    api, node = web_ui._desktop_urls("http://localhost:8080")
    env = desktop_launcher.desktop_app_env("http://localhost:8080", base={})
    assert (api, node) == (env["CIRIS_API_URL"], env["CIRIS_NODE_URL"])
