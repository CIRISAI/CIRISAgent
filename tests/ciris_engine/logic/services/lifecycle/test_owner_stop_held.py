"""The owner's emergency stop HOLDS: it persists in every layout and only the owner's signed RESUME ends it.

Eric, 2026-12-04: "It persists and the client is responsible for making the resume accessible easily". After a
verified stop the agent does not exit: its API and auth keep answering so a resume has a listener, and nothing
acts or speaks. A restart of the process comes back held. The route-level half (the signed RESUME, the audit of
the resume, the one caller of `clear_emergency_stop`) is in tests/ciris_engine/logic/adapters/api/test_emergency_hybrid.py.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from ciris_engine.logic.processors.core.main_processor import AgentProcessor
from ciris_engine.logic.services.lifecycle.shutdown import ShutdownService
from ciris_engine.logic.utils import agent_conditions, emergency_stop, owner_pause, path_resolution, shutdown_manager
from ciris_engine.schemas.runtime.agent_conditions import AgentConditionKind

OWNER = "urn:ietf:params:oauth:ckt:sha-256:" + "B" * 43


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[List[ShutdownService]]:
    monkeypatch.setattr(path_resolution, "is_android", lambda: False)
    monkeypatch.setattr(path_resolution, "is_ios", lambda: False)
    monkeypatch.setattr(emergency_stop, "_process_owned", False)
    monkeypatch.setattr(owner_pause, "owner_pause_path", lambda: tmp_path / "owner_pause.json")
    shutdown_manager.reset_global_shutdown_service()
    made: List[ShutdownService] = []
    yield made
    for service in made:
        if service._emergency_watchdog is not None:
            service._emergency_watchdog.cancel()
    shutdown_manager.reset_global_shutdown_service()


@pytest.fixture
def no_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"process exit/signal reached by the owner's stop: {args}")

    for name in ("_exit", "kill", "execv", "execvp", "abort"):
        monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(sys, "exit", forbidden)


async def _stop(made: List[ShutdownService], reason: str = "owner said stop") -> ShutdownService:
    service = ShutdownService()
    made.append(service)
    service.arm_emergency_stop(reason, hold=True, stopped_by=OWNER, grace_seconds=30)
    service.release_emergency_stop()
    assert service._emergency_task is not None
    await asyncio.wait_for(asyncio.shield(service._emergency_task), timeout=5)
    return service


def _processor() -> MagicMock:
    """The real hold/resume methods on a fake processor (the same shape test_node_ownership_gates uses)."""
    fake = MagicMock()
    fake._is_paused = False
    fake._pause_event = None
    fake.services = SimpleNamespace(audit_service=SimpleNamespace(log_event=AsyncMock()))
    for name in (
        "pause_processing",
        "resume_processing",
        "hold_for_owner_stop",
        "release_owner_stop",
        "_come_up_held_if_stopped_by_owner",
        "_come_up_paused_if_owner_paused",
    ):
        setattr(fake, name, getattr(AgentProcessor, name).__get__(fake))
    return fake


def _audited(fake: MagicMock) -> List[str]:
    return [call.args[0] for call in fake.services.audit_service.log_event.await_args_list]


# --- the stop holds, in both layouts, and exits nothing -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [False, True])
async def test_the_stop_records_holds_and_exits_nothing_in_either_layout(
    isolated: List[ShutdownService], no_exit: None, owned: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(emergency_stop, "_process_owned", owned)
    fake = _processor()
    emergency_stop.bind_hold_hook(fake.hold_for_owner_stop)
    told_runtime = Mock(__name__="runtime_request_shutdown")
    shutdown_manager.register_global_shutdown_handler(told_runtime)

    service = await _stop(isolated)

    record = emergency_stop.read_emergency_stop()
    assert record is not None and record.stopped_by == OWNER and record.reason == "owner said stop"
    assert emergency_stop.stop_standing() is True
    assert fake._is_paused is True and _audited(fake) == [emergency_stop.AUDIT_STOP]
    # Held, not shut down: the runtime is not asked to leave, so the listener stays for the resume.
    told_runtime.assert_not_called()
    assert service.is_force_shutdown() is False and shutdown_manager.is_global_shutdown_requested() is False
    assert service.emergency_stop_initiated_at() is None  # disarmed: a stop after a later resume runs again


@pytest.mark.asyncio
async def test_a_repeat_stop_keeps_the_first_record(isolated: List[ShutdownService], no_exit: None) -> None:
    first = await _stop(isolated, "first")
    stood = emergency_stop.read_emergency_stop()
    assert stood is not None
    again = first.arm_emergency_stop("second", hold=True, stopped_by="someone-else")
    assert again == stood.stopped_at and first._emergency_task is not None and first._emergency_task.done()
    assert emergency_stop.read_emergency_stop() == stood


@pytest.mark.asyncio
async def test_a_stop_whose_record_cannot_be_written_still_holds_this_process(
    isolated: List[ShutdownService], no_exit: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("x", encoding="utf-8")
    monkeypatch.setattr(emergency_stop, "emergency_stop_path", lambda: blocked / "emergency_stop.json")
    await _stop(isolated)
    assert emergency_stop.stop_standing() is True
    assert (await agent_conditions.current_conditions()).conditions[0].kind is AgentConditionKind.STOPPED_BY_OWNER


@pytest.mark.asyncio
async def test_a_hold_step_that_hangs_does_not_undo_the_stop(isolated: List[ShutdownService], no_exit: None) -> None:
    async def hangs() -> None:
        await asyncio.sleep(3600)

    emergency_stop.bind_hold_hook(hangs)
    service = ShutdownService()
    isolated.append(service)
    service.arm_emergency_stop("stuck", timeout_seconds=0, hold=True, stopped_by=OWNER, grace_seconds=0)
    await asyncio.sleep(0.05)
    assert service._emergency_task is not None
    await asyncio.wait_for(asyncio.shield(service._emergency_task), timeout=5)
    assert emergency_stop.stop_standing() is True


# --- a restart comes back held ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_process_restart_comes_up_held_before_anything_is_dispatched(isolated: List[ShutdownService]) -> None:
    await _stop(isolated)
    # A new process: nothing in memory, only the record on disk.
    emergency_stop._hold_hooks.clear()
    emergency_stop._unrecorded_stop = None
    restarted = _processor()

    await restarted._come_up_paused_if_owner_paused()  # the first thing start_processing does

    assert restarted._is_paused is True
    assert _audited(restarted) == [emergency_stop.AUDIT_STOP_HELD_ACROSS_START]
    assert emergency_stop.hold_hooks()  # and a later stop will find this processor


def test_the_runtime_no_longer_refuses_to_start_while_stopped() -> None:
    """Held, not refused: a runtime that will not initialize has no listener for the owner's resume."""
    import inspect

    from ciris_engine.logic.runtime import ciris_runtime

    assert "refuse_start_if_emergency_stopped" not in inspect.getsource(ciris_runtime)
    assert not hasattr(emergency_stop, "refuse_start_if_emergency_stopped")


