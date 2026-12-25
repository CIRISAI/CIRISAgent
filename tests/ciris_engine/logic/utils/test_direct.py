"""A proxy the machine is set up with is not asked for the agent's own node.

httpx, urllib and websockets all take HTTP_PROXY for 127.0.0.1 as well. Here it leads nowhere, and each of our ways to
the node still arrives. The last test shows that the proxy would have been taken.
"""

import http.server
import json
import socket
import threading
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine import cli, node_only
from ciris_engine.logic.accord import ingress
from ciris_engine.logic.adapters.api.routes import auth_proxy, node_identity, node_proxy, verify_status
from ciris_engine.logic.runtime import node_fold, oauth_provider_sync
from ciris_engine.logic.utils import halt_latch
from ciris_engine.logic.utils.direct import open_direct


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A stand-in for the node that writes down what it was asked, and a proxy that isn't there."""
    asked: List[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            asked.append(self.path)
            self.rfile.read(int(self.headers.get("content-length") or 0))
            body = json.dumps({"data": {"api_status": "server_ready", "halted": False}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = _answer

        def log_message(self, *_: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    port = server.server_address[1]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        nowhere = f"http://127.0.0.1:{probe.getsockname()[1]}"
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, nowhere)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(auth_proxy, "NODE_UPSTREAM", url)
    monkeypatch.setattr(node_proxy, "NODE_FOLD_PORT", port)
    monkeypatch.setattr(node_identity, "NODE_FOLD_PORT", port)
    monkeypatch.setattr(halt_latch, "HALT_STATUS_URL", f"{url}/v1/accord/halt-status")
    monkeypatch.setattr(ingress, "ACCORD_MESSAGE_URL", f"{url}/v1/accord/message")
    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True})
    try:
        yield SimpleNamespace(url=url, asked=asked)
    finally:
        server.shutdown()
        server.server_close()


def _through(router: Any, path: str) -> Callable[[SimpleNamespace], Any]:
    def ask(_node: SimpleNamespace) -> Any:
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        return TestClient(app, client=("127.0.0.1", 50000), raise_server_exceptions=False).get(path)

    return ask


@pytest.mark.parametrize(
    "ask, arrives_at",
    [
        (_through(auth_proxy.router, "/v1/auth/signin-state"), "/v1/auth/signin-state"),
        (_through(node_proxy.router, "/v1/node/state"), "/v1/node/state"),
        (_through(node_identity.router, "/v1/identity"), "/v1/identity"),
        (_through(verify_status.router, "/v1/system/verify-status"), "/v1/system/verify-status"),
        (lambda n: halt_latch._read_from_node_sync(), "/v1/accord/halt-status"),
        (lambda n: oauth_provider_sync.ensure_native_apple_provider(n.url), "/v1/auth/oauth/providers"),
        (lambda n: node_only._register_when_serving(n.url, poll_s=0.01).join(10), "/health"),
        (
            lambda n: cli._wait_for_server_health(n.url, SimpleNamespace(poll=lambda: None), timeout=5),
            "/v1/system/startup-status",
        ),
    ],
)
def test_each_way_to_the_node_is_direct(node: SimpleNamespace, ask: Callable[[Any], Any], arrives_at: str) -> None:
    ask(node)
    assert arrives_at in node.asked


@pytest.mark.asyncio
async def test_an_accord_row_reaches_the_node(node: SimpleNamespace) -> None:
    await ingress.forward_accord_row("{}")
    assert node.asked == ["/v1/accord/message"]


def test_the_proxy_would_have_been_taken(node: SimpleNamespace) -> None:
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"{node.url}/x")
    assert node.asked == []
    with open_direct(f"{node.url}/x", timeout=5) as answer:
        assert answer.status == 200
    assert node.asked == ["/x"]
