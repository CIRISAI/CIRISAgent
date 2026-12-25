"""Nobody acts for somebody else: not in their room, not with their outside account, not with this machine's network."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes import agent, users
from ciris_engine.logic.adapters.api.routes.setup import llm_routes
from ciris_engine.schemas.api.auth import AuthContext, UserRole


def _session(user_id: str, role: UserRole = UserRole.OBSERVER) -> AuthContext:
    return AuthContext(user_id=user_id, role=role, permissions=set(), authenticated_at=datetime.now(timezone.utc))


@pytest.mark.parametrize(
    "named, role, goes_to",
    [
        (None, UserRole.OBSERVER, "api_ana"),
        ("", UserRole.OBSERVER, "api_ana"),
        ("api_ana", UserRole.OBSERVER, "api_ana"),
        ("api_ana_second", UserRole.OBSERVER, "api_ana_second"),
        ("api_ben", UserRole.OBSERVER, None),
        ("api_anabel", UserRole.OBSERVER, None),
        ("discord_1_2", UserRole.OBSERVER, None),
        ("123456789012345678", UserRole.OBSERVER, None),  # a Discord channel by its bare number
        ("ws:1", UserRole.OBSERVER, None),
        ("reddit:t3_1", UserRole.OBSERVER, None),
        ("edge:peer", UserRole.OBSERVER, None),
        ("support-1", UserRole.OBSERVER, "support-1@ana"),  # a name of their own choosing: a room for them alone
        ("model_eval_de_7", UserRole.ADMIN, "model_eval_de_7"),
    ],
)
def test_nobody_but_an_admin_writes_into_a_room_that_is_not_theirs(named: Any, role: UserRole, goes_to: Any) -> None:
    """A message brings the room's history to the agent, and its answer lands there: in somebody else's chat."""
    body = agent.InteractRequest(message="What did I say before?", context=agent.MessageContext(channel_id=named))
    if goes_to is None:
        with pytest.raises(HTTPException) as refused:
            agent._room_for(_session("ana", role), body)
        assert refused.value.status_code == 403
    else:
        assert agent._room_for(_session("ana", role), body) == goes_to
        assert agent._room_for(_session("ana", role), agent.InteractRequest(message="hi")) == "api_ana"


@pytest.mark.asyncio
async def test_nobody_says_which_outside_account_is_theirs_without_showing_it() -> None:
    """A Discord id is public. Linked on somebody's word, its owner's next sign-in ends in that somebody's account."""
    service = SimpleNamespace(
        link_user_oauth=AsyncMock(),
        get_user=lambda _user_id: SimpleNamespace(api_role=None, custom_permissions=None),
        get_permissions_for_role=lambda _role: ["memory.read"],
    )
    link = users.LinkOAuthAccountRequest(provider="discord", external_id="1234", account_name="Ben")
    with pytest.raises(HTTPException) as refused:
        await users.link_oauth_account("ana", link, _session("ana"), service)  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    service.link_user_oauth.assert_not_awaited()


@pytest.mark.parametrize("name", ["validate_llm", "list_models", "discover_local_llm", "start_local_server"])
def test_only_an_admin_makes_this_machine_connect_somewhere(name: str) -> None:
    (route,) = [r for r in llm_routes.router.routes if getattr(getattr(r, "endpoint", None), "__name__", "") == name]
    assert llm_routes._require_setup_or_admin in [d.call for d in route.dependant.dependencies]  # type: ignore[attr-defined]
