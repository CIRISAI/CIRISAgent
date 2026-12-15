"""Run without AI registers the node's sign-in providers, as the brain's node fold does.

iPhone 14, 3.0.10, 2026-12-15: the phone ran without AI, so node_fold never ran and the
node had no Apple provider. POST /v1/auth/native/apple answered 401 "Apple native auth is
not configured for this application", and the owner (the only credential) could not sign
back in after the session lapsed.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, Iterator, List, Tuple
from unittest.mock import patch

import pytest

from ciris_engine import node_only


class _Node:
    def __init__(self) -> None:
        self.posts: List[Tuple[str, Dict[str, object]]] = []
        self.healthy = threading.Event()


@pytest.fixture
def fake_node() -> Iterator[Tuple[str, _Node]]:
    node = _Node()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: object) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(200 if node.healthy.is_set() else 503)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            node.posts.append((self.path, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", node
    finally:
        srv.shutdown()


def test_apple_provider_is_registered_once_the_node_serves(fake_node: Tuple[str, _Node]) -> None:
    url, node = fake_node
    with patch("ciris_engine.logic.runtime.oauth_provider_sync._read_provider_config", return_value={}):
        thread = node_only._register_when_serving(url, timeout_s=10.0, poll_s=0.05)
        threading.Timer(0.2, node.healthy.set).start()  # the node comes up after a moment
        thread.join(timeout=10.0)
    apple = [b for p, b in node.posts if p == "/v1/auth/oauth/providers" and b.get("provider") == "apple"]
    assert apple and apple[0]["client_id"] == "ai.ciris.mobile"


def test_run_headless_starts_the_registration(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    import sys
    import types

    cfg = node_only.NodeOnlyConfig(home=str(tmp_path), key_id="k")
    started: List[str] = []
    monkeypatch.setattr(node_only, "_wheel_or_die", lambda: None)
    monkeypatch.setattr(node_only, "_register_when_serving", lambda u: started.append(u))
    fake_cli = types.ModuleType("ciris_server.cli")
    fake_cli.main = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server.cli", fake_cli)
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    with pytest.raises(SystemExit):
        node_only.run_headless(cfg)
    assert started == [cfg.server_url]


def test_registration_failure_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch(
        "ciris_engine.logic.runtime.oauth_provider_sync.sync_oauth_providers_to_node", side_effect=RuntimeError("x")
    ):
        node_only.register_oauth_providers("http://127.0.0.1:1")
