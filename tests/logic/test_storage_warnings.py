"""An agent whose store takes no writes is not healthy, and a disk that is filling up is said before (CIRISAgent#1413)."""

from __future__ import annotations

import shutil
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ciris_engine.logic.adapters.api.routes.system import health
from ciris_engine.logic.adapters.api.routes.system.schemas import SystemWarning
from ciris_engine.logic.persistence import store_writes as module
from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.persistence.store_writes import StoreWrites
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> StoreWrites:
    clock = Clock()
    fresh = StoreWrites(clock)
    fresh.clock = clock  # type: ignore[attr-defined]
    monkeypatch.setattr(module, "store_writes", fresh)
    monkeypatch.setattr(graph, "store_writes", fresh)
    return fresh


def disk(monkeypatch: pytest.MonkeyPatch, free_mb: int) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=free_mb * 1024 * 1024))


def codes(warnings: List[SystemWarning]) -> List[str]:
    return [w.code for w in warnings]


class Store:
    """An engine whose disk is full, or not."""

    full = True

    def cirisgraph_get_node(self, *_: Any) -> None:
        return None

    def cirisgraph_upsert_node(self, *_: Any) -> None:
        if self.full:
            raise RuntimeError("backend: database or disk is full: /home/x/ciris_engine.db")


def test_writes_that_fail_in_a_row_are_reported_and_one_that_works_ends_it(
    writes: StoreWrites, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk(monkeypatch, 5000)
    store = Store()
    monkeypatch.setattr(graph, "_get_engine", lambda: store)
    node = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={})

    def write() -> None:
        try:
            graph.add_graph_node(node, time_service=None)  # type: ignore[arg-type]
        except RuntimeError:
            pass

    for _ in range(3):
        write()
    assert health._storage_warnings() == [], "three in the same second can be one bad batch"
    writes.clock.now += 600  # type: ignore[attr-defined]
    (warning,) = health._storage_warnings()
    assert (warning.code, warning.severity) == ("store_not_writable", "error")
    assert "10 min" in warning.message and "RuntimeError" in warning.message
    assert "/home/x" not in warning.message, "health is read without a session"

    store.full = False
    write()
    assert health._storage_warnings() == []


def test_one_node_that_is_refused_is_not_a_store_that_is(writes: StoreWrites, monkeypatch: pytest.MonkeyPatch) -> None:
    disk(monkeypatch, 5000)
    writes.clock.now += 3600  # type: ignore[attr-defined]
    writes.failed(ValueError("bad node"))
    writes.failed(ValueError("bad node"))
    assert health._storage_warnings() == []


@pytest.mark.parametrize(
    "free_mb, expected", [(5000, []), (1024, []), (1023, ["disk_space_low"]), (199, ["disk_almost_full"])]
)
def test_a_disk_that_fills_up_is_said_before(
    writes: StoreWrites, monkeypatch: pytest.MonkeyPatch, free_mb: int, expected: List[str]
) -> None:
    disk(monkeypatch, free_mb)
    assert codes(health._storage_warnings()) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code, status",
    [("disk_space_low", "healthy"), ("disk_almost_full", "degraded"), ("store_not_writable", "critical")],
)
async def test_the_status_says_it_too(code: str, status: str) -> None:
    """A warning under a green status is still a green status."""
    from ciris_engine.logic.adapters.api.routes.system.schemas import SystemHealthResponse

    warnings = [SystemWarning(code=code, message="m", severity="error")]
    answered: List[Any] = []

    class Answer(Exception):
        pass

    def response(**fields: Any) -> SystemHealthResponse:
        answered.append(fields)
        raise Answer

    with patch.multiple(
        health,
        get_system_uptime=MagicMock(return_value=1.0),
        get_current_time=MagicMock(),
        get_cognitive_state_safe=MagicMock(return_value="WORK"),
        check_initialization_status=MagicMock(return_value=True),
        collect_service_health=AsyncMock(return_value={"graph": {"available": 5, "healthy": 5}}),
        check_processor_health=AsyncMock(return_value=True),
        collect_system_warnings=AsyncMock(return_value=(False, warnings)),
        SystemHealthResponse=response,
    ):
        with pytest.raises(Answer):
            await health.get_system_health(MagicMock(), None)
    assert answered[0]["status"] == status
