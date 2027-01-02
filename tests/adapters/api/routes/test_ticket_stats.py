"""The tickets are counted without being sent (CIRISAgent#1207).

The app showed four numbers by fetching up to 1,000 tickets and counting them itself. Every refresh of a
dashboard carried other people's addresses and requests over the wire to make four integers.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.auth import get_current_user
from ciris_engine.logic.adapters.api.models import TokenData
from ciris_engine.logic.adapters.api.routes import tickets as routes

SAM, LEE = "wa-2026-11-30-AAAAAA", "wa-2026-11-30-BBBBBB"


def _user(role: str, user_id: str = SAM, email: Optional[str] = None) -> TokenData:
    return TokenData(username="shown-name", user_id=user_id, email=email, role=role)


def _ticket(ticket_id: str, owner: Optional[str], status: str, priority: Any = 5) -> Dict[str, Any]:
    return {
        "ticket_id": ticket_id,
        "sop": "DSAR_ACCESS",
        "ticket_type": "dsar",
        "status": status,
        "priority": priority,
        "email": "someone@example.org",
        "user_identifier": owner,
        "submitted_at": "2026-11-30T00:00:00Z",
        "deadline": None,
        "last_updated": "2026-11-30T00:00:00Z",
        "completed_at": None,
        "metadata": {},
        "notes": "a request in a person's own words",
        "automated": False,
        "correlation_id": None,
        "agent_occurrence_id": "__shared__",
    }


ALL: List[Dict[str, Any]] = [
    _ticket("T-1", SAM, "pending", 9),
    _ticket("T-2", SAM, "completed"),
    _ticket("T-3", LEE, "pending", 8),
    _ticket("T-4", LEE, "in_progress", 7),
    _ticket("T-5", None, "cancelled", 10),
    _ticket("T-6", None, "blocked"),
]


async def _stats(user: TokenData, tickets: Optional[List[Dict[str, Any]]] = None) -> routes.TicketStatsResponse:
    with patch.object(routes, "every_ticket", return_value=list(ALL if tickets is None else tickets)):
        return await routes.get_ticket_stats(Mock(), user)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["ADMIN", "AUTHORITY", "SYSTEM_ADMIN"])
async def test_an_admin_gets_the_count_of_every_ticket(role: str) -> None:
    stats = await _stats(_user(role))
    assert stats.everyones is True
    assert stats.total == 6
    assert stats.by_status == {
        "pending": 2,
        "in_progress": 1,
        "completed": 1,
        "cancelled": 1,
        "failed": 0,
        "blocked": 1,
    }
    assert stats.urgent == 3 and stats.urgent_from == 8


@pytest.mark.asyncio
async def test_anyone_else_gets_the_count_of_their_own() -> None:
    """The rule of the list: a count must not tell an observer how many requests other people made."""
    stats = await _stats(_user("OBSERVER"))
    assert stats.everyones is False
    assert stats.total == 2 and stats.urgent == 1
    assert stats.by_status["pending"] == 1 and stats.by_status["completed"] == 1
    assert sum(stats.by_status.values()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["SERVICE_ACCOUNT", "not-a-role"])
async def test_a_caller_who_is_no_admin_and_owns_nothing_counts_nothing(role: str) -> None:
    stats = await _stats(_user(role, user_id="wa-somebody-else"))
    assert stats.everyones is False and stats.total == 0 and stats.urgent == 0
    assert set(stats.by_status.values()) == {0}


@pytest.mark.asyncio
async def test_every_known_status_is_named_when_there_are_no_tickets() -> None:
    stats = await _stats(_user("ADMIN"), tickets=[])
    assert stats.total == 0
    assert stats.by_status == {known: 0 for known in routes.KNOWN_TICKET_STATUSES}


@pytest.mark.asyncio
async def test_a_status_nobody_foresaw_is_counted_under_its_own_name() -> None:
    """The parts add up to the total, whatever a ticket's status says."""
    stats = await _stats(_user("ADMIN"), tickets=[_ticket("T-X", SAM, "on_hold"), _ticket("T-Y", SAM, "on_hold")])
    assert stats.by_status["on_hold"] == 2
    assert sum(stats.by_status.values()) == stats.total == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", [None, "9", True, 7])
async def test_what_is_no_urgent_priority_is_not_counted_as_urgent(priority: Any) -> None:
    stats = await _stats(_user("ADMIN"), tickets=[_ticket("T-X", SAM, "pending", priority)])
    assert stats.total == 1 and stats.urgent == 0


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_read_is_not_counted_as_empty() -> None:
    with patch.object(routes, "every_ticket", side_effect=RuntimeError("store closed")):
        with pytest.raises(HTTPException) as refused:
            await routes.get_ticket_stats(Mock(), _user("ADMIN"))
    assert refused.value.status_code == 503


def test_the_read_for_counting_raises_where_the_list_answers_nothing() -> None:
    """`list_tickets` swallows a failure of the store; the count must see it."""
    from ciris_engine.logic.persistence.models import tickets as store

    with patch.object(store, "_iter_ticket_pages", side_effect=RuntimeError("store closed")):
        assert store.list_tickets() == []
        with pytest.raises(RuntimeError):
            store.every_ticket()


def _client(user: TokenData) -> TestClient:
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def test_over_the_wire_the_answer_holds_numbers_and_nothing_of_a_ticket() -> None:
    with patch.object(routes, "every_ticket", return_value=list(ALL)):
        answer = _client(_user("ADMIN")).get("/v1/tickets/stats")
    assert answer.status_code == 200
    body = answer.json()
    assert set(body) == {"total", "by_status", "urgent", "urgent_from", "everyones"}
    assert all(isinstance(count, int) for count in body["by_status"].values())
    for told in ("someone@example.org", "a request in a person's own words", "T-1", SAM, LEE):
        assert told not in answer.text


def test_stats_is_not_read_as_the_id_of_a_ticket() -> None:
    """The route stands before `/{ticket_id}`. After it, this path would look a ticket up and answer 404."""
    with patch.object(routes, "every_ticket", return_value=[]), patch.object(routes, "get_ticket") as looked_up:
        answer = _client(_user("ADMIN")).get("/v1/tickets/stats")
    assert answer.status_code == 200 and answer.json()["total"] == 0
    looked_up.assert_not_called()


def test_without_a_session_there_is_no_count() -> None:
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    with patch.object(routes, "every_ticket", return_value=list(ALL)) as read:
        answer = TestClient(app).get("/v1/tickets/stats")
    assert answer.status_code in (401, 403)
    read.assert_not_called()
