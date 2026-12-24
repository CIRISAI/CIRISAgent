"""A caller from elsewhere reaches the node as a stranger, never as the node's own machine, whichever way it is passed on.

The node gives its own machine what it gives its owner, and sees only this process, on its own machine.
"""

import ast
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.forwarded import from_whom
from ciris_engine.logic.adapters.api.routes import auth_proxy, node_proxy, verify_status

API = Path(__file__).resolve().parents[5] / "ciris_engine" / "logic" / "adapters" / "api"
#: One route of each passage to the node.
PASSAGES = {
    "/v1/node/state": (node_proxy, node_proxy.router),
    "/v1/auth/signin-state": (auth_proxy, auth_proxy.router),
    "/v1/system/verify-status": (verify_status, verify_status.router),
}


@pytest.fixture
def sent(monkeypatch) -> List[Dict[str, str]]:
    got: List[Dict[str, str]] = []

    class Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None: ...

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *exc: Any) -> None: ...

        async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
            got.append({k.lower(): v for k, v in kwargs["headers"].items()})
            return httpx.Response(200, json={"data": {}})

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return await self.request("GET", url, **kwargs)

    for module, _ in PASSAGES.values():
        monkeypatch.setattr(module.httpx, "AsyncClient", Client)
    return got


def _ask(path: str, host: str, **headers: str) -> None:
    app = FastAPI()
    app.include_router(PASSAGES[path][1], prefix="/v1")
    TestClient(app, client=(host, 50000), raise_server_exceptions=False).get(path, headers=headers)


@pytest.mark.parametrize("path", PASSAGES)
def test_every_passage_names_a_caller_from_elsewhere(sent, path):
    _ask(path, "203.0.113.7")
    assert sent and sent[0].get("x-forwarded-for") == "203.0.113.7"


@pytest.mark.parametrize("path", PASSAGES)
def test_every_passage_leaves_the_app_on_this_machine_as_it_is(sent, path):
    _ask(path, "127.0.0.1")
    assert sent and "x-forwarded-for" not in sent[0]


def _unnamed(source: str) -> List[int]:
    """The lines where a caller's headers are taken for the node and `from_whom` is not around them."""
    tree = ast.parse(source)
    named = {
        id(inner)
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "from_whom"
        for inner in ast.walk(call)
    }
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "items"
        and ast.unparse(node.value) in ("request.headers", "websocket.headers")
        and id(node) not in named
    ]


def test_nothing_else_passes_a_callers_headers_on():
    """A new passage that forgets it is found here."""
    looked_at = 0
    for source in API.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        if "NODE_UPSTREAM" in text or "NODE_FOLD_PORT" in text:
            looked_at += text.count("request.headers.items()")
            assert not _unnamed(text), source.name
    assert looked_at >= len(PASSAGES)


def test_the_look_finds_a_passage_that_forgets():
    """However the line is broken."""
    taken = "{k: v for k, v in request.headers.items() if k not in HOP}"
    assert _unnamed(f"headers = {taken}") == [1]
    assert _unnamed(f"headers = other(\n    {taken}, request.client\n)") == [2]
    assert _unnamed("headers = dict(websocket.headers.items())") == [1]
    assert _unnamed(f"headers = from_whom({taken}, request.client)") == []
    assert _unnamed(f"headers = from_whom(\n    {taken}, request.client\n)") == []


@pytest.mark.parametrize("host", ["192.168.1.20", "172.17.0.1", "2001:db8::7", "::ffff:203.0.113.7", "somewhere"])
def test_any_other_machine_is_elsewhere(host):
    assert from_whom({}, _address(host)) == {"X-Forwarded-For": host}


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.9", "::1", "::ffff:127.0.0.1"])
def test_this_machine_by_any_of_its_names(host):
    assert from_whom({"Accept": "*/*"}, _address(host)) == {"Accept": "*/*"}


def test_what_a_proxy_before_this_one_said_stays_in_front():
    assert from_whom({"x-forwarded-for": "203.0.113.7"}, _address("172.17.0.1")) == {
        "x-forwarded-for": "203.0.113.7, 172.17.0.1"
    }


def test_a_proxy_on_this_machine_keeps_its_word():
    """nginx on the same host connects from 127.0.0.1 and names its caller itself."""
    assert from_whom({"x-forwarded-for": "203.0.113.7"}, _address("127.0.0.1")) == {"x-forwarded-for": "203.0.113.7"}


def test_a_caller_without_an_address_is_elsewhere():
    assert from_whom({}, None) == {"X-Forwarded-For": "unknown"}


def _address(host: str) -> Any:
    from starlette.datastructures import Address

    return Address(host, 50000)
