"""A setting is still found on an install with many settings, and a slow store does not stop the agent."""

import asyncio
import time

import pytest

from ciris_engine.schemas.services.graph_core import GraphScope
from tests.ciris_engine.logic.services.graph.test_config_service import (  # noqa: F401 - fixtures
    config_service,
    memory_service,
    temp_db,
    time_service,
)


@pytest.mark.asyncio
async def test_no_setting_is_lost_past_a_hundred(config_service):  # noqa: F811
    keys = [f"adapter.a{i:03d}.setting" for i in range(130)]
    for i, key in enumerate(keys):
        await config_service.set_config(key, i, updated_by="test")

    config_service._config_cache.clear()  # what a restart does
    lost = [key for key in keys if await config_service.get_config(key) is None]
    assert lost == []
    assert set(keys) <= set(await config_service.list_configs())


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type,reader", [("config", "get_nodes_by_type"), (None, "get_all_graph_nodes")])
async def test_a_slow_store_read_does_not_hold_the_event_loop(
    memory_service, monkeypatch, node_type, reader  # noqa: F811
):
    def slow(**_kw):
        time.sleep(0.5)
        return []

    monkeypatch.setattr(f"ciris_engine.logic.persistence.{reader}", slow)
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    await memory_service._fetch_nodes_for_search(GraphScope.LOCAL, node_type, 100)
    ticker.cancel()
    assert ticks >= 5, "the loop was held while the store read ran"
