"""A tool can be used from the moment it is switched on, and not after it is switched off.

- The list of tools a request may use was read again only when a request found it more than a minute old, and that
  request still went by the old one. So the first question after switching the weather on was answered with "it is not
  one of the tools I may use here", however long ago the switch was moved.
- Switching one off left its services registered ("would unregister", said the log): it went on until the next start,
  and one that was switched on again was there twice, the stopped one counted as unhealthy.
- One that was chosen in the setup could not be switched off at all: it is not among the loaded ones, so the answer was
  "already gone", and it came back with every start.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest

from ciris_adapters.weather import WeatherAdapter
from ciris_engine.logic.adapters.api.adapter import ApiPlatform
from ciris_engine.logic.infrastructure.authorization import enabled_tools
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.runtime.adapter_manager import RuntimeAdapterManager, type_of
from ciris_engine.schemas.runtime.enums import ServiceType
from tests.fixtures.open_services import OpenAnswers


class _Tools:
    """What the tool bus offers: whatever is registered now."""

    def __init__(self, registry: ServiceRegistry) -> None:
        self.registry = registry

    async def get_all_tool_info(self, handler_name: str = "default") -> List[Any]:
        services = [provider.instance for provider in self.registry._services.get(ServiceType.TOOL, [])]
        core = [SimpleNamespace(name="self_help")]
        return core + [info for service in services for info in await service.get_all_tool_info()]


@pytest.fixture
def runtime(open_answers: OpenAnswers) -> Iterator[Any]:
    enabled_tools.reset_enabled_tools_cache()
    registry = ServiceRegistry()
    enabled_tools.register_tool_name_source(_Tools(registry))
    yield SimpleNamespace(service_registry=registry, adapters=[], bus_manager=None, essential_config=None)
    enabled_tools.reset_enabled_tools_cache()


@pytest.fixture
def manager(runtime: Any) -> RuntimeAdapterManager:
    clock = SimpleNamespace(now=lambda: datetime.now(timezone.utc))
    return RuntimeAdapterManager(runtime, clock)  # type: ignore[arg-type]


async def test_from_the_switch_on_and_until_the_switch_off(manager: RuntimeAdapterManager, runtime: Any) -> None:
    await enabled_tools.prime_enabled_tools(force=True)
    assert enabled_tools.cached_enabled_tools() == {"self_help"}

    for _ in range(2):  # and once more: it is there once
        loaded = await manager.load_adapter("weather", "weather_1")
        assert loaded.success, loaded.error
        assert "weather:current" in (enabled_tools.cached_enabled_tools() or set())
        assert len(runtime.service_registry._services[ServiceType.TOOL]) == 1

        unloaded = await manager.unload_adapter("weather_1")
        assert unloaded.success, unloaded.error
        assert enabled_tools.cached_enabled_tools() == {"self_help"}
        assert runtime.service_registry._services[ServiceType.TOOL] == []


async def test_one_that_was_chosen_in_the_setup_can_be_switched_off(
    manager: RuntimeAdapterManager, runtime: Any
) -> None:
    weather = WeatherAdapter(runtime)
    await weather.start()
    runtime.adapters.append(weather)
    for service in weather.get_services_to_register():
        runtime.service_registry.register_service(service.service_type, service.provider)
    assert type_of(weather) == "weather"

    off = await manager.unload_adapter("weather_bootstrap")
    assert off.success and off.adapter_type == "weather", "by this name it is taken out of the settings"
    assert runtime.adapters == [] and runtime.service_registry._services[ServiceType.TOOL] == []
    assert not await weather.weather_service.is_healthy()
    assert not (await manager.unload_adapter("weather_bootstrap")).success, "gone"


async def test_a_chat_platform_is_not_taken_off_that_way(manager: RuntimeAdapterManager, runtime: Any) -> None:
    api = object.__new__(ApiPlatform)
    api.get_services_to_register = lambda: [  # type: ignore[method-assign]
        SimpleNamespace(service_type=ServiceType.COMMUNICATION, provider=api),
        SimpleNamespace(service_type=ServiceType.TOOL, provider=api),
    ]
    runtime.adapters.append(api)
    assert type_of(api) == "api"
    assert not (await manager.unload_adapter("api_bootstrap")).success and runtime.adapters == [api]


def test_two_of_one_name_are_told_apart() -> None:
    registry = ServiceRegistry()
    one, two = (SimpleNamespace(service_name="same") for _ in range(2))
    for service in (one, two):
        registry.register_service(ServiceType.TOOL, service)
    assert registry.unregister_instance(one) == 1 and registry.unregister_instance(one) == 0
    assert [provider.instance for provider in registry._services[ServiceType.TOOL]] == [two]
    assert "same" in registry._circuit_breakers
    assert registry.unregister_instance(two) == 1 and "same" not in registry._circuit_breakers
