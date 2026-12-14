"""The stall watchdog records what the interpreter was doing when the loop stopped.

Each test stalls a real loop and reads the real file: a watchdog that armed
without error but wrote nothing would be the silent pass this file exists to
prevent.
"""

import asyncio
import time
from pathlib import Path

import pytest

from ciris_engine.logic.utils import stall_watchdog
from ciris_engine.logic.utils.stall_watchdog import StallWatchdog, describe_stall, install, threshold_from_env


def _block_the_loop_here(seconds: float) -> None:
    time.sleep(seconds)


def test_a_blocked_loop_leaves_its_stack_on_disk(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        await asyncio.sleep(0.15)
        _block_the_loop_here(1.2)
        await asyncio.sleep(0.3)
        dog.stop()
        return dog

    with caplog.at_level("WARNING", logger=stall_watchdog.__name__):
        dog = asyncio.run(scenario())

    text = path.read_text()
    assert dog.stalls_seen == 1
    # The frame that blocked the loop is named, which is the whole point.
    assert "_block_the_loop_here" in text
    assert "Event loop stalled" in text
    assert "only the loop thread was blocked" in text
    assert any("Event loop stalled" in r.message for r in caplog.records)


def test_a_loop_that_keeps_turning_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> StallWatchdog:
        dog = StallWatchdog(path, threshold_s=0.4)
        assert dog.start()
        for _ in range(12):
            await asyncio.sleep(0.1)
        dog.stop()
        return dog

    dog = asyncio.run(scenario())
    assert dog.stalls_seen == 0
    assert path.read_text() == ""


def test_stop_disarms_the_timer(tmp_path: Path) -> None:
    path = tmp_path / "stall_stacks.log"

    async def scenario() -> None:
        dog = StallWatchdog(path, threshold_s=0.3)
        assert dog.start()
        dog.stop()
        _block_the_loop_here(0.8)

    asyncio.run(scenario())
    assert path.read_text() == ""


def test_describe_stall_separates_the_three_cases() -> None:
    gil = describe_stall(stalled=19.0, thread_late=18.5, cpu_used=0.2)
    assert "GIL was held" in gil and "blocked or waiting" in gil
    loop_only = describe_stall(stalled=19.0, thread_late=0.1, cpu_used=0.2)
    assert "only the loop thread was blocked" in loop_only
    busy = describe_stall(stalled=10.0, thread_late=0.1, cpu_used=9.0)
    assert "(computing)" in busy


def test_threshold_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_STALL_DUMP_S", raising=False)
    monkeypatch.delenv("ANDROID_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_DATA", raising=False)
    assert threshold_from_env() == stall_watchdog.DEFAULT_THRESHOLD_S
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "2")
    assert threshold_from_env() == 2.0
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "not-a-number")
    assert threshold_from_env() == stall_watchdog.DEFAULT_THRESHOLD_S
    monkeypatch.setenv("CIRIS_STALL_DUMP_S", "0")
    assert threshold_from_env() == 0.0


def test_install_is_off_at_zero_and_replaces_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("CIRIS_STALL_DUMP_S", "0")
        assert install(tmp_path) is None
        monkeypatch.setenv("CIRIS_STALL_DUMP_S", "30")
        first = install(tmp_path)
        second = install(tmp_path)
        assert first is not None and second is not None and first is not second
        second.stop()

    asyncio.run(scenario())
    assert (tmp_path / "stall_stacks.log").exists()


def test_an_unwritable_path_does_not_stop_startup(tmp_path: Path) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("x")

    async def scenario() -> bool:
        return StallWatchdog(blocker / "logs" / "stall_stacks.log", threshold_s=1).start()

    assert asyncio.run(scenario()) is False
