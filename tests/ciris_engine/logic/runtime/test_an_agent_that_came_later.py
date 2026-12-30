"""The run loop takes in an agent that was started after it began: by the setup, or by a first AI key.

In a person's first session there is none yet when the loop looks. Nobody added it afterwards. A stop then didn't wait for
the agent's answer and recorded that nobody had been asked, and had the agent's own task ended, nobody had noticed.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, AsyncIterator, List
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.runtime import ciris_runtime as runtime_module
from ciris_engine.logic.runtime import ciris_runtime_helpers as helpers
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime


class Session:
    """A runtime in its first session, with one adapter and no agent, and what happened in which order."""

    def __init__(self) -> None:
        self.came: List[str] = []
        self.asked_globally = asyncio.Event()
        r = CIRISRuntime.__new__(CIRISRuntime)
        r._initialized = True
        r._boot_first_run = True
        r._resume_in_progress = False
        r._shutdown_event = asyncio.Event()
        r._shutdown_reason = None
        r._shutdown_manager = Mock(is_force_shutdown=Mock(return_value=False), execute_async_handlers=AsyncMock())
        r._agent_task = None
        r.agent_processor = None
        r._adapter_tasks = [asyncio.create_task(asyncio.sleep(600), name="ApiPlatform")]
        r.shutdown = AsyncMock(side_effect=lambda: self.came.append("the services stop"))
        self.runtime = r

    def the_setup_starts_the_agent(self, answers_after: float = 0.3, processor: Any = object()) -> None:
        async def agent() -> None:
            await self.runtime._shutdown_event.wait()
            await asyncio.sleep(answers_after)
            self.came.append("the agent answered")

        self.runtime._boot_first_run = False
        self.runtime.agent_processor = processor
        self.runtime._agent_task = asyncio.create_task(agent(), name="AgentProcessorTask")


@pytest.fixture
async def session(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Session]:
    it = Session()

    async def never() -> None:
        await it.asked_globally.wait()

    monkeypatch.setattr(helpers, "wait_for_global_shutdown_async", never)
    for module in (helpers, runtime_module):
        monkeypatch.setattr(module, "is_global_shutdown_requested", it.asked_globally.is_set)
    yield it
    for task in (*it.runtime._adapter_tasks, it.runtime._agent_task):
        if task is not None and not task.done():
            task.cancel()


async def _stopped(session: Session, running: "asyncio.Task[None]") -> List[str]:
    session.runtime._shutdown_event.set()
    session.asked_globally.set()
    await asyncio.wait_for(running, 20)
    return session.came


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds_before_the_stop", [1.5, 0.05])
async def test_a_stop_in_the_first_session_waits_for_the_agents_answer(
    session: Session, seconds_before_the_stop: float
) -> None:
    """Long after the setup, and in the same second."""
    running = asyncio.create_task(session.runtime.run())
    await asyncio.sleep(0.2)
    session.the_setup_starts_the_agent()
    await asyncio.sleep(seconds_before_the_stop)
    assert await _stopped(session, running) == ["the agent answered", "the services stop"]


@pytest.mark.asyncio
async def test_a_first_session_without_an_ai_goes_on(session: Session) -> None:
    """Without a processor the agent's task ends at once. That must not end CIRIS."""
    running = asyncio.create_task(session.runtime.run())
    await asyncio.sleep(0.1)

    async def nothing_to_do() -> None:
        await asyncio.sleep(1.3)

    session.runtime._boot_first_run = False
    session.runtime._agent_task = asyncio.create_task(nothing_to_do(), name="AgentProcessorTask")
    await asyncio.sleep(2.6)
    assert not running.done()
    assert await _stopped(session, running) == ["the services stop"]


@pytest.mark.asyncio
async def test_the_end_of_an_agent_that_came_later_is_noticed(session: Session) -> None:
    """As in every later session: CIRIS doesn't stay up beside an agent that is gone."""
    running = asyncio.create_task(session.runtime.run())
    await asyncio.sleep(0.1)

    async def ends_by_itself() -> None:
        await asyncio.sleep(1.5)

    session.runtime.agent_processor = object()
    session.runtime._agent_task = asyncio.create_task(ends_by_itself(), name="AgentProcessorTask")
    await asyncio.wait_for(running, 20)
    assert session.came == ["the services stop"]
