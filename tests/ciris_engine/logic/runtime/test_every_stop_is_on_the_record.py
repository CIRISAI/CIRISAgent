"""Every stop CIRIS carries out itself leaves one entry in the audit trail: why, and what the agent said to it.

A request over the API had one, and so had the agent's objection. Its agreement had none, nor had a stop by a signal, by
the app on this device, for an upgrade or after an error (CC 7.5.5, plain rules 2g and 5a).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.runtime import ciris_runtime_helpers as helpers
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
from ciris_engine.logic.runtime.shutdown_continuity import record_the_stop
from ciris_engine.schemas.processors.results import ShutdownResult

THE_OTHER_STEPS = (
    "prepare_shutdown_maintenance_tasks",
    "execute_final_maintenance_tasks",
    "preserve_critical_system_state",
    "handle_agent_processor_shutdown",
    "halt_agent_processor",
    "handle_adapter_shutdown_cleanup",
    "execute_service_shutdown_sequence",
    "finalize_shutdown_logging",
    "cleanup_runtime_resources",
)


def _runtime(action: Optional[str] = None, reason: Optional[str] = "Signal SIGTERM") -> Any:
    said = ShutdownResult(status="completed", action=action, duration_seconds=0.0) if action else None
    return SimpleNamespace(
        audit_service=Mock(log_event=AsyncMock()),
        agent_processor=SimpleNamespace(shutdown_processor=SimpleNamespace(shutdown_result=said)),
        _shutdown_reason=reason,
        _shutdown_manager=Mock(get_shutdown_reason=Mock(return_value="Upgrade: 3.1.4 is installed")),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action, outcome, severity",
    [
        ("shutdown_accepted", "accepted", "info"),
        ("shutdown_rejected", "rejected", "warning"),
        ("shutdown_negotiation_timeout", "no_response", "warning"),
        ("instant_shutdown", "not_required", "info"),
        ("accord_invocation_shutdown", "accord_invocation", "info"),
        (None, "manual", "info"),
    ],
)
async def test_the_entry_says_why_and_what_the_agent_said(action: Optional[str], outcome: str, severity: str) -> None:
    runtime = _runtime(action)
    await record_the_stop(runtime)
    runtime.audit_service.log_event.assert_awaited_once()
    kind, entry = runtime.audit_service.log_event.await_args.args
    assert kind == "system_shutdown"
    assert (entry.outcome, entry.severity, entry.reason) == (outcome, severity, "Signal SIGTERM")
    assert entry.metadata == {"emergency": False}


@pytest.mark.asyncio
async def test_a_reason_only_the_process_knows_is_taken_from_there() -> None:
    runtime = _runtime("shutdown_accepted", reason=None)
    await record_the_stop(runtime)
    assert runtime.audit_service.log_event.await_args.args[1].reason == "Upgrade: 3.1.4 is installed"


@pytest.mark.asyncio
async def test_what_can_not_be_recorded_does_not_keep_the_agent_from_stopping(caplog: pytest.LogCaptureFixture) -> None:
    runtime = _runtime("shutdown_accepted")
    runtime.audit_service.log_event.side_effect = OSError("the disk is full")
    await record_the_stop(runtime)
    runtime.audit_service = None
    await record_the_stop(runtime)
    assert "the disk is full" in caplog.text and "No audit service" in caplog.text


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The real order of the stop, each other step only noting that it came."""
    came: List[str] = []

    def noting(name: str) -> Any:
        async def step(*_args: Any, **_kwargs: Any) -> None:
            came.append(name)

        return step

    for name in THE_OTHER_STEPS:
        monkeypatch.setattr(helpers, name, noting(name))
    monkeypatch.setattr(helpers, "validate_shutdown_completion", lambda _runtime: came.append("done"))
    return came


def _stopping(runtime: Any, came: List[str], emergency: bool) -> Any:
    async def entry(kind: str, _data: Any) -> None:
        came.append(kind)

    runtime.audit_service.log_event = AsyncMock(side_effect=entry)
    runtime._shutdown_manager.is_force_shutdown = Mock(return_value=emergency)
    runtime._shutdown_complete = False
    runtime._shutdown_event = asyncio.Event()
    runtime._ensure_shutdown_event = lambda: None
    runtime.service_registry = None
    runtime._release_substrate = AsyncMock()
    return runtime


@pytest.mark.asyncio
async def test_a_stop_is_recorded_after_the_answer_and_before_the_services_go(order: List[str]) -> None:
    runtime = _stopping(_runtime("shutdown_accepted"), order, emergency=False)
    await CIRISRuntime.shutdown(runtime)
    assert order.count("system_shutdown") == 1
    at = order.index("system_shutdown")
    assert order.index("handle_agent_processor_shutdown") < at < order.index("handle_adapter_shutdown_cleanup")
    assert order[-1] == "done"


@pytest.mark.asyncio
async def test_an_emergency_stop_is_recorded_as_one_that_asked_nobody(order: List[str]) -> None:
    runtime = _stopping(_runtime("shutdown_accepted", reason="the app asked the node to stop"), order, emergency=True)
    await CIRISRuntime.shutdown(runtime)
    entry = runtime.audit_service.log_event.await_args.args[1]
    assert (entry.outcome, entry.severity, entry.metadata) == ("not_asked", "warning", {"emergency": True})
    assert order.index("halt_agent_processor") < order.index("system_shutdown")
    assert order.index("system_shutdown") < order.index("execute_service_shutdown_sequence")


@pytest.mark.asyncio
async def test_an_emergency_stop_does_not_wait_for_the_record(
    order: List[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helpers, "EMERGENCY_AUDIT_SECONDS", 0.05)
    runtime = _stopping(_runtime(), order, emergency=True)
    runtime.audit_service.log_event = AsyncMock(side_effect=lambda *_: asyncio.sleep(60))
    await asyncio.wait_for(CIRISRuntime.shutdown(runtime), 10)
    assert order[-1] == "done"