def test_the_processor_reads_the_stop_before_the_ownership_hold_and_wakeup() -> None:
    import inspect

    source = inspect.getsource(AgentProcessor.start_processing)
    assert (
        source.index("_come_up_paused_if_owner_paused")
        < source.index("hold_until_node_owned")
        < source.index("wakeup_processor.process")
    )
    assert "_come_up_held_if_stopped_by_owner" in inspect.getsource(AgentProcessor._come_up_paused_if_owner_paused)


# --- nothing but the owner's RESUME releases it ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pause_resume_does_not_lift_the_stop(isolated: List[ShutdownService]) -> None:
    fake = _processor()
    emergency_stop.bind_hold_hook(fake.hold_for_owner_stop)
    await _stop(isolated)
    assert await fake.resume_processing() is False and fake._is_paused is True
    assert emergency_stop.stop_standing() is True


@pytest.mark.asyncio
async def test_the_control_service_names_the_condition_when_it_refuses_a_resume(isolated: List[ShutdownService]) -> None:
    import inspect

    from ciris_engine.logic.services.runtime.control_service import service as control

    await _stop(isolated)
    source = inspect.getsource(control.RuntimeControlService.resume_processing)
    assert source.index("emergency_stop.stop_standing()") < source.index("agent_processor.resume_processing()")
    assert "AgentConditionKind.STOPPED_BY_OWNER.value" in source


