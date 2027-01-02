"""A data request is answered at once only for the person themself, or for an admin.

Until 3.1.2 `POST /v1/dsar` took no session and answered whoever named a user id: with that person's consent record,
the channels they talk in and how much, or by starting the deletion of what the agent knows of them. The request about
several sources took a session, anybody's. Everybody may still ask, without an account too; then a human looks first.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ciris_adapters.external_data_sql import data_request_routes
from ciris_engine.logic.adapters.api import auth
from ciris_engine.logic.adapters.api.models import TokenData
from ciris_engine.logic.adapters.api.routes import dsar
from ciris_engine.schemas.consent.core import DSARExportFormat, DSARExportPackage

ANA, BEN = "wa-2026-01-01-ANA001", "wa-2026-01-01-BEN001"
STORE, RECORD = dsar._store_dsar_ticket, dsar._get_dsar_record


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The two routers, three sessions, and services that write down what they were asked for."""
    people = {
        "ana": TokenData(username="Ana", user_id=ANA, role="OBSERVER", email="ana@example.com"),
        "ben": TokenData(username=ANA, user_id=BEN, role="OBSERVER"),  # calls himself by her id
        "root": TokenData(username="root", user_id="wa-root", role="SYSTEM_ADMIN"),
    }

    async def who(_request: Any, token: Any) -> TokenData:
        person = people.get(getattr(token, "credentials", ""))
        if person is None:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        return person

    package = DSARExportPackage(
        user_id=ANA,
        request_id="r",
        export_format=DSARExportFormat.JSON,
        generated_at=datetime.now(timezone.utc),
        file_path=None,
        file_size_bytes=1,
        record_counts={"consent_records": 1},
        checksum="a" * 64,
    )
    automation = SimpleNamespace(
        handle_access_request=AsyncMock(return_value=None), handle_export_request=AsyncMock(return_value=package)
    )
    consent = SimpleNamespace(revoke_consent=AsyncMock(return_value=None))
    result = SimpleNamespace(
        total_sources=2, processing_time_seconds=0.1, model_dump=lambda **_: {"total_sources": 2, "of": ANA}
    )
    orchestrator = SimpleNamespace(
        handle_access_request_multi_source=AsyncMock(return_value=result),
        handle_deletion_request_multi_source=AsyncMock(return_value=result),
    )
    stored: Dict[str, Dict[str, Any]] = {}

    def store(**row: Any) -> bool:
        stored[row["ticket_id"]] = {**row, "last_updated": "now", "submitted_at": "now"}
        return True

    monkeypatch.setattr(auth, "get_current_user", who)
    monkeypatch.setattr(dsar, "_initialize_services", lambda _req: (consent, automation))
    monkeypatch.setattr(data_request_routes, "_initialize_orchestrator", lambda _req: orchestrator)
    for module in (dsar, data_request_routes):
        monkeypatch.setattr(module, "_store_dsar_ticket", store)
        monkeypatch.setattr(module, "_get_dsar_record", stored.get)
    app = FastAPI()
    app.include_router(dsar.router, prefix="/v1")
    app.include_router(data_request_routes.router, prefix="/v1")

    async def session(request: Any) -> TokenData:
        name = (request.headers.get("authorization") or "").replace("Bearer ", "")
        return await who(request, SimpleNamespace(credentials=name))

    from fastapi import Request

    async def current(request: Request) -> TokenData:
        return await session(request)

    app.dependency_overrides[dsar.get_current_user] = current
    yield SimpleNamespace(
        api=TestClient(app), automation=automation, consent=consent, orchestrator=orchestrator, stored=stored
    )


def ask(world: SimpleNamespace, kind: str, who: str = "", path: str = "/v1/dsar") -> Any:
    headers = {"Authorization": f"Bearer {who}"} if who else {}
    body = {"request_type": kind, "email": "ana@example.com", "user_identifier": ANA}
    return world.api.post(path, json=body, headers=headers)


@pytest.mark.parametrize("who", ["", "ben"])
@pytest.mark.parametrize("kind", ["access", "export", "delete"])
def test_a_request_about_somebody_else_is_written_down_and_nothing_more(
    world: SimpleNamespace, kind: str, who: str
) -> None:
    answer = ask(world, kind, who)
    assert answer.status_code == 200
    data = answer.json()["data"]
    assert data["status"] == "pending_review" and "14 days" in data["message"]
    assert "access_package" not in data and "export_package" not in data
    world.automation.handle_access_request.assert_not_awaited()
    world.automation.handle_export_request.assert_not_awaited()
    world.consent.revoke_consent.assert_not_awaited()
    (row,) = world.stored.values()
    assert row["user_identifier"] == ANA and row["automated"] is False and row["export_package"] is None
    assert datetime.strptime(data["estimated_completion"], "%Y-%m-%d").date() > datetime.now(timezone.utc).date()


