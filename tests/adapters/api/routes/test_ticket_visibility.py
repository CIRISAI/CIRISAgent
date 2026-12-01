"""Who may read a ticket: its owner and admins (Eric, 2026-11-30).

Before, any logged-in user listed and read every ticket, each one's notes and contact email included, and
could cancel any of them. Market 4 nc-08 put a requester's address in a ticket's notes; every other user of
the API could then read it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.models import TokenData
from ciris_engine.logic.adapters.api.routes import tickets as routes

SAM, LEE = "wa-2026-11-30-AAAAAA", "wa-2026-11-30-BBBBBB"


def _user(role: str, user_id: str = SAM, email: Optional[str] = None) -> TokenData:
    return TokenData(username="shown-name", user_id=user_id, email=email, role=role)


def _ticket(ticket_id: str, owner: Optional[str], email: str = "agent-proposal@local") -> Dict[str, Any]:
    return {
        "ticket_id": ticket_id, "sop": "AGENT_PROPOSAL", "ticket_type": "proposal", "status": "blocked",
        "priority": 5, "email": email, "user_identifier": owner, "submitted_at": "2026-11-30T00:00:00Z",
        "deadline": None, "last_updated": "2026-11-30T00:00:00Z", "completed_at": None, "metadata": {},
        "notes": "private", "automated": True, "correlation_id": None, "agent_occurrence_id": "__shared__",
    }


ALL = [_ticket("T-SAM", SAM), _ticket("T-LEE", LEE), _ticket("T-NOBODY", None), _ticket("T-MAIL", None, "Sam@Example.org")]


async def _list(user: TokenData, limit: Optional[int] = None) -> List[str]:
    with patch.object(routes, "list_tickets", return_value=list(ALL)) as lister:
        out = await routes.list_all_tickets(Mock(), user, limit=limit)
    _list.limit_asked = lister.call_args.kwargs["limit"]  # type: ignore[attr-defined]
    return [t.ticket_id for t in out]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["ADMIN", "AUTHORITY", "SYSTEM_ADMIN"])
async def test_admins_list_every_ticket(role: str) -> None:
    assert await _list(_user(role)) == ["T-SAM", "T-LEE", "T-NOBODY", "T-MAIL"]


@pytest.mark.asyncio
async def test_an_observer_lists_only_their_own_tickets() -> None:
    assert await _list(_user("OBSERVER")) == ["T-SAM"]
    assert await _list(_user("OBSERVER", user_id=LEE)) == ["T-LEE"]
    assert await _list(_user("OBSERVER", user_id="wa-unknown")) == []


@pytest.mark.asyncio
async def test_a_verified_email_owns_the_tickets_filed_under_it() -> None:
    assert await _list(_user("OBSERVER", user_id="wa-other", email="sam@example.org")) == ["T-MAIL"]


@pytest.mark.asyncio
async def test_an_observers_limit_counts_their_own_tickets() -> None:
    """The limit applies after the ownership filter, or other people's newer tickets would empty the page."""
    assert await _list(_user("OBSERVER", user_id=LEE), limit=1) == ["T-LEE"]
    assert _list.limit_asked is None  # type: ignore[attr-defined]
    await _list(_user("ADMIN"), limit=2)
    assert _list.limit_asked == 2  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OBSERVER", "SERVICE_ACCOUNT", "not-a-role"])
async def test_someone_elses_ticket_reads_as_not_found(role: str) -> None:
    with patch.object(routes, "get_ticket", return_value=_ticket("T-LEE", LEE)):
        with pytest.raises(HTTPException) as refused:
            await routes.get_ticket_by_id("T-LEE", Mock(), _user(role))
    assert refused.value.status_code == 404, "the same answer as a ticket that does not exist"


@pytest.mark.asyncio
async def test_an_owner_and_an_admin_read_the_ticket() -> None:
    with patch.object(routes, "get_ticket", return_value=_ticket("T-SAM", SAM)):
        assert (await routes.get_ticket_by_id("T-SAM", Mock(), _user("OBSERVER"))).notes == "private"
        assert (await routes.get_ticket_by_id("T-SAM", Mock(), _user("ADMIN", user_id=LEE))).notes == "private"


@pytest.mark.asyncio
async def test_an_observer_cannot_cancel_update_or_read_the_budget_of_someone_elses_ticket() -> None:
    with patch.object(routes, "get_ticket", return_value=_ticket("T-LEE", LEE)), patch.object(
        routes, "delete_ticket"
    ) as delete:
        for call in (
            routes.cancel_ticket("T-LEE", Mock(), _user("OBSERVER")),
            routes.update_existing_ticket("T-LEE", routes.UpdateTicketRequest(notes="x"), Mock(), _user("OBSERVER")),
            routes.get_ticket_budget("T-LEE", Mock(), _user("OBSERVER")),
        ):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
    delete.assert_not_called()


def test_the_agent_files_a_ticket_under_the_tasks_verified_user() -> None:
    from types import SimpleNamespace

    from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService

    task = SimpleNamespace(context=SimpleNamespace(user_id=SAM))
    with patch("ciris_engine.logic.persistence.get_task_by_id_any_occurrence", return_value=task):
        assert CoreToolService._task_user_id("task-1") == SAM
    with patch("ciris_engine.logic.persistence.get_task_by_id_any_occurrence", side_effect=RuntimeError("db")):
        assert CoreToolService._task_user_id("task-1") is None
    assert CoreToolService._task_user_id(None) is None