@pytest.mark.asyncio
async def test_after_the_record_is_cleared_the_processor_resumes_in_place(isolated: List[ShutdownService]) -> None:
    fake = _processor()
    emergency_stop.bind_hold_hook(fake.hold_for_owner_stop)
    await _stop(isolated)
    assert emergency_stop.clear_emergency_stop() is True  # what the verified RESUME command does
    assert await fake.release_owner_stop() is True and fake._is_paused is False


@pytest.mark.asyncio
async def test_stop_over_a_pause_leaves_the_pause_standing_after_the_resume(isolated: List[ShutdownService]) -> None:
    """Pause, then stop, then RESUME: the stop is gone, the owner's pause still holds, and both were listed."""
    paused_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    owner_pause.write_owner_pause(owner_pause.OwnerPauseRecord(paused_by="user-7", paused_at=paused_at, reason="lunch"))
    fake = _processor()
    await fake._come_up_paused_if_owner_paused()
    await _stop(isolated)

    both = await agent_conditions.current_conditions()
    kinds = [c.kind for c in both.conditions]
    assert kinds[:2] == [AgentConditionKind.STOPPED_BY_OWNER, AgentConditionKind.PAUSED]

    emergency_stop.clear_emergency_stop()
    assert await fake.release_owner_stop() is False and fake._is_paused is True
    after = await agent_conditions.current_conditions()
    assert AgentConditionKind.STOPPED_BY_OWNER not in [c.kind for c in after.conditions]
    assert AgentConditionKind.PAUSED in [c.kind for c in after.conditions]
    assert after.revision > both.revision


def test_no_timer_restart_or_agent_path_clears_the_record() -> None:
    """The processor, the shutdown service, the scheduler and the runtime never remove the record."""
    import inspect

    from ciris_engine.logic.processors.core import main_processor
    from ciris_engine.logic.runtime import ciris_runtime, ciris_runtime_helpers
    from ciris_engine.logic.services.lifecycle.scheduler import service as scheduler
    from ciris_engine.logic.services.lifecycle.shutdown import service as shutdown

    for module in (main_processor, ciris_runtime, ciris_runtime_helpers, scheduler, shutdown, agent_conditions):
        assert "clear_emergency_stop" not in inspect.getsource(module), module.__name__


# --- the gates ---------------------------------------------------------------------------------------------------


def test_the_dispatcher_refuses_every_act_while_stopped_with_the_condition_id() -> None:
    import inspect

    from ciris_engine.logic.infrastructure.handlers import action_dispatcher

    assert action_dispatcher.OWNER_STOP_REFUSAL == "stopped_by_owner"
    source = inspect.getsource(action_dispatcher.ActionDispatcher)
    gate = source.index("emergency_stop.stop_standing()")
    # After the accord halt's gate (a halted agent answers with its halt), before the handler runs.
    assert source.index("read_halt_latch(fresh=True)") < gate < source.index("node_owned(fresh=True)")
    assert "exempt_act_for" not in source[gate : source.index("node_owned(fresh=True)")]  # no act is exempt


@pytest.mark.asyncio
async def test_the_scheduler_fires_nothing_while_stopped(isolated: List[ShutdownService]) -> None:
    from ciris_engine.logic.services.lifecycle.scheduler.service import TaskSchedulerService

    scheduler = MagicMock()
    scheduler._get_due_tasks = Mock(return_value=[])
    await _stop(isolated)
    await TaskSchedulerService._run_scheduled_task(scheduler)
    scheduler._get_due_tasks.assert_not_called()
    emergency_stop.clear_emergency_stop()
    await TaskSchedulerService._run_scheduled_task(scheduler)
    scheduler._get_due_tasks.assert_called_once()


