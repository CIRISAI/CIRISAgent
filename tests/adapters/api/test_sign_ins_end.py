"""A new password, another role, a switched-off account: what was signed in before ends (ciris-server 0.7.10)."""

import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api import sign_ins
from ciris_engine.logic.adapters.api.dependencies import auth as auth_dependency
from ciris_engine.logic.adapters.api.routes import users
from ciris_engine.schemas.api.auth import ROLE_PERMISSIONS, AuthContext, UserRole

BEN = "wa-2026-12-26-BEN001"
OWNER = "wa-root-owner"


class Node:
    """What both ways to the node were asked."""

    def __init__(self) -> None:
        self.accounts: List[str] = []
        self.asked: List[Dict[str, Any]] = []
        self.status = 200


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    n = Node()
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(end_sessions=n.accounts.append))

    class Client:
        def __init__(self, **_: Any) -> None: ...

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_: Any) -> None: ...

        async def post(self, url: str, **sent: Any) -> httpx.Response:
            n.asked.append({"url": url, **sent})
            return httpx.Response(n.status, json={})

    monkeypatch.setattr(sign_ins.httpx, "AsyncClient", Client)
    return n


def _app(who: str, role: UserRole, service: Any) -> TestClient:
    app = FastAPI()
    app.include_router(users.router, prefix="/v1")
    context = AuthContext(
        user_id=who, role=role, permissions=ROLE_PERMISSIONS.get(role, set()), authenticated_at="2026-12-26T00:00:00Z"
    )
    app.dependency_overrides[auth_dependency.get_auth_context] = lambda: context
    app.dependency_overrides[auth_dependency.get_auth_service] = lambda: service
    for allowed in (users.CheckUsersWriteDep, users.CheckUsersDeleteDep, users.CheckManagePermsDep):
        app.dependency_overrides[allowed.__metadata__[0].dependency] = lambda: None
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(users, "check_permissions", lambda _: AsyncMock())
    monkeypatch.setattr(users, "get_user", AsyncMock(return_value=None))
    monkeypatch.setattr(users, "_build_user_detail", lambda *_: None)
    return SimpleNamespace(
        **{
            name: AsyncMock(return_value=True)
            for name in (
                "change_password",
                "update_user",
                "deactivate_user",
                "update_user_permissions",
                "unlink_user_oauth",
            )
        }
    )


PASSWORD = {"current_password": "old", "new_password": "new-one"}


def test_my_own_new_password_ends_my_others_and_keeps_this_one(node: Node, service: Any) -> None:
    r = _app(BEN, UserRole.OBSERVER, service).put(
        f"/v1/users/{BEN}/password", json=PASSWORD, headers={"Authorization": "Bearer sess:mine"}
    )
    assert r.json() == {"message": "Password changed successfully", "others_ended": True}
    assert node.accounts == []  # that way this session would have ended, too
    assert [(a["json"], a["headers"]["authorization"]) for a in node.asked] == [
        ({"keep_this": True}, "Bearer sess:mine")
    ]


def test_the_node_hears_who_asks(node: Node, service: Any) -> None:
    """Somebody from elsewhere who came by the node stays somebody from elsewhere, and only what it needs goes along."""
    asked_with = {
        "Authorization": "Bearer sess:mine",
        "x-ciris-forwarded-by": "ciris-server",
        "X-Forwarded-For": "198.51.100.7",
        "Cookie": "a=b",
    }
    _app(BEN, UserRole.OBSERVER, service).put(f"/v1/users/{BEN}/password", json=PASSWORD, headers=asked_with)
    assert node.asked[0]["headers"] == {
        "authorization": "Bearer sess:mine",
        "x-ciris-forwarded-by": "agent",
        "x-forwarded-for": "198.51.100.7, unknown",
    }


def test_a_password_the_owner_gives_ends_all_of_theirs(node: Node, service: Any) -> None:
    r = _app(OWNER, UserRole.SYSTEM_ADMIN, service).put(
        f"/v1/users/{BEN}/password", json=PASSWORD, headers={"Authorization": "Bearer sess:owner"}
    )
    assert r.json()["others_ended"] is True
    assert (node.accounts, node.asked) == ([BEN], [])


def test_a_wrong_password_ends_nothing(node: Node, service: Any) -> None:
    service.change_password.return_value = False
    r = _app(BEN, UserRole.OBSERVER, service).put(
        f"/v1/users/{BEN}/password", json=PASSWORD, headers={"Authorization": "Bearer sess:mine"}
    )
    assert r.status_code == 400
    assert (node.accounts, node.asked) == ([], [])


@pytest.mark.parametrize("status", [404, 503])
def test_when_they_stay_open_the_answer_says_so(node: Node, service: Any, status: int) -> None:
    """A node that doesn't know the call. The new password holds all the same."""
    node.status = status
    r = _app(BEN, UserRole.OBSERVER, service).put(
        f"/v1/users/{BEN}/password", json=PASSWORD, headers={"Authorization": "Bearer sess:mine"}
    )
    assert (r.status_code, r.json()["others_ended"]) == (200, False)


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("PUT", f"/v1/users/{BEN}", {"api_role": "OBSERVER"}),
        ("PUT", f"/v1/users/{BEN}", {"is_active": False}),
        ("DELETE", f"/v1/users/{BEN}", None),
        ("PUT", f"/v1/users/{BEN}/permissions", {"permissions": []}),
        ("DELETE", f"/v1/users/{BEN}/oauth-links/google/123", None),
    ],
)
def test_what_else_ends_them(node: Node, service: Any, method: str, path: str, body: Optional[Dict[str, Any]]) -> None:
    _app(OWNER, UserRole.SYSTEM_ADMIN, service).request(method, path, json=body)
    assert node.accounts == [BEN]


def test_switching_an_account_on_ends_nothing(node: Node, service: Any) -> None:
    _app(OWNER, UserRole.SYSTEM_ADMIN, service).put(f"/v1/users/{BEN}", json={"is_active": True})
    assert node.accounts == []


@pytest.mark.asyncio
async def test_an_older_server_or_a_full_disk_is_no_error_for_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace())
    assert await sign_ins.end_sign_ins(BEN) is False

    def full(_: str) -> None:
        raise RuntimeError("the new seal could not be kept")

    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(end_sessions=full))
    assert await sign_ins.end_sign_ins(BEN) is False


def test_the_pinned_server_has_the_call() -> None:
    server = pytest.importorskip("ciris_server")
    version = tuple(int(n) for n in str(getattr(server, "__version__", "0")).split("+")[0].split(".")[:3])
    if version < (0, 7, 10):
        pytest.skip(f"ciris-server {version}: the call came with 0.7.10")
    assert callable(server.end_sessions)
