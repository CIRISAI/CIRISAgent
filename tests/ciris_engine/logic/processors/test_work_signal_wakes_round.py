"""New work ends the WORK idle poll at once; a stop still wins; THROTTLE is never cut short.

2026-12-15 Samsung run: the task was created at 08:05:17.13 and its thought started at
08:05:19.31, the rest of a 3 s idle poll.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ciris_engine.logic.processors.core import work_signal
from ciris_engine.logic.processors.core.main_processor import AgentProcessor
from ciris_engine.schemas.processors.states import AgentState


def _proc(stop: asyncio.Event) -> AgentProcessor:
    p = AgentProcessor.__new__(AgentProcessor)
    p._stop_event = stop
    return p


@pytest.mark.asyncio
async def test_new_work_ends_the_idle_poll() -> None:
    p = _proc(asyncio.Event())
    asyncio.get_running_loop().call_later(0.05, work_signal.signal_new_work)
    t0 = time.monotonic()
    assert await p._handle_work_delay(3.0) is True
    assert time.monotonic() - t0 < 1.0


@pytest.mark.asyncio
async def test_signal_from_another_thread_wakes_the_loop() -> None:
    p = _proc(asyncio.Event())
    work_signal.work_event()  # bind to this loop, as the first wait does
    asyncio.get_running_loop().call_later(
        0.05, lambda: __import__("threading").Thread(target=work_signal.signal_new_work).start()
    )
    t0 = time.monotonic()
    assert await p._handle_work_delay(3.0) is True
    assert time.monotonic() - t0 < 1.0


@pytest.mark.asyncio
async def test_without_work_the_poll_runs_its_length() -> None:
    p = _proc(asyncio.Event())
    work_signal.work_event().clear()
    t0 = time.monotonic()
    assert await p._handle_work_delay(0.3) is True
    assert time.monotonic() - t0 >= 0.28


@pytest.mark.asyncio
async def test_stop_still_breaks_the_loop() -> None:
    stop = asyncio.Event()
    p = _proc(stop)
    asyncio.get_running_loop().call_later(0.05, stop.set)
    assert await p._handle_work_delay(3.0) is False


@pytest.mark.asyncio
async def test_throttled_delay_is_not_cut_short_by_work() -> None:
    p = _proc(asyncio.Event())
    p._round_delay_throttled = True
    with patch.object(AgentProcessor, "_calculate_round_delay", return_value=0.3):
        asyncio.get_running_loop().call_later(0.05, work_signal.signal_new_work)
        t0 = time.monotonic()
        assert await p._handle_round_delay(AgentState.WORK) is True
    assert time.monotonic() - t0 >= 0.28
