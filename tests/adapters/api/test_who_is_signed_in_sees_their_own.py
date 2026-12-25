"""Somebody who is merely signed in reads what is theirs. What others asked, and the logs, are an admin's to read.

Eric's ruling for tickets (2026-11-30), held for the other readers too: on an agent used by several people, any of them
could read everybody's pending deferrals, the audit trail with the start of every answer, the logs, the reasoning traces
and the picture of the whole memory.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.dependencies.auth import require_admin
from ciris_engine.logic.adapters.api.routes import audit, memory, telemetry, wa
from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.services.authority.wise_authority import PendingDeferral
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType


def _session(user_id: str, role: UserRole = UserRole.OBSERVER) -> AuthContext:
    return AuthContext(user_id=user_id, role=role, permissions=set(), authenticated_at=datetime.now(timezone.utc))


def _deferral(user_id: Any) -> PendingDeferral:
    return PendingDeferral(
        deferral_id=f"d-{user_id}",
        created_at=datetime.now(timezone.utc),
        deferred_by="agent",
        task_id="t",
        thought_id="th",
        reason="asked about something private",
        user_id=user_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session, sees",
    [
        (_session("ana"), ["d-ana"]),
        (_session("nobody"), []),
        (_session("root", UserRole.ADMIN), ["d-ana", "d-ben", "d-None"]),
    ],
)
async def test_a_deferral_is_for_the_one_who_asked_and_for_an_admin(session: AuthContext, sees: List[str]) -> None:
    service = SimpleNamespace(
        get_pending_deferrals=AsyncMock(return_value=[_deferral(u) for u in ("ana", "ben", None)])
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(wise_authority_service=service)))
    response = await wa.get_deferrals(request, session, None)  # type: ignore[arg-type]
    assert [d.deferral_id for d in response.data.deferrals] == sees and response.data.total == len(sees)


@pytest.mark.parametrize("name", ["get_system_logs", "get_reasoning_traces", "download_logs"])
def test_logs_and_reasoning_take_an_admin(name: str) -> None:
    (route,) = [r for r in telemetry.router.routes if getattr(getattr(r, "endpoint", None), "__name__", "") == name]
    assert require_admin in [d.call for d in route.dependant.dependencies]  # type: ignore[attr-defined]


def test_the_audit_trail_takes_an_admin() -> None:
    from ciris_engine.schemas.api.auth import ROLE_PERMISSIONS, Permission

    reads = [r for r in audit.router.routes if "GET" in (getattr(r, "methods", None) or ()) or "search" in r.path]
    assert len(reads) >= 3
    for route in reads:
        assert require_admin in [d.call for d in route.dependant.dependencies], route.path  # type: ignore[attr-defined]
    assert not {Permission.VIEW_AUDIT, Permission.VIEW_LOGS} & ROLE_PERMISSIONS[UserRole.OBSERVER]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["logs", "traces"])
async def test_the_export_for_collectors_is_no_way_round(signal: str, monkeypatch: pytest.MonkeyPatch) -> None:
    exported = AsyncMock(return_value={})
    monkeypatch.setattr(telemetry, f"_export_otlp_{signal}", exported)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(visibility_service=object())))
    with pytest.raises(HTTPException) as refused:
        await telemetry.get_otlp_telemetry(request, _session("ana"), signal)  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    exported.assert_not_awaited()
    assert await telemetry.get_otlp_telemetry(request, _session("root", UserRole.ADMIN), signal) == {}  # type: ignore[arg-type]


def _memory(node_id: str, by: str) -> GraphNode:
    return GraphNode(id=node_id, type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"created_by": by})


@pytest.mark.asyncio
async def test_the_picture_of_the_memory_shows_what_the_timeline_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: List[Any] = []

    async def nodes(**kwargs: Any) -> List[GraphNode]:
        asked.append(kwargs["user_filter_ids"])
        return [_memory("concept/anas-note", "ana"), _memory("concept/bens-note", "ben")]

    drawn: List[List[str]] = []
    monkeypatch.setattr(memory, "query_timeline_nodes", nodes)
    monkeypatch.setattr(memory, "query_edges_for_visualization", lambda found, max_edges: [])
    monkeypatch.setattr(memory, "generate_svg", lambda nodes, **_: drawn.append([n.id for n in nodes]) or "<svg/>")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(authentication_service=object())))
    options = dict(hours=24, layout="timeline", width=800, height=600, scope=None, type=None)
    for session in (_session("ana"), _session("root", UserRole.ADMIN)):
        await memory.visualize_graph(request, session, object(), **options)  # type: ignore[arg-type]
    assert asked == [["ana"], None]
    assert drawn == [["concept/anas-note"], ["concept/anas-note", "concept/bens-note"]]


@pytest.mark.asyncio
async def test_the_edges_of_a_node_are_for_who_may_read_the_node() -> None:
    service = SimpleNamespace(
        recall=AsyncMock(return_value=[_memory("concept/bens-note", "ben")]), get_edges=AsyncMock(return_value=[])
    )
    request = SimpleNamespace(
        state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace(authentication_service=object()))
    )
    with pytest.raises(HTTPException) as refused:
        await memory.get_node_edges(request, _session("ana"), service, "concept/bens-note")  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    service.get_edges.assert_not_awaited()
    for session in (_session("ben"), _session("root", UserRole.ADMIN)):
        await memory.get_node_edges(request, session, service, "concept/bens-note")  # type: ignore[arg-type]
    assert service.get_edges.await_count == 2
