"""An emergency stop answers first, stops the runtime under a bound, and never ends a process it does not own.

Eric, 2026-12-04: "answer 200 with the verified status first, then stop the agent's runtime and leave the
process to its host". On Android and iOS the interpreter IS the app's process; exiting or signalling it kills
the app. The route-side half (the 200 goes out before the stop begins) is in
tests/ciris_engine/logic/adapters/api/test_emergency_hybrid.py.
"""

import asyncio
import os
import sys
import time
from types import SimpleNamespace
from typing import Any, Iterator, List
from unittest.mock import MagicMock, Mock

import pytest

from ciris_engine.logic.runtime import ciris_runtime_helpers as helpers
from ciris_engine.logic.services.lifecycle.shutdown import ShutdownService
from ciris_engine.logic.utils import emergency_stop, path_resolution, shutdown_manager


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[List[ShutdownService]]:
    """A scratch home, an unowned process, a fresh process-wide service, and no watchdog left running."""
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.setattr(path_resolution, "is_android", lambda: False)
    monkeypatch.setattr(path_resolution, "is_ios", lambda: False)
    monkeypatch.setattr(path_resolution, "is_managed", lambda: False)
    monkeypatch.setattr(emergency_stop, "_process_owned", False)
    shutdown_manager.reset_global_shutdown_service()
    made: List[ShutdownService] = []
    yield made
    for service in made:
        if service._emergency_watchdog is not None:
            service._emergency_watchdog.cancel()
    shutdown_manager.reset_global_shutdown_service()


