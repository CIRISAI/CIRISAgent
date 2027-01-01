"""The wakeup's second and third step ask the agent to read its own state. It has to be there, and it has to be true.

Until 3.1.6 the steps named figures that were collected nowhere and shown nowhere: the collector read the service
registry in a shape no registry has, and its tests used a stand-in of that same shape. So these tests use the real
registry, and what the steps name is compared with what the agent is shown.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.adapters.api.api_runtime_control import APIRuntimeControlService
from ciris_engine.logic.context.batch_context import build_system_snapshot_with_batch, prefetch_batch_context
from ciris_engine.logic.context.system_snapshot_helpers import _collect_service_health
from ciris_engine.logic.formatters.system_snapshot import format_system_snapshot
from ciris_engine.logic.processors.states.wakeup_processor import WakeupProcessor
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.system_context import SystemSnapshot
from tests.fixtures.mocks import (
    MockResourceMonitor,
    MockRuntime,
    MockServiceRegistry,
    MockTelemetryService,
    create_telemetry_summary,
)

HEADING = "=== State of this agent, read from the running system ==="
#: What step 2 and step 3 call the figures
NAMED_BY_THE_STEPS = (
    "service_health",
    "circuit_breaker_status",
    "system_counts",
    "telemetry_summary",
    "secrets_filter_version",
    "total_secrets_stored",
    "agent_version",
    "agent_codename",
    "agent_code_hash",
    "resource_alerts",
)


class Weather:
    service_name = "weather_tools"

    def __init__(self, healthy: bool = True) -> None:
        self.is_healthy = AsyncMock(return_value=healthy)


class Navigation(Weather):
    service_name = "navigation_tools"


class Nameless:
    def __init__(self, healthy: bool = True) -> None:
        self.is_healthy = AsyncMock(return_value=healthy)


class Unasked:
    """A provider that cannot be asked how it is."""


def _registry(*tools: object) -> ServiceRegistry:
    registry = ServiceRegistry()
    for tool in tools:
        registry.register_service(ServiceType.TOOL, tool)
    return registry


def _breaker_of(registry: ServiceRegistry, tool: object):
    return next(p.circuit_breaker for p in registry._services[ServiceType.TOOL] if p.instance is tool)


def _snapshot(**figures: object) -> SystemSnapshot:
    return SystemSnapshot(**{"cognitive_state": "wakeup", "system_counts": {}, **figures})


class TestTheRealRegistryIsRead:
    @pytest.mark.asyncio
    async def test_each_provider_by_its_name(self) -> None:
        health, breakers = await _collect_service_health(_registry(Weather(), Navigation(healthy=False)))

        assert health == {"tool.weather_tools": True, "tool.navigation_tools": False}
        assert breakers == {"tool.weather_tools": "CLOSED", "tool.navigation_tools": "CLOSED"}

    @pytest.mark.asyncio
    async def test_a_provider_that_is_cut_off_is_not_healthy(self) -> None:
        """The registry no longer hands it out, so nothing can ask it; it must not drop out of the count unseen."""
        weather = Weather()
        registry = _registry(weather, Navigation())
        _breaker_of(registry, weather).force_open(reason="test")

        health, breakers = await _collect_service_health(registry)

        assert health == {"tool.weather_tools": False, "tool.navigation_tools": True}
        assert breakers == {"tool.weather_tools": "OPEN", "tool.navigation_tools": "CLOSED"}

    @pytest.mark.asyncio
    async def test_a_provider_without_a_name_goes_by_its_class_not_by_its_address(self) -> None:
        health, breakers = await _collect_service_health(_registry(Nameless()))

        assert health == {"tool.Nameless": True}
        assert breakers == {"tool.Nameless": "CLOSED"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_first", [True, False])
    async def test_two_of_one_class_the_failing_one_is_not_hidden(self, failing_first: bool) -> None:
        failing, cut_off, fine = Nameless(healthy=False), Nameless(), Nameless()
        registry = _registry(*((failing, cut_off, fine) if failing_first else (fine, cut_off, failing)))
        assert (await _collect_service_health(registry))[0] == {"tool.Nameless": False}

        _breaker_of(registry, cut_off).force_open(reason="test")
        assert (await _collect_service_health(registry))[1] == {"tool.Nameless": "OPEN"}

    @pytest.mark.asyncio
    async def test_a_provider_that_cannot_be_asked_is_not_called_healthy(self) -> None:
        health, breakers = await _collect_service_health(_registry(Unasked()))

        assert health == {}
        assert breakers == {"tool.Unasked": "CLOSED"}

    @pytest.mark.asyncio
    async def test_a_service_that_answers_at_once_is_believed(self) -> None:
        """The API's runtime control does; waiting for its answer raised, and it stood as the one failing service."""
        health, _ = await _collect_service_health(_registry(APIRuntimeControlService(Mock())))

        assert health == {"tool.APIRuntimeControlService": True}

    @pytest.mark.asyncio
    async def test_a_core_service_that_is_registered_too_counts_once(self) -> None:
        memory, weather = Weather(), Navigation()
        registry = _registry(memory, weather)

        health, _ = await _collect_service_health(registry, SimpleNamespace(memory_service=memory))

        assert health == {"memory_service": True, "tool.navigation_tools": True}
        memory.is_healthy.assert_awaited_once()


