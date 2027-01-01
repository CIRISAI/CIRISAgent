"""A tool can be used from the moment it is switched on, and not after it is switched off.

- The list of tools a request may use was read again only when a request found it more than a minute old, and that
  request still went by the old one. So the first question after switching the weather on was answered with "it is not
  one of the tools I may use here", however long ago the switch was moved.
- Switching one off left its services registered ("would unregister", said the log): it went on until the next start,
  and one that was switched on again was there twice, the stopped one counted as unhealthy.
- One that was chosen in the setup could not be switched off at all: it is not among the loaded ones, so the answer was
  "already gone", and it came back with every start.
- And an adapter named in CIRIS_ADAPTER ran twice: the start loaded it, and the step after it once more.
- One that is kept for the next start came back in the moment it was switched off.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest

from ciris_adapters.weather import WeatherAdapter
from ciris_adapters.web_search import WebSearchAdapter
from ciris_engine.logic.adapters.api.adapter import ApiPlatform
from ciris_engine.logic.infrastructure.authorization import enabled_tools
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.runtime.adapter_manager import RuntimeAdapterManager, name_of, type_of
from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph
from ciris_engine.schemas.runtime.adapter_management import AdapterConfig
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
    assert off.success, "by this name it is taken out of the settings"
    assert off.adapter_type == "weather", "by this name it is taken out of the settings"
    assert runtime.adapters == []
    assert runtime.service_registry._services[ServiceType.TOOL] == []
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
    assert not (await manager.unload_adapter("api_bootstrap")).success
    assert runtime.adapters == [api]


class _Settings:
    """The graph's part of the settings, as much of it as the start asks for."""

    def __init__(self, **values: Any) -> None:
        self.values = {key.replace("__", "."): value for key, value in values.items()}

    async def list_configs(self, prefix: str = "") -> dict:
        return {key: value for key, value in self.values.items() if key.startswith(prefix)}

    async def get_config(self, key: str) -> Any:
        return self.values.get(key)

    def register_config_listener(self, pattern: str, listener: Any) -> None:
        self.listener = listener

    async def set_config(self, key: str, value: Any, updated_by: str) -> None:
        before = self.values.pop(key, None)
        if value is not None:
            self.values[key] = value
        await self.listener(key, before, value)


async def test_it_does_not_come_back_when_its_settings_go(runtime: Any) -> None:
    """Its settings going was taken for new settings, so it was loaded anew in the moment it was switched off."""
    settings = _Settings()
    runtime.service_initializer = SimpleNamespace(config_service=settings)
    clock = SimpleNamespace(now=lambda: datetime.now(timezone.utc))
    manager = RuntimeAdapterManager(runtime, clock)  # type: ignore[arg-type]
    for ident in ("weather", "weather_2"):
        kept = AdapterConfig(adapter_type="weather", enabled=True, persist=True)
        assert (await manager.load_adapter("weather", ident, kept)).success
    assert settings.values["adapter.weather.persist"] is True

    assert (await manager.unload_adapter("weather")).success
    assert list(manager.loaded_adapters) == ["weather_2"]
    assert len(runtime.service_registry._services[ServiceType.TOOL]) == 1
    assert {key.split(".")[1] for key in settings.values} == {"weather_2"}, "and the other one's settings stay"


@pytest.mark.parametrize("kept_in_the_graph", [False, True])
async def test_one_the_start_has_loaded_is_not_loaded_again(
    manager: RuntimeAdapterManager, runtime: Any, monkeypatch: pytest.MonkeyPatch, kept_in_the_graph: bool
) -> None:
    """With CIRIS_ADAPTER=api,weather every start made two of them: the adapter had no id by which to be recognised."""
    monkeypatch.setenv("CIRIS_ADAPTER", "api,weather,navigation")
    monkeypatch.setattr("ciris_engine.logic.setup.first_run.is_first_run", lambda: False)
    runtime.adapters.append(WeatherAdapter(runtime))
    saved = {"adapter__weather__type": "weather", "adapter__weather__persist": True} if kept_in_the_graph else {}
    runtime.service_initializer = SimpleNamespace(
        config_service=_Settings(**saved), runtime_control_service=SimpleNamespace(adapter_manager=manager)
    )
    await load_saved_adapters_from_graph(runtime)
    assert list(manager.loaded_adapters) == ["navigation"], "that one the start had not loaded"


def test_the_name_an_adapter_is_enabled_by() -> None:
    from ciris_adapters.home_assistant.adapter import HomeAssistantAdapter

    def bare(kind: type) -> Any:
        return object.__new__(kind)

    assert [name_of(bare(kind)) for kind in (WeatherAdapter, WebSearchAdapter, HomeAssistantAdapter, ApiPlatform)] == [
        "weather",
        "web_search",
        "home_assistant",
        "api",
    ]
    assert name_of(SimpleNamespace()) == "simplenamespace"


def test_two_of_one_name_are_told_apart() -> None:
    registry = ServiceRegistry()
    one, two = (SimpleNamespace(service_name="same") for _ in range(2))
    for service in (one, two):
        registry.register_service(ServiceType.TOOL, service)
    assert registry.unregister_instance(one) == 1
    assert registry.unregister_instance(one) == 0
    assert [provider.instance for provider in registry._services[ServiceType.TOOL]] == [two]
    assert "same" in registry._circuit_breakers
    assert registry.unregister_instance(two) == 1
    assert "same" not in registry._circuit_breakers