@pytest.fixture
def no_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every way of ending or signalling the process raises: an embedded stop must reach none of them."""

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"process exit/signal reached in an embedded stop: {args}")

    for name in ("_exit", "kill", "execv", "execvp", "abort"):
        monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(sys, "exit", forbidden)


def _service(made: List[ShutdownService]) -> ShutdownService:
    service = ShutdownService()
    made.append(service)
    return service


async def _finished(service: ShutdownService, within: float = 5.0) -> None:
    assert service._emergency_task is not None
    await asyncio.wait_for(asyncio.shield(service._emergency_task), timeout=within)


# --- who owns the process -------------------------------------------------------------------------------------


def test_a_process_is_the_hosts_unless_our_entry_point_said_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    assert emergency_stop.process_is_owned() is False
    emergency_stop.mark_process_owned()
    assert emergency_stop.process_is_owned() is True
    monkeypatch.setattr(path_resolution, "is_android", lambda: True)
    assert emergency_stop.process_is_owned() is False  # a phone app's process is never ours, marker or not
    monkeypatch.setattr(path_resolution, "is_android", lambda: False)
    monkeypatch.setattr(path_resolution, "is_ios", lambda: True)
    assert emergency_stop.process_is_owned() is False


def test_main_py_is_the_only_place_that_marks_the_process_owned() -> None:
    import pathlib
    import subprocess

    root = pathlib.Path(__file__).resolve().parents[5]
    hits = subprocess.run(
        ["git", "grep", "--untracked", "-l", "-E", r"^\s+mark_process_owned\(\)", "--", "*.py", ":!tests"],
        cwd=root,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert hits == ["main.py"]  # the calls; the phone entry points (mobile_main, ios_main, kmp_main) make none


# --- embedded: never exit, never signal -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embedded_full_stop_returns_and_reaches_no_exit(isolated: List[ShutdownService], no_exit: None) -> None:
    service = _service(isolated)
    await service.start()
    told_runtime = Mock(__name__="runtime_request_shutdown")
    shutdown_manager.register_global_shutdown_handler(told_runtime)

    await service.emergency_shutdown("WA said stop", timeout_seconds=1)  # returns: no SystemExit
    await _finished(service)

    assert service.is_force_shutdown() is True
    # The runtime loop and the shutdown processor read the PROCESS-WIDE service, not this instance.
    assert shutdown_manager.is_global_shutdown_requested() is True
    assert shutdown_manager.get_shutdown_manager().is_force_shutdown() is True
    told_runtime.assert_called_once()
    assert emergency_stop.read_emergency_stop() is None  # a full stop is not the owner's stop: nothing is held

    service._emergency_overrun()  # the overrun in an embedded process logs and does nothing else


@pytest.mark.asyncio
async def test_owned_stop_writes_no_record_and_kills_only_its_own_pid_on_overrun(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    emergency_stop.mark_process_owned()
    service = _service(isolated)
    killed = Mock()
    monkeypatch.setattr(service, "_send_kill_signal", killed)

    await service.emergency_shutdown("owned stop", timeout_seconds=1)  # the graceful stop: no exit from in here
    await _finished(service)
    assert emergency_stop.read_emergency_stop() is None
    killed.assert_not_called()  # nothing is killed while the graceful stop is inside its bound

    service._emergency_overrun()
    killed.assert_called_once()
    assert killed.call_args.args[0] == os.getpid()


@pytest.mark.asyncio
async def test_the_overrun_watchdog_is_a_thread_so_a_blocked_loop_cannot_hold_it(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    emergency_stop.mark_process_owned()
    service = _service(isolated)
    killed = Mock()
    monkeypatch.setattr(service, "_send_kill_signal", killed)
    service._emergency_overrun_seconds = 0.2
    await service.emergency_shutdown("blocked loop", timeout_seconds=1)
    time.sleep(0.6)  # the loop is blocked right here; the timer thread fires anyway
    killed.assert_called_once()
    await _finished(service)


# --- an emergency: bounded, not blockable ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stuck_handler_does_not_hold_the_stop(isolated: List[ShutdownService], no_exit: None) -> None:
    service = _service(isolated)
    released = False

    async def stuck() -> None:
        # Ignores cancellation (wait_for would wait on it), but only for STUCK_SECONDS: see _stubborn.
        deadline = time.monotonic() + STUCK_SECONDS
        while time.monotonic() < deadline:
            try:
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                if released:
                    raise

    service._register_async_shutdown_handler(stuck)
    started = time.monotonic()
    try:
        await service.emergency_shutdown("stuck handler", timeout_seconds=1)
        await _finished(service, within=3.0)
        assert time.monotonic() - started < 3.0
        assert service.is_force_shutdown() is True
    finally:
        # The stop did not wait on the handler; the test's event loop must not either. Its teardown cancels every
        # task left behind, and a handler that ignored that cancel hung the worker (release build 47736349278).
        released = True


class _FakeRuntime(SimpleNamespace):
    def _ensure_shutdown_event(self) -> None:
        if self._shutdown_event is None:
            self._shutdown_event = asyncio.Event()

    async def _release_substrate(self) -> None:
        self.steps.append("substrate")


def _runtime(processing_task: Any = None, adapters: Any = ()) -> _FakeRuntime:
    return _FakeRuntime(
        steps=[],
        _shutdown_event=None,
        _shutdown_complete=False,
        _shutdown_manager=shutdown_manager.get_shutdown_manager(),
        agent_processor=SimpleNamespace(_stop_event=asyncio.Event(), _processing_task=processing_task),
        bus_manager=None,
        adapters=list(adapters),
        service_registry=None,
    )


#: Set once a test's assertions are done (by the autouse fixture below): from then on the deliberately stuck
#: coroutines let a cancel through, so the event loop's teardown, which cancels every leftover task and waits on
#: it, can end. Without it the xdist worker hung until the shard's watchdog (release build 47736349278).
_STUCK_RELEASED = [False]


@pytest.fixture(autouse=True)
def _release_stuck_tasks_after_each_test() -> Any:
    _STUCK_RELEASED[0] = False
    yield
    _STUCK_RELEASED[0] = True


async def _release_stuck() -> None:
    """End every _never_returns task this test left, INSIDE the test: the loop's own teardown runs before any
    sync fixture's, so releasing there was too late (shard 3 still hung, release build 47743697205)."""
    _STUCK_RELEASED[0] = True
    me = asyncio.current_task()
    left = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
    for t in left:
        t.cancel()
    if left:
        await asyncio.wait(left, timeout=2.0)


#: How long a deliberately stuck coroutine ignores cancellation. Far past every stop bound these tests assert
#: (3-5 s), and short enough that a task the code under test abandoned ends on its own: the event loop's teardown
#: cancels every leftover task and WAITS for it, which hung whole xdist workers (release builds 47736349278,
#: 47743697205) when the helper ignored cancellation forever.
STUCK_SECONDS = 15.0