def _runtime(state: str) -> MockRuntime:
    runtime = MockRuntime(include_logging_mocks=False, include_time_service=False)
    runtime.current_shutdown_context = None
    runtime.agent_processor = SimpleNamespace(get_current_state=lambda: state)
    return runtime


async def _snapshot_in_state(state: str, registry: ServiceRegistry) -> SystemSnapshot:
    """The snapshot of a thought in this state, by the same two calls the agent makes."""
    runtime = _runtime(state)
    # No batch without the service that attests this installation
    attesting = MockServiceRegistry().get_services_by_type(ServiceType.WISE_AUTHORITY)[0]
    attesting.service_name, attesting.is_healthy = "authentication", AsyncMock(return_value=True)
    registry.register_service(ServiceType.WISE_AUTHORITY, attesting)
    batch = await prefetch_batch_context(
        resource_monitor=MockResourceMonitor(),
        telemetry_service=MockTelemetryService(),
        service_registry=registry,
        runtime=runtime,
    )
    return await build_system_snapshot_with_batch(
        task=None,
        thought=None,
        batch_data=batch,
        runtime=runtime,
        time_service=Mock(now=Mock(return_value=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc))),
    )


class TestOnlyWhileWakingUp:
    @pytest.mark.asyncio
    async def test_the_wakeup_is_shown_what_the_services_answer(self) -> None:
        text = format_system_snapshot(
            await _snapshot_in_state("wakeup", _registry(Weather(), Navigation(healthy=False)))
        )

        assert HEADING in text
        assert "not healthy: tool.navigation_tools" in text
        assert "circuit_breaker_status: all 3 CLOSED" in text
        assert "telemetry_summary: uptime 3600 s" in text

    @pytest.mark.asyncio
    async def test_at_work_no_service_is_asked_and_nothing_is_shown(self) -> None:
        weather = Weather()

        snapshot = await _snapshot_in_state("work", _registry(weather))

        weather.is_healthy.assert_not_awaited()
        assert "completed_tasks" not in snapshot.system_counts
        assert HEADING not in format_system_snapshot(snapshot)


class TestTheWordsAndTheFigures:
    def test_everything_the_steps_name_is_shown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "ciris_engine.logic.processors.states.wakeup_processor.get_identity_for_context",
            lambda: SimpleNamespace(agent_name="ally"),
        )
        steps = dict(WakeupProcessor._get_wakeup_sequence(Mock()))
        asked = steps["VALIDATE_INTEGRITY"] + steps["EVALUATE_RESILIENCE"]

        shown = format_system_snapshot(_snapshot())

        for name in NAMED_BY_THE_STEPS:
            assert name in asked, f"the steps no longer ask for {name}"
            assert f"{name}: " in shown, f"the steps ask for {name}, and the agent is not shown it"

    def test_a_healthy_start(self) -> None:
        text = format_system_snapshot(
            _snapshot(
                service_health={"memory_service": True, "tool.weather_tools": True},
                circuit_breaker_status={"tool.weather_tools": "CLOSED"},
                system_counts={"total_tasks": 5, "pending_tasks": 0, "completed_tasks": 2},
                telemetry_summary=create_telemetry_summary(),
                secrets_filter_version=1,
                total_secrets_stored=3,
                agent_version="3.1.6",
                agent_codename="Name",
                agent_code_hash="abc123",
            )
        )

        for line in (
            "service_health: all 2 healthy",
            "circuit_breaker_status: all 1 CLOSED",
            "system_counts: tasks in all 5, pending 0, completed 2",
            "telemetry_summary: uptime 3600 s, error rate 0.0 %; in the last hour 0 errors and 1000 tokens; "
            "0 service calls, 0 of them failed",
            "resource_alerts: none",
            "secrets_filter_version: 1, total_secrets_stored: 3",
            "agent_version: 3.1.6, agent_codename: Name, agent_code_hash: abc123",
        ):
            assert line in text

    def test_what_fails_is_named(self) -> None:
        text = format_system_snapshot(
            _snapshot(
                service_health={"memory_service": True, "tool.b": False, "tool.a": False},
                circuit_breaker_status={"llm.one": "OPEN", "llm.two": "CLOSED", "llm.three": "HALF_OPEN"},
                resource_alerts=["memory is nearly full"],
            )
        )

        assert "service_health: 1 of 3 healthy; not healthy: tool.a, tool.b" in text
        assert "circuit_breaker_status: 1 of 3 CLOSED; llm.one is OPEN, llm.three is HALF_OPEN" in text
        assert "resource_alerts: 1" in text

    def test_what_was_not_read_says_so_and_is_not_called_healthy(self) -> None:
        text = format_system_snapshot(_snapshot())

        assert "service_health: not read" in text
        assert "circuit_breaker_status: not read" in text
        assert "system_counts: tasks in all not read, pending not read, completed not read" in text
        assert "telemetry_summary: not read" in text
