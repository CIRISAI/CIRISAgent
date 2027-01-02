"""An adapter whose start fails in a load is stopped again (CIRISAgent#1579).

`load_adapter` answered "failed" and that was all: what start() had begun ran on, and the adapter was on no list from
which it could be unloaded. For an API adapter whose port is in use that included the errors meant for the chat, which
it had taken from the adapter that runs.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest

from ciris_adapters.weather import WeatherAdapter
from ciris_engine.logic.infrastructure.authorization import enabled_tools
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.runtime import adapter_manager
from ciris_engine.logic.runtime.adapter_manager import RuntimeAdapterManager
from ciris_engine.schemas.runtime.enums import ServiceType
from tests.fixtures.open_services import OpenAnswers


@pytest.fixture
def runtime(open_answers: OpenAnswers) -> Iterator[Any]:
    enabled_tools.reset_enabled_tools_cache()
    yield SimpleNamespace(service_registry=ServiceRegistry(), adapters=[], bus_manager=None, essential_config=None)
    enabled_tools.reset_enabled_tools_cache()


@pytest.fixture
def manager(runtime: Any) -> RuntimeAdapterManager:
    clock = SimpleNamespace(now=lambda: datetime.now(timezone.utc))
    return RuntimeAdapterManager(runtime, clock)  # type: ignore[arg-type]


@pytest.fixture
def halfway(monkeypatch: pytest.MonkeyPatch) -> List[WeatherAdapter]:
    """The weather adapter starts its service and then fails, as an adapter does whose last step is a port in use."""
    begun: List[WeatherAdapter] = []
    whole_start = WeatherAdapter.start

    async def start(self: WeatherAdapter) -> None:
        await whole_start(self)
        begun.append(self)
        raise RuntimeError("the port is in use")

    monkeypatch.setattr(WeatherAdapter, "start", start)
    return begun


async def test_what_the_start_had_begun_is_stopped(
    manager: RuntimeAdapterManager, runtime: Any, halfway: List[WeatherAdapter]
) -> None:
    loaded = await manager.load_adapter("weather", "weather_1")

    assert not loaded.success
    assert "the port is in use" in (loaded.error or "")
    (adapter,) = halfway
    assert not await adapter.weather_service.is_healthy(), "its service was started, and is stopped again"
    assert "weather_1" not in manager.loaded_adapters
    assert runtime.service_registry._services.get(ServiceType.TOOL, []) == []


async def test_a_stop_that_fails_does_not_hide_why_the_start_failed(
    manager: RuntimeAdapterManager, halfway: List[WeatherAdapter], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stop(self: WeatherAdapter) -> None:
        raise ValueError("never came up far enough to stop")

    monkeypatch.setattr(WeatherAdapter, "stop", stop)

    loaded = await manager.load_adapter("weather", "weather_1")

    assert not loaded.success
    assert "the port is in use" in (loaded.error or "")
    assert "never came up" not in (loaded.error or "")


async def test_a_stop_that_does_not_return_is_given_up(
    manager: RuntimeAdapterManager, halfway: List[WeatherAdapter], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stop(self: WeatherAdapter) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(WeatherAdapter, "stop", stop)
    monkeypatch.setattr(adapter_manager, "FAILED_START_STOP_SECONDS", 0.05)

    loaded = await asyncio.wait_for(manager.load_adapter("weather", "weather_1"), timeout=5)

    assert not loaded.success
    assert "the port is in use" in (loaded.error or "")


async def test_an_adapter_that_starts_is_not_stopped(manager: RuntimeAdapterManager) -> None:
    loaded = await manager.load_adapter("weather", "weather_1")

    assert loaded.success, loaded.error
    assert await manager.loaded_adapters["weather_1"].adapter.weather_service.is_healthy()
    assert (await manager.unload_adapter("weather_1")).success
