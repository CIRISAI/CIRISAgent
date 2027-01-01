"""The readings that go into the context of a thought, and to the app: how old each is, and when one is over."""

import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import Mock

import pytest

from ciris_engine.logic.adapters.api.routes.system.adapters import get_context_enrichment_cache
from ciris_engine.logic.context import system_snapshot_helpers as helpers
from ciris_engine.schemas.adapters.tools import ToolInfo

KEY = "test:test_list_items"
OTHER = "home_assistant:ha_list_entities"


@pytest.fixture(autouse=True)
def cache() -> Iterator[helpers.ContextEnrichmentCache]:
    kept = helpers.get_enrichment_cache()
    kept.clear()
    yield kept
    kept.clear()


@pytest.fixture
def tool(mock_enrichment_tool_service: Mock, mock_tool_execution_result: Any) -> Mock:
    """It says another thing each time."""
    times = iter(range(1, 100))

    async def execute(*_: Any, **__: Any) -> Any:
        return mock_tool_execution_result.model_copy(update={"data": {"place": f"reading {next(times)}"}})

    mock_enrichment_tool_service.execute_tool.side_effect = execute
    mock_enrichment_tool_service.get_available_tools.return_value = ["test_list_items"]
    return mock_enrichment_tool_service


async def _asked_by_the_app(runtime: Any, refresh: bool = False) -> Dict[str, Any]:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=runtime)))
    answer = await get_context_enrichment_cache(request, Mock(), refresh=refresh)  # type: ignore[arg-type]
    data = answer.data.model_dump()
    assert set(data["entries"]) == set(data["cached_at"]), "each reading with its time"
    return data


@pytest.mark.asyncio
async def test_refresh_asks_again_and_opening_does_not(mock_runtime_with_enrichment: Any, tool: Mock) -> None:
    first = await _asked_by_the_app(mock_runtime_with_enrichment, refresh=True)
    assert first["entries"][KEY] == {"place": "reading 1"}
    again = await _asked_by_the_app(mock_runtime_with_enrichment)
    assert (again["entries"], again["cached_at"]) == (first["entries"], first["cached_at"])
    anew = await _asked_by_the_app(mock_runtime_with_enrichment, refresh=True)
    assert anew["entries"][KEY] == {"place": "reading 2"}
    assert anew["cached_at"][KEY] > first["cached_at"][KEY]


@pytest.mark.asyncio
async def test_a_tool_that_fails_leaves_the_last_reading_with_its_time(
    mock_runtime_with_enrichment: Any, tool: Mock, cache: helpers.ContextEnrichmentCache
) -> None:
    first = await _asked_by_the_app(mock_runtime_with_enrichment, refresh=True)
    tool.execute_tool.side_effect = OSError("no route to host")
    later = await _asked_by_the_app(mock_runtime_with_enrichment, refresh=True)
    assert (later["entries"], later["cached_at"]) == (first["entries"], first["cached_at"])

    cache._cache[KEY].cached_at -= timedelta(hours=1)
    assert (await _asked_by_the_app(mock_runtime_with_enrichment))[
        "entries"
    ] == {}, "but not for longer than it is good"


@pytest.mark.asyncio
async def test_a_tool_that_tells_somebody_outside_waits_to_be_asked(
    mock_runtime_with_enrichment: Any, tool: Mock, mock_enrichment_tool_info: ToolInfo
) -> None:
    """The setup says of the weather: "Nothing is sent before you ask." No start and no thought asks for it."""
    mock_enrichment_tool_info.context_enrichment_params = {"_when_asked": True}
    runtime = mock_runtime_with_enrichment
    tools = await helpers._collect_available_tools(runtime)
    subject = helpers.enrichment_cache_subject(tools, "test")
    await helpers.populate_enrichment_cache_at_startup(runtime, tools)
    assert await helpers._run_context_enrichment_tools(runtime, tools, subject=subject) == {}
    assert (await _asked_by_the_app(runtime))["entries"] == {}
    tool.execute_tool.assert_not_called()

    assert (await _asked_by_the_app(runtime, refresh=True))["entries"][KEY] == {"place": "reading 1"}
    known = await helpers._run_context_enrichment_tools(runtime, tools, subject=subject)
    assert known == {KEY: {"place": "reading 1"}}, "the thoughts have what the person has seen"
    tool.execute_tool.assert_called_once()


def test_what_is_over_goes_and_nothing_else(cache: helpers.ContextEnrichmentCache) -> None:
    for key in ("weather:weather:my_location", "weather_station:read", OTHER):
        cache.set(key, {"place": "Munich"})
    cache.forget("weather")
    assert set(cache.get_all_entries()) == {"weather_station:read", OTHER}


@pytest.mark.asyncio
async def test_a_tool_that_was_running_when_the_place_changed(
    mock_runtime_with_enrichment: Any,
    tool: Mock,
    cache: helpers.ContextEnrichmentCache,
    mock_tool_execution_result: Any,
) -> None:
    """What it brings is about the place before: neither the thought nor the app is told it."""

    async def moved_meanwhile(*_: Any, **__: Any) -> Any:
        cache.forget("test")
        return mock_tool_execution_result

    tool.execute_tool.side_effect = moved_meanwhile
    tools = await helpers._collect_available_tools(mock_runtime_with_enrichment)
    subject = helpers.enrichment_cache_subject(tools, "test")
    assert await helpers._run_context_enrichment_tools(mock_runtime_with_enrichment, tools, subject=subject) == {}
    assert cache.get_all_entries() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"place": "Rosenweg 5", "entities": [{"name": "Rosenweg lamp"}]}, None])
async def test_the_log_says_what_shape_it_has_and_not_what_it_says(
    mock_runtime_with_enrichment: Any,
    tool: Mock,
    mock_tool_execution_result: Any,
    caplog: pytest.LogCaptureFixture,
    data: Optional[Dict[str, Any]],
) -> None:
    async def execute(*_: Any, **__: Any) -> Any:
        return mock_tool_execution_result.model_copy(update={"data": data})

    tool.execute_tool.side_effect = execute
    with caplog.at_level(logging.DEBUG):
        await helpers.refresh_enrichment_cache(mock_runtime_with_enrichment)
    assert "Rosenweg" not in caplog.text
    assert data is None or "returned data: place, entities (1)" in caplog.text