@pytest.mark.parametrize("who", ["ana", "root"])
def test_the_person_and_an_admin_are_answered_at_once(world: SimpleNamespace, who: str) -> None:
    data = ask(world, "export", who).json()["data"]
    assert data["status"] == "completed" and data["export_package"]["user_id"] == ANA
    ask(world, "delete", who)
    world.consent.revoke_consent.assert_awaited_once()
    assert world.consent.revoke_consent.await_args.kwargs["user_id"] == ANA


@pytest.fixture
def tickets(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Dict[str, Any]]:
    """The rows as the store gets them, not the arguments of the function that writes them."""
    rows: Dict[str, Dict[str, Any]] = {}

    def create(**row: Any) -> bool:
        rows[row["ticket_id"]] = {**row, "submitted_at": "now", "last_updated": "now"}
        return True

    monkeypatch.setattr(dsar, "create_ticket", create)
    monkeypatch.setattr(dsar, "get_ticket", rows.get)
    monkeypatch.setattr(
        dsar, "list_tickets", lambda ticket_type, status: [r for r in rows.values() if r["status"] == status]
    )
    monkeypatch.setattr(dsar, "_store_dsar_ticket", STORE)
    monkeypatch.setattr(dsar, "_get_dsar_record", RECORD)
    return rows


@pytest.mark.parametrize("who", ["", "ben"])
def test_the_agent_does_not_start_on_what_a_stranger_asks(
    world: SimpleNamespace, tickets: Dict[str, Dict[str, Any]], who: str
) -> None:
    """Up to 3.1.2 it took the request up in its next round, with the tools that hand out and delete."""
    from ciris_engine.schemas.services.budget_envelope import EXECUTING_TICKET_STATUSES, is_unapproved_proposal

    number = ask(world, "delete", who).json()["data"]["ticket_id"]
    ticket = tickets[number]
    assert ticket["status"] not in EXECUTING_TICKET_STATUSES and is_unapproved_proposal(ticket)
    said = ticket["metadata"]["__proposal__"]
    assert ANA in said["goal_description"] and "ana@example.com" in said["goal_description"]
    assert said["proposed_by"] == ("signed_in_person" if who else "unknown_sender"), "a value the app puts into words"

    (listed,) = world.api.get("/v1/dsar", headers={"Authorization": "Bearer root"}).json()["data"]["requests"]
    assert (listed["ticket_id"], listed["status"], listed["sender_shown"]) == (number, "pending_review", False)
    assert world.api.get(f"/v1/dsar/{number}").json()["data"]["status"] == "pending_review"


def test_a_ticket_about_somebody_tells_a_stranger_nothing_of_them(
    world: SimpleNamespace, tickets: Dict[str, Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    progress = SimpleNamespace(
        completion_percentage=40.0,
        current_phase="p",
        model_dump=lambda: {"user_id": ANA, "completion_percentage": 40.0},
    )
    automation = SimpleNamespace(get_deletion_status=AsyncMock(return_value=progress))
    monkeypatch.setattr(dsar, "DSARAutomationService", lambda **_: automation)
    monkeypatch.setattr(dsar, "ConsentService", lambda **_: object())
    strangers, own = (ask(world, "delete", who).json()["data"]["ticket_id"] for who in ("", "ana"))

    def progress_of(ticket: str, who: str = "") -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {who}"} if who else {}
        return dict(world.api.get(f"/v1/dsar/{ticket}/deletion-status", headers=headers).json()["data"])

    for who in ("", "ben"):
        told = progress_of(strangers, who)
        assert told["status"] == "pending_review" and "completion_percentage" not in told and ANA not in str(told)
    automation.get_deletion_status.assert_not_awaited()
    for ticket, who in ((strangers, "ana"), (strangers, "root"), (own, "")):
        assert progress_of(ticket, who)["completion_percentage"] == 40.0


def test_a_session_that_does_not_hold_is_refused_and_nothing_is_written(world: SimpleNamespace) -> None:
    assert ask(world, "access", "gone").status_code == 401
    assert world.stored == {}


def test_several_sources_are_asked_only_for_the_person_or_an_admin(world: SimpleNamespace) -> None:
    several = "/v1/dsar/multi-source"
    for kind in ("access", "delete"):
        assert ask(world, kind, "ben", several).status_code == 403
        assert ask(world, kind, "", several).status_code == 401
    world.orchestrator.handle_access_request_multi_source.assert_not_awaited()
    world.orchestrator.handle_deletion_request_multi_source.assert_not_awaited()

    ticket = ask(world, "access", "ana", several).json()["data"]["ticket_id"]
    for path in (f"{several}/{ticket}", f"{several}/{ticket}/partial"):
        assert world.api.get(path, headers={"Authorization": "Bearer ben"}).status_code == 404
    assert world.api.delete(f"{several}/{ticket}", headers={"Authorization": "Bearer ben"}).status_code == 404
    assert ask(world, "access", "root", several).status_code == 200
