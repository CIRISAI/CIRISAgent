"""A graceful shutdown must not wait forever on an adapter lifecycle that ignores it.

Seen on the server 0.6 fold (2026-12-02): SIGTERM ran the processor and the API
adapter down, then `finalize_runtime_execution` waited ALL_COMPLETED on the
CIRISVerify lifecycle, a `while self._started: sleep(150)` loop that nothing
cancels on the shutdown-event path. Runtime shutdown was never reached, so the
node fold was never stopped and :4243 / :4242 stayed bound until SIGKILL.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from ciris_engine.logic.runtime import ciris_runtime_helpers as helpers


@pytest.mark.asyncio
async def test_a_lifecycle_that_never_ends_is_cancelled_and_its_stop_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list = []

    async def lifecycle() -> None:
        try:
            while True:
                await asyncio.sleep(150)
        finally:
            stopped.append(True)

    task = asyncio.create_task(lifecycle(), name="CIRISVerifyAdapterLifecycleTask")
    await asyncio.sleep(0)
    monkeypatch.setattr(helpers, "is_global_shutdown_requested", lambda: False)
    runtime = SimpleNamespace(_shutdown_event=None)

    await asyncio.wait_for(helpers.finalize_runtime_execution(runtime, {task}), timeout=5)

    assert task.cancelled()
    assert stopped == [True], "the adapter's own stop path (its finally) must run"


@pytest.mark.asyncio
async def test_a_lifecycle_that_ignores_cancellation_cannot_hold_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            try:
                await asyncio.sleep(150)
            except asyncio.CancelledError:
                continue

    task = asyncio.create_task(stubborn(), name="StubbornLifecycleTask")
    await asyncio.sleep(0)
    monkeypatch.setattr(helpers, "is_global_shutdown_requested", lambda: False)
    monkeypatch.setattr(helpers, "ADAPTER_LIFECYCLE_STOP_TIMEOUT_SECONDS", 0.2)

    await asyncio.wait_for(helpers.finalize_runtime_execution(SimpleNamespace(_shutdown_event=None), {task}), timeout=5)

    release.set()
    task.cancel()


@pytest.mark.asyncio
async def test_the_agent_processor_is_awaited_not_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The processor may still be negotiating SHUTDOWN; it ends on its own terms."""
    finished: list = []

    async def negotiating() -> None:
        await asyncio.sleep(0.3)
        finished.append(True)

    agent = asyncio.create_task(negotiating(), name="AgentProcessorTask")
    await asyncio.sleep(0)
    monkeypatch.setattr(helpers, "is_global_shutdown_requested", lambda: False)

    await asyncio.wait_for(helpers.finalize_runtime_execution(SimpleNamespace(_shutdown_event=None), {agent}), timeout=5)

    assert not agent.cancelled() and finished == [True]