async def _stubborn() -> None:
    """Ignores cancellation (as a stuck handler, thought or adapter would) until STUCK_SECONDS, then ends."""
    deadline = time.monotonic() + STUCK_SECONDS
    while time.monotonic() < deadline:
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            if _STUCK_RELEASED[0]:
                raise


async def _never_returns() -> None:
    await _stubborn()


@pytest.mark.asyncio
async def test_a_stuck_thought_and_a_stuck_adapter_still_end_in_a_stopped_runtime(
    isolated: List[ShutdownService], no_exit: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "EMERGENCY_PROCESSOR_STOP_SECONDS",
        "EMERGENCY_ADAPTER_STOP_SECONDS",
        "EMERGENCY_SERVICE_STOP_SECONDS",
        "EMERGENCY_HANDLER_SECONDS",
    ):
        monkeypatch.setattr(helpers, name, 0.2)
    thought = asyncio.ensure_future(_never_returns())
    runtime = _runtime(processing_task=thought, adapters=[SimpleNamespace(stop=_never_returns)])
    negotiated = Mock()
    monkeypatch.setattr(helpers, "handle_agent_processor_shutdown", negotiated)
    monkeypatch.setattr(helpers, "execute_final_maintenance_tasks", negotiated)

    started = time.monotonic()
    try:
        await helpers.execute_emergency_stop_sequence(runtime)

        assert time.monotonic() - started < 5.0
        assert runtime._shutdown_complete is True and runtime._shutdown_event.is_set()
        assert runtime.agent_processor._stop_event.is_set() and "substrate" in runtime.steps
        negotiated.assert_not_called()  # no SHUTDOWN negotiation, no consolidation
    finally:
        await _release_stuck()


