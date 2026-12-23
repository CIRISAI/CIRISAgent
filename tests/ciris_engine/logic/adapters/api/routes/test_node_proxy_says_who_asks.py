"""A caller from elsewhere reaches the node as a stranger, never as the node's own host.

The node gives its own machine what it gives its owner, and sees only this process, on its own machine.
"""

from typing import Any, Dict, List

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.routes import node_proxy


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
            return httpx.Response(200, json={})

    monkeypatch.setattr(node_proxy.httpx, "AsyncClient", Client)
    return got


def _ask(host: str, **headers: str) -> None:
    app = FastAPI()
    app.include_router(node_proxy.router, prefix="/v1")
    TestClient(app, client=(host, 50000)).get("/v1/node/state", headers=headers)


@pytest.mark.parametrize("host", ["203.0.113.7", "192.168.1.20", "172.17.0.1", "2001:db8::7", "::ffff:203.0.113.7", "somewhere"])
def test_a_caller_from_elsewhere_is_named(sent, host):
    _ask(host)
    assert sent[0]["x-forwarded-for"] == host


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.9", "::1", "::ffff:127.0.0.1"])
def test_the_app_on_this_machine_is_passed_on_as_it_is(sent, host):
    _ask(host)
    assert "x-forwarded-for" not in sent[0]


def test_what_a_proxy_before_this_one_said_stays_in_front(sent):
    _ask("172.17.0.1", **{"x-forwarded-for": "203.0.113.7"})
    assert sent[0]["x-forwarded-for"] == "203.0.113.7, 172.17.0.1"


def test_a_proxy_on_this_machine_keeps_its_word(sent):
    """nginx on the same host connects from 127.0.0.1 and names its caller itself."""
    _ask("127.0.0.1", **{"x-forwarded-for": "203.0.113.7"})
    assert sent[0]["x-forwarded-for"] == "203.0.113.7"


def test_a_call_socket_names_its_caller_too():
    assert node_proxy._from_whom({}, None) == {"X-Forwarded-For": "unknown"}