def _api() -> Any:
    from fastapi import FastAPI

    from ciris_engine.logic.adapters.api.middleware.held_allowlist import held_allowlist

    app = FastAPI()
    app.middleware("http")(held_allowlist)
    for path in (
        "/v1/agent/interact",
        "/v1/agent/conditions",
        "/v1/system/health",
        "/v1/auth/login",
        "/v1/memory/store",
        "/v1/emergency/resume",
        "/emergency/shutdown",
        "/v1/system/runtime/resume",
        "/v1/setup/status",
    ):
        app.add_api_route(path, lambda: {"served": True}, methods=["GET", "POST"])
    return app


async def _status(app: Any, method: str, path: str) -> Any:
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:
        return await client.request(method, path)


@pytest.mark.asyncio
async def test_the_held_api_serves_only_the_allowlist_and_refuses_the_rest_with_the_kind(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.adapters.api.middleware import held_allowlist as held

    async def _signed_in(request: Any) -> None:
        return None

    monkeypatch.setattr(held, "_refusal_without_session", _signed_in)
    app = _api()
    assert (await _status(app, "POST", "/v1/agent/interact")).status_code == 200  # not stopped: nothing is refused

    await _stop(isolated)
    record = emergency_stop.read_emergency_stop()
    assert record is not None
    for method, path in (
        ("GET", "/v1/agent/conditions"),
        ("GET", "/v1/system/health"),
        ("POST", "/v1/auth/login"),
        ("GET", "/v1/setup/status"),  # the client's first read, before any session
        ("POST", "/v1/emergency/resume"),
        ("POST", "/emergency/shutdown"),
    ):
        assert (await _status(app, method, path)).status_code == 200, path
    for method, path in (
        ("POST", "/v1/agent/interact"),
        ("POST", "/v1/memory/store"),
        ("POST", "/v1/system/runtime/resume"),
    ):
        refused = await _status(app, method, path)
        assert refused.status_code == 423, path
        detail = refused.json()["detail"]
        assert detail["kind"] == "stopped_by_owner" and detail["message"]
        assert datetime.fromisoformat(detail["since"].replace("Z", "+00:00")) == record.stopped_at

    emergency_stop.clear_emergency_stop()
    assert (await _status(app, "POST", "/v1/agent/interact")).status_code == 200


@pytest.mark.asyncio
async def test_a_caller_without_a_session_is_not_told_the_agent_is_stopped(isolated: List[ShutdownService]) -> None:
    """CC 7.5.5, CC's ruling 2026-12-04: no route answers "is it stopped" without a session."""
    from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService

    app = _api()
    app.state.auth_service = APIAuthService()  # a real auth layer, and a caller who sends no token
    await _stop(isolated)
    for path in ("/v1/agent/interact", "/v1/memory/store"):
        refused = await _status(app, "POST", path)
        assert refused.status_code == 401, path
        assert "stopped" not in refused.text and "since" not in refused.text
    emergency_stop.clear_emergency_stop()


@pytest.mark.asyncio
async def test_a_stop_cannot_be_detected_from_paths_that_answer_without_a_session(
    isolated: List[ShutdownService],
) -> None:
    """A path that is no route, a wrong method, and the sessionless setup read answer exactly as when not stopped."""
    from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService

    app = _api()
    app.state.auth_service = APIAuthService()
    probes = (("GET", "/v1/anything/not/named"), ("DELETE", "/v1/agent/interact"), ("GET", "/v1/setup/status"))
    before = [(await _status(app, method, path)).status_code for method, path in probes]
    assert before == [404, 405, 200]
    await _stop(isolated)
    after = [(await _status(app, method, path)).status_code for method, path in probes]
    emergency_stop.clear_emergency_stop()
    assert after == before


@pytest.mark.asyncio
async def test_the_node_proxy_catch_all_does_not_tell_a_sessionless_caller_of_the_stop(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real app mounts the node-proxy catch-all last, so every unknown `/v1` path matches a route. Without a
    session it answers what it answers on any day (here 404: no node behind it), not the gate's 401 (end-to-end on
    server 0.6 candidate 8908905d: 404 before the stop, 401 while stopped). A signed-in caller is still held."""
    from ciris_engine.logic.adapters.api.middleware import held_allowlist as held
    from ciris_engine.logic.adapters.api.routes import node_proxy
    from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService

    app = _api()
    app.include_router(node_proxy.router, prefix="/v1")
    app.state.auth_service = APIAuthService()
    path = "/v1/no/such/route"
    before = (await _status(app, "GET", path)).status_code
    assert before == 404
    await _stop(isolated)
    try:
        assert (await _status(app, "GET", path)).status_code == before
        # an agent route is still refused without a session, as on any day
        assert (await _status(app, "POST", "/v1/agent/interact")).status_code == 401

        async def _signed_in(request: Any) -> None:
            return None

        monkeypatch.setattr(held, "_refusal_without_session", _signed_in)
        assert (await _status(app, "GET", path)).status_code == 423
    finally:
        emergency_stop.clear_emergency_stop()


@pytest.mark.asyncio
async def test_no_new_stream_connection_while_stopped(isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch) -> None:
    """The HTTP allowlist does not see a WebSocket: the stream route refuses by itself, after authentication."""
    from ciris_engine.logic.adapters.api.routes import agent as agent_routes
    from ciris_engine.schemas.api.auth import UserRole

    class Socket:
        def __init__(self) -> None:
            self.closed: List[Any] = []
            self.accepted = False

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed.append((code, reason))

        async def accept(self) -> None:
            self.accepted = True
            raise RuntimeError("accepted")  # nothing after the accept is under test

    async def signed_in(websocket: Any, api_key: str) -> Any:
        return SimpleNamespace(role=UserRole.OBSERVER)

    monkeypatch.setattr(agent_routes, "_validate_websocket_authorization", lambda websocket: "key")
    monkeypatch.setattr(agent_routes, "_authenticate_websocket_user", signed_in)

    open_socket = Socket()
    with pytest.raises(RuntimeError, match="accepted"):
        await agent_routes.websocket_stream(open_socket)  # type: ignore[arg-type]  # not stopped: it is accepted

    await _stop(isolated)
    held_socket = Socket()
    await agent_routes.websocket_stream(held_socket)  # type: ignore[arg-type]
    emergency_stop.clear_emergency_stop()
    assert held_socket.accepted is False and held_socket.closed == [(1008, "stopped_by_owner")]

    # A caller who does not authenticate is closed as on any day and is told nothing of the stop.
    monkeypatch.setattr(agent_routes, "_validate_websocket_authorization", lambda websocket: None)
    await _stop(isolated)
    anonymous = Socket()
    await agent_routes.websocket_stream(anonymous)  # type: ignore[arg-type]
    emergency_stop.clear_emergency_stop()
    assert anonymous.closed == [(1008, "Missing or invalid authorization header")]


def test_the_help_channel_slot_is_named_and_empty() -> None:
    """CC 3.4: the help and report channel survives an emergency stop. The agent serves none today; the slot is
    where its routes go when they exist, and nothing model-mediated belongs on the list."""
    from ciris_engine.logic.adapters.api.middleware import held_allowlist

    assert held_allowlist.HELP_CHANNEL_PREFIXES == ()
    for reasoning in ("/v1/agent/interact", "/v1/agent/message", "/v1/tools/execute", "/v1/wa/guidance"):
        assert held_allowlist.served_while_stopped(reasoning) is False
    assert held_allowlist.served_while_stopped("/index.html") is True  # the client's own static files


def test_the_allowlist_is_registered_before_any_route_in_the_real_app() -> None:
    import inspect

    from ciris_engine.logic.adapters.api import app as api_app

    source = inspect.getsource(api_app.create_app)
    assert source.index('app.middleware("http")(held_allowlist)') < source.index("app.include_router(")
    # And the emergency routes answer under /v1 ahead of the catch-all proxy to the node.
    assert source.index('app.include_router(emergency.router, prefix="/v1")') < source.index(
        'app.include_router(node_proxy.router, prefix="/v1")'
    )


# --- the conditions read -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_first_read_after_a_restart_while_held_already_says_stopped(isolated: List[ShutdownService]) -> None:
    """No window where the agent looks healthy: the read is the record on disk, not something the processor sets."""
    await _stop(isolated)
    before = await agent_conditions.current_conditions()
    # A new process: no hooks, no processor, nothing started. Only the files.
    emergency_stop._hold_hooks.clear()
    agent_conditions._first_seen.clear()

    first = await agent_conditions.current_conditions()

    stopped = first.conditions[0]
    assert stopped.kind is AgentConditionKind.STOPPED_BY_OWNER and stopped.by == OWNER
    assert stopped.reason == "owner said stop" and stopped.since.tzinfo is not None
    assert first.revision >= before.revision


@pytest.mark.asyncio
async def test_the_revision_only_grows_and_only_when_the_list_changes(isolated: List[ShutdownService]) -> None:
    quiet = await agent_conditions.current_conditions()
    assert (await agent_conditions.current_conditions()).revision == quiet.revision
    await _stop(isolated)
    stopped = await agent_conditions.current_conditions()
    assert stopped.revision == quiet.revision + 1
    assert (await agent_conditions.current_conditions()).revision == stopped.revision
    emergency_stop.clear_emergency_stop()
    resumed = await agent_conditions.current_conditions()
    assert resumed.revision == stopped.revision + 1  # back to the first list, and still a higher number
    agent_conditions._revision_path().write_text("{broken", encoding="utf-8")
    assert (await agent_conditions.current_conditions()).revision > resumed.revision


def test_the_conditions_route_is_under_a_prefix_the_fold_already_forwards() -> None:
    from ciris_engine.logic.adapters.api.routes import agent
    from ciris_engine.logic.runtime import brain_adapter

    assert "/v1/agent" in brain_adapter._BRAIN_PREFIXES and "/v1/emergency" in brain_adapter._BRAIN_PREFIXES
    assert any(getattr(r, "path", "") == "/agent/conditions" for r in agent.router.routes)


@pytest.mark.asyncio
async def test_conditions_name_the_agent_and_tell_only_the_owner_who_and_why(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    """CC 7.5.5: any signed-in party may be told the agent is stopped by its owner; who and why are the owner's."""
    from types import SimpleNamespace

    from ciris_engine.logic.adapters.api.routes import agent as agent_routes
    from ciris_engine.logic.utils import agent_conditions

    monkeypatch.setattr(agent_conditions, "_agent_key_reference", lambda: "urn:ietf:params:oauth:ckt:sha-256:AGENT")
    await _stop(isolated)

    async def _owner(user_id: str) -> bool:
        return user_id == "wa-owner"

    monkeypatch.setattr(agent_routes, "_is_node_owner", _owner)
    seen_by_owner = await agent_routes.get_conditions(SimpleNamespace(user_id="wa-owner"))
    seen_by_other = await agent_routes.get_conditions(SimpleNamespace(user_id="wa-someone"))
    for answer in (seen_by_owner, seen_by_other):
        assert answer.agent == "urn:ietf:params:oauth:ckt:sha-256:AGENT"
        assert [c.kind.value for c in answer.conditions][0] == "stopped_by_owner"
    assert seen_by_owner.conditions[0].by and seen_by_owner.conditions[0].since
    assert seen_by_other.conditions[0].by is None and seen_by_other.conditions[0].reason is None
    assert seen_by_other.conditions[0].since == seen_by_owner.conditions[0].since
    emergency_stop.clear_emergency_stop()
