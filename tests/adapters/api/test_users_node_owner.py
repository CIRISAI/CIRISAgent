"""GET /v1/users/{user_id} and GET /v1/users answer for the node-claimed owner.

The node owns identity: the brain's user table holds no row for the node-claimed
owner, so `get_user` answered 404 for the one user (#1287). What the agent knows of
them is their own row in the store (`wa-root-` and their key reference). These tests
stand in the node's answer who owns it, and that row, with the fields and the types
a real 0.7.9 node writes.
"""

import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, Optional, Union
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes.users import ERROR_OWNER_RECORD_UNREADABLE, get_user, list_users
from ciris_engine.logic.adapters.api.services.auth_service import (
    PERMISSION_USERS_DELETE,
    PERMISSION_WA_MINT,
    APIAuthService,
    User,
)
from ciris_engine.schemas.runtime.api import APIRole
from ciris_engine.schemas.services.authority_core import WARole

OWNER_FED_ID = "urn:ietf:params:oauth:ckt:sha-256:owner-key-1"
OWNER_WA_ID = "wa-root-" + OWNER_FED_ID


def _row(**overrides: object) -> Dict[str, object]:
    row: Dict[str, object] = {
        "wa_id": OWNER_WA_ID,
        "name": "Node Owner",
        "role": "root",
        "password_hash": None,
        "oauth_provider": "google",
        "token_type": "oauth",
        "created": "2026-10-01T12:00:00.518921Z",
        "last_login": None,
        "active": True,
    }
    row.update(overrides)
    return row


def _install_node(
    monkeypatch: pytest.MonkeyPatch,
    row: Optional[Dict[str, object]],
    owner: Union[str, None, Exception] = OWNER_FED_ID,
) -> MagicMock:
    """A node in this process that names `owner` (or raises), and a store that holds `row` for them, if any."""
    from ciris_engine.logic.persistence.stores import authentication_store
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True})
    node = MagicMock()
    node.node_owner.side_effect = owner if isinstance(owner, Exception) else None
    node.node_owner.return_value = None if isinstance(owner, Exception) else owner
    monkeypatch.setitem(sys.modules, "ciris_server", node)
    engine = MagicMock()
    engine.wa_cert_get.side_effect = lambda wa_id: (
        json.dumps(row) if row is not None and wa_id == OWNER_WA_ID else None
    )
    monkeypatch.setattr(authentication_store, "_get_engine", lambda: engine)
    return node


@pytest.fixture
def auth_service() -> APIAuthService:
    wa_store = Mock()
    wa_store.list_was = AsyncMock(return_value=[])
    service = APIAuthService(auth_service=wa_store)
    service._users["wa-2026-10-01-OTHER2"] = User(
        wa_id="wa-2026-10-01-OTHER2",
        name="Table User",
        auth_type="password",
        api_role=APIRole.OBSERVER,
        wa_role=WARole.OBSERVER,
        created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        password_hash="$2b$12$test_hash",
    )
    service._users_loaded = True
    return service


@pytest.fixture
def auth() -> Mock:
    ctx = Mock()
    ctx.user_id = OWNER_WA_ID
    return ctx