@pytest.mark.asyncio
async def test_runtime_shutdown_takes_the_emergency_path_only_for_an_emergency(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

    assert helpers.is_emergency_stop(SimpleNamespace(_shutdown_manager=MagicMock())) is False  # a Mock is not "yes"
    runtime = _runtime()
    assert helpers.is_emergency_stop(runtime) is False

    service = _service(isolated)
    await service.emergency_shutdown("go", timeout_seconds=1)
    await _finished(service)
    assert helpers.is_emergency_stop(runtime) is True
    ran = []

    async def sequence(rt: Any) -> None:
        ran.append(rt)

    monkeypatch.setattr(helpers, "execute_emergency_stop_sequence", sequence)
    await CIRISRuntime.shutdown(runtime)  # type: ignore[arg-type]
    assert ran == [runtime]


@pytest.mark.asyncio
async def test_the_run_loop_does_not_wait_on_the_agent_in_an_emergency(
    isolated: List[ShutdownService], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helpers, "EMERGENCY_PROCESSOR_STOP_SECONDS", 0.2)
    monkeypatch.setattr(helpers, "EMERGENCY_HANDLER_SECONDS", 0.2)
    service = _service(isolated)
    await service.emergency_shutdown("go", timeout_seconds=1)
    await _finished(service)
    negotiating = asyncio.ensure_future(_never_returns())
    negotiating.set_name("AgentProcessorTask")
    runtime = _runtime()
    try:
        await asyncio.wait_for(helpers.finalize_runtime_execution(runtime, {negotiating}), timeout=3.0)
    finally:
        await _release_stuck()


# --- a repeat command -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_repeat_command_is_answered_and_not_run_twice(isolated: List[ShutdownService], no_exit: None) -> None:
    service = _service(isolated)
    ran = Mock(__name__="handler")
    service.register_shutdown_handler(ran)

    first = service.arm_emergency_stop("first", grace_seconds=30)
    second = service.arm_emergency_stop("second", grace_seconds=30)
    assert second == first == service.emergency_stop_initiated_at()
    assert service._emergency_started is False  # armed: nothing has begun
    service.release_emergency_stop()
    task = service._emergency_task
    service.release_emergency_stop()
    await service.emergency_shutdown("third")
    assert service._emergency_task is task
    await _finished(service)
    ran.assert_called_once()
    assert service._shutdown_emergency_total == 1


@pytest.mark.asyncio
async def test_an_armed_stop_starts_by_itself_when_nobody_releases_it(isolated: List[ShutdownService], no_exit: None) -> None:
    """The request was cancelled, or the answer was never sent: the stop is not lost with it."""
    service = _service(isolated)
    service.arm_emergency_stop("orphaned", grace_seconds=0.05)
    assert service._emergency_started is False
    await asyncio.sleep(0.2)
    await _finished(service)
    assert service.is_force_shutdown() is True


@pytest.mark.asyncio
async def test_a_forced_api_shutdown_arms_the_same_stop(isolated: List[ShutdownService]) -> None:
    from ciris_engine.logic.adapters.api.routes.system.helpers import execute_shutdown

    service = _service(isolated)
    runtime = Mock()
    await execute_shutdown(service, runtime, True, "forced by an admin")
    assert service.emergency_stop_initiated_at() is not None and service._emergency_started is False
    runtime.request_shutdown.assert_not_called()
    service._emergency_timer.cancel()  # type: ignore[union-attr]


# --- stopped stays stopped ------------------------------------------------------------------------------------


def test_an_unreadable_record_still_means_stopped() -> None:
    emergency_stop.emergency_stop_path().write_text("{not json", encoding="utf-8")
    record = emergency_stop.read_emergency_stop()
    assert record is not None and record.reason == emergency_stop.UNREADABLE_RECORD_REASON
    assert emergency_stop.stop_standing() is True


def test_the_service_has_no_exit_of_its_own() -> None:
    """The only process-ending code left in the service is the owned-process overrun kill."""
    import inspect

    from ciris_engine.logic.services.lifecycle.shutdown import service as module

    for name in ("emergency_shutdown", "_run_emergency_stop", "arm_emergency_stop", "release_emergency_stop"):
        source = inspect.getsource(getattr(module.ShutdownService, name))
        assert "sys.exit" not in source and "os.kill" not in source and "_exit" not in source, name
    assert not hasattr(module.ShutdownService, "_force_kill_after_timeout")


# --- the local stop (/v1/system/local-shutdown) ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_local_shutdown_stops_the_runtime_and_reaches_no_exit_and_leaves_no_record(
    isolated: List[ShutdownService], no_exit: None
) -> None:
    """A phone app replacing its runtime: the process is the app's, and the runtime must start again afterwards."""
    from ciris_engine.logic.adapters.api.routes.system.helpers import initiate_force_shutdown

    service = _service(isolated)
    await service.start()
    told_runtime = Mock(__name__="runtime_request_shutdown")
    shutdown_manager.register_global_shutdown_handler(told_runtime)
    runtime = SimpleNamespace(shutdown_service=service, _shutdown_in_progress=False)

    armed = initiate_force_shutdown(runtime, "A program on this device asked CIRIS to stop (local-shutdown)")
    assert armed is service and runtime._shutdown_in_progress is True
    assert service._emergency_started is False  # armed: the route answers 200 before anything stops
    armed.release_emergency_stop()
    await _finished(service)

    assert shutdown_manager.get_shutdown_manager().is_force_shutdown() is True  # the runtime takes the bounded path
    told_runtime.assert_called_once()
    assert emergency_stop.read_emergency_stop() is None and emergency_stop.stop_standing() is False  # next start runs
    service._emergency_overrun()  # embedded: an overrun logs and does nothing to the process


@pytest.mark.asyncio
async def test_the_local_shutdown_starts_by_itself_if_the_route_never_releases_it(
    isolated: List[ShutdownService], no_exit: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.adapters.api.routes.system import helpers as system_helpers
    from ciris_engine.logic.services.lifecycle.shutdown import service as shutdown_service_module

    monkeypatch.setattr(shutdown_service_module, "EMERGENCY_RESPONSE_GRACE_SECONDS", 0.05)
    service = _service(isolated)
    await service.start()
    system_helpers.initiate_force_shutdown(SimpleNamespace(shutdown_service=service), "local")
    for _ in range(100):
        if service._emergency_task is not None:
            break
        await asyncio.sleep(0.02)
    await _finished(service)
    assert emergency_stop.read_emergency_stop() is None


def test_the_local_shutdown_helper_has_no_exit_of_its_own() -> None:
    import inspect

    from ciris_engine.logic.adapters.api.routes.system import helpers as system_helpers
    from ciris_engine.logic.adapters.api.routes.system import shutdown as shutdown_routes

    for module in (system_helpers, shutdown_routes):
        source = inspect.getsource(module)
        for banned in ("os._exit", "sys.exit", "os.kill", "os.execv", "os.abort"):
            assert banned not in source, f"{module.__name__} reaches {banned}"
