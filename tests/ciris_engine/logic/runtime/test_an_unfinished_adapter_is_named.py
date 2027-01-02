"""When the start of the adapters runs out of time, the log names the adapter that had not finished (#1416).

It named the ones that had started. The one still running had to be worked out by elimination.
"""

import asyncio
import logging
from types import SimpleNamespace
from typing import List

import pytest

from ciris_engine.logic.runtime import ciris_runtime
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime


class QuickAdapter:
    async def start(self) -> None:
        return None


class SlowAdapter:
    async def start(self) -> None:
        await asyncio.sleep(30)


class BrokenAdapter:
    async def start(self) -> None:
        raise RuntimeError("no such port")


async def _start(*adapters: object) -> None:
    runtime = SimpleNamespace()
    await asyncio.gather(*(CIRISRuntime._start_single_adapter(runtime, adapter) for adapter in adapters))  # type: ignore[arg-type]


def _said(caplog: pytest.LogCaptureFixture, level: int) -> List[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level]


@pytest.mark.asyncio
async def test_the_adapter_that_ran_out_of_time_is_named(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=ciris_runtime.logger.name):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_start(QuickAdapter(), SlowAdapter()), timeout=0.05)
    warnings = _said(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "SlowAdapter had not finished starting after" in warnings[0]
    assert not any("QuickAdapter" in line for line in warnings), "the one that had started is not blamed"
    assert any("QuickAdapter started in" in line for line in _said(caplog, logging.INFO))


@pytest.mark.asyncio
async def test_the_wait_still_ends_as_it_did(caplog: pytest.LogCaptureFixture) -> None:
    """Naming it changes nothing else: the cancellation goes on to whoever ended the wait."""
    task = asyncio.ensure_future(_start(SlowAdapter()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_an_adapter_that_fails_is_still_an_error_and_not_called_unfinished(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=ciris_runtime.logger.name):
        with pytest.raises(RuntimeError):
            await _start(BrokenAdapter())
    assert any("BrokenAdapter failed after" in line for line in _said(caplog, logging.ERROR))
    assert _said(caplog, logging.WARNING) == []
