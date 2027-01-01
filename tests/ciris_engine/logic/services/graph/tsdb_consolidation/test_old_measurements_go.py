"""What the agent measured of itself is deleted after 14 days."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List

import pytest

from ciris_engine.logic.services.graph.tsdb_consolidation import TSDBConsolidationService

NOW = datetime(2027, 1, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def service() -> TSDBConsolidationService:
    return TSDBConsolidationService(time_service=SimpleNamespace(now=lambda: NOW))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_they_go_some_at_a_time_until_none_is_left(
    service: TSDBConsolidationService, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: List[Any] = []
    left = iter([500, 500, 20])

    def delete(*request: Any) -> int:
        asked.append(request)
        return next(left)

    store = SimpleNamespace(graph_delete_nodes_before=delete)
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: store)
    await service._run_scheduled_task()
    assert asked == [("LOCAL", "tsdb_data", "2027-01-06T12:00:00+00:00", 500)] * 3
    assert (await service.get_metrics())["tsdb_datapoints_processed"] == 1020


@pytest.mark.asyncio
async def test_without_a_store_there_is_nothing_to_do(
    service: TSDBConsolidationService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: None)
    await service._run_scheduled_task()
    assert (await service.get_metrics())["tsdb_datapoints_processed"] == 0


@pytest.mark.asyncio
async def test_it_does_not_begin_with_the_start(service: TSDBConsolidationService) -> None:
    await service.start()
    assert await service.is_healthy() and service.get_capabilities().service_name == "TSDBConsolidationService"
    assert service._first_run_delay >= 300 and service._task_run_count == 0
    await service.stop()
