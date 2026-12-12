"""Every authenticated request loads the user table first (CIRISAgent#1400).

Market 4 ac-04 (RATCHET 46474669073): after a restart the user table had not been loaded (it loads lazily, and
the first load came 8 minutes into the boot), so `get_user` found nobody and "@hollis-m4b" reached the agent as
"@wa-2026-11-30-1125EA". An amendment naming the user by display name then looked violated.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.adapters.api.dependencies import auth as auth_dep
from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService


@pytest.mark.asyncio
async def test_the_user_table_is_loaded_before_the_key_is_looked_up(monkeypatch: pytest.MonkeyPatch) -> None:
    order: List[str] = []
    service = Mock()
    service.ensure_users_loaded = AsyncMock(side_effect=lambda: order.append("load"))
    monkeypatch.setattr(auth_dep, "_ingress_auth_providers", [])
    monkeypatch.setattr(
        auth_dep, "_handle_api_key_auth", lambda request, svc, key: order.append("auth") or SimpleNamespace(user_id="u")
    )
    out = await auth_dep.get_auth_context(Mock(), authorization="Bearer ciris_observer_abc", auth_service=service)
    assert order == ["load", "auth"] and out.user_id == "u"


@pytest.mark.asyncio
async def test_a_failed_load_does_not_fail_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    service = Mock()
    service.ensure_users_loaded = AsyncMock(side_effect=RuntimeError("database not ready"))
    monkeypatch.setattr(auth_dep, "_ingress_auth_providers", [])
    monkeypatch.setattr(auth_dep, "_handle_api_key_auth", lambda request, svc, key: SimpleNamespace(user_id="u"))
    out = await auth_dep.get_auth_context(Mock(), authorization="Bearer ciris_observer_abc", auth_service=service)
    assert out.user_id == "u"


@pytest.mark.asyncio
async def test_a_named_user_keeps_their_name_after_a_restart() -> None:
    """A fresh process: nothing loaded. The first authenticated request loads the user, name included."""
    wa = SimpleNamespace(
        wa_id="wa-2026-11-30-1125EA", name="hollis-m4b", role=None, password_hash="h", created_at=None,
        last_auth=None, parent_wa_id=None, auto_minted=False, oauth_provider=None, oauth_external_id=None,
        oauth_links=[], custom_permissions=None,
    )
    service: Any = object.__new__(APIAuthService)
    service._users = {}
    service._users_loaded = False
    service._load_users_from_db = AsyncMock(side_effect=lambda: service._users.update({wa.wa_id: SimpleNamespace(name=wa.name)}))
    service._load_revoked_tokens = AsyncMock()
    assert service.get_user(wa.wa_id) is None, "before the load: the agent was shown the id"
    await auth_dep._ensure_users_loaded(service)
    assert service.get_user(wa.wa_id).name == "hollis-m4b"
    await auth_dep._ensure_users_loaded(service)
    service._load_users_from_db.assert_awaited_once()