class TestGetUserNodeOwner:
    @pytest.mark.asyncio
    async def test_owner_by_wa_id_gets_their_detail(self, monkeypatch, auth, auth_service):
        """NEGATIVE on the old code: this answered 404 for the node-claimed owner."""
        _install_node(monkeypatch, _row())

        detail = await get_user(OWNER_WA_ID, auth, auth_service, None)

        assert detail.user_id == OWNER_WA_ID
        assert detail.wa_id == OWNER_WA_ID
        assert detail.username == "Node Owner"
        assert detail.auth_type == "oauth"
        assert detail.oauth_provider == "google"
        assert detail.api_role == APIRole.SYSTEM_ADMIN
        assert detail.wa_role == WARole.ROOT
        assert detail.created_at == datetime(2026, 10, 1, 12, 0, 0, 518921, tzinfo=timezone.utc)
        # The auth service's role mapping: ROOT is SYSTEM_ADMIN plus AUTHORITY.
        assert set(detail.permissions) == set(auth_service.get_permissions_for_role(APIRole.SYSTEM_ADMIN)) | set(
            auth_service.get_permissions_for_role(APIRole.AUTHORITY)
        )
        assert PERMISSION_WA_MINT in detail.permissions
        assert PERMISSION_USERS_DELETE in detail.permissions
        # Nothing the record does not carry is filled in.
        assert detail.oauth_email is None
        assert detail.oauth_name is None
        assert detail.oauth_external_id is None
        assert detail.last_login is None
        assert detail.custom_permissions is None
        assert detail.wa_parent_id is None
        assert detail.api_keys_count == 0
        assert detail.linked_oauth_accounts == []

    @pytest.mark.asyncio
    async def test_owner_by_fed_id_gets_their_detail(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row())

        detail = await get_user(OWNER_FED_ID, auth, auth_service, None)

        assert detail.user_id == OWNER_FED_ID
        assert detail.wa_id == OWNER_WA_ID

    @pytest.mark.asyncio
    async def test_non_owner_id_is_still_404(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row())

        with pytest.raises(HTTPException) as exc:
            await get_user("wa-2026-10-01-NOBODY", auth, auth_service, None)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_an_owner_without_a_row_keeps_404(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, None)

        with pytest.raises(HTTPException) as exc:
            await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_an_unclaimed_node_keeps_404(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row(), owner=None)

        with pytest.raises(HTTPException) as exc:
            await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_raising_server_is_503_not_404(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row(), owner=RuntimeError("store unavailable"))

        with pytest.raises(HTTPException) as exc:
            await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert exc.value.status_code == 503
        assert exc.value.detail == ERROR_OWNER_RECORD_UNREADABLE

    @pytest.mark.asyncio
    async def test_a_password_owner_is_answered_from_the_record(self, monkeypatch, auth, auth_service):
        """An owner with a password is said to have one; the hash itself goes nowhere."""
        _install_node(monkeypatch, _row(oauth_provider=None, token_type="standard", password_hash="$2b$12$secret"))

        detail = await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert detail.auth_type == "password"
        assert detail.oauth_provider is None
        assert "secret" not in detail.model_dump_json()

    @pytest.mark.asyncio
    async def test_a_key_only_owner_is_a_certificate_user(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row(oauth_provider=None, token_type="standard"))

        detail = await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert detail.auth_type == "certificate"

    @pytest.mark.asyncio
    async def test_the_session_role_spelling_is_not_a_wa_role(self, monkeypatch, auth, auth_service):
        """The role "SYSTEM_ADMIN" is no WaRole, so the row says nothing that can be used (503, never "no such user")."""
        _install_node(monkeypatch, _row(role="SYSTEM_ADMIN"))

        with pytest.raises(HTTPException) as exc:
            await get_user(OWNER_WA_ID, auth, auth_service, None)
        assert exc.value.status_code == 503

    @pytest.mark.asyncio
    async def test_table_row_answers_without_asking_the_node(self, monkeypatch, auth, auth_service):
        node = _install_node(monkeypatch, _row())

        detail = await get_user("wa-2026-10-01-OTHER2", auth, auth_service, None)
        assert detail.username == "Table User"
        node.node_owner.assert_not_called()


@pytest.mark.asyncio
async def test_fold_off_is_no_owner_and_does_not_ask_the_server(monkeypatch, auth, auth_service):
    node = _install_node(monkeypatch, _row())
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setattr(node_fold, "fold_status", lambda: None)

    with pytest.raises(HTTPException) as exc:
        await get_user(OWNER_WA_ID, auth, auth_service, None)
    assert exc.value.status_code == 404
    node.node_owner.assert_not_called()


class TestListUsersNodeOwner:
    async def _list(self, auth, auth_service, **filters):
        params = {
            "page": 1,
            "page_size": 20,
            "search": None,
            "auth_type": None,
            "api_role": None,
            "wa_role": None,
            "is_active": None,
        }
        params.update(filters)
        return await list_users(auth, auth_service, None, **params)

    @pytest.mark.asyncio
    async def test_owner_is_listed_when_the_table_lacks_them(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row())

        page = await self._list(auth, auth_service)

        assert page.total == 2
        assert [item.user_id for item in page.items] == [OWNER_WA_ID, "wa-2026-10-01-OTHER2"]
        owner = page.items[0]
        assert owner.api_role == APIRole.SYSTEM_ADMIN
        assert owner.wa_role == WARole.ROOT
        assert owner.auth_type == "oauth"

    @pytest.mark.asyncio
    async def test_filters_apply_to_the_owner(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row())

        page = await self._list(auth, auth_service, api_role=APIRole.OBSERVER)

        assert [item.user_id for item in page.items] == ["wa-2026-10-01-OTHER2"]

    @pytest.mark.asyncio
    async def test_owner_already_in_table_is_not_listed_twice(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row())
        auth_service._users[OWNER_WA_ID] = replace(auth_service._users["wa-2026-10-01-OTHER2"], wa_id=OWNER_WA_ID)

        page = await self._list(auth, auth_service)

        assert sorted(item.user_id for item in page.items) == ["wa-2026-10-01-OTHER2", OWNER_WA_ID]

    @pytest.mark.asyncio
    async def test_an_unclaimed_node_lists_the_table_only(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, None, owner=None)

        page = await self._list(auth, auth_service)

        assert [item.user_id for item in page.items] == ["wa-2026-10-01-OTHER2"]

    @pytest.mark.asyncio
    async def test_raising_server_is_503(self, monkeypatch, auth, auth_service):
        _install_node(monkeypatch, _row(), owner=RuntimeError("store unavailable"))

        with pytest.raises(HTTPException) as exc:
            await self._list(auth, auth_service)
        assert exc.value.status_code == 503
