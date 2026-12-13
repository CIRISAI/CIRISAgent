"""Persist's maintenance pass (a full VACUUM on SQLite) runs once a day and off the event loop.

It used to run on the event loop 60 s after every start and then hourly: 3.5 s of no API
answers on a phone on 3.0.8, on every launch.
"""

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import List
from unittest.mock import Mock

import pytest

from ciris_engine.logic.services.infrastructure.database_maintenance import service as svc_mod
from ciris_engine.logic.services.infrastructure.database_maintenance.service import (
    DatabaseMaintenanceService,
    persist_maintain_interval_seconds,
    persist_maintenance_due,
)

DAY = 24 * 3600.0


class Engine:
    def __init__(self, hold_s: float = 0.0) -> None:
        self.calls = 0
        self.threads: List[int] = []
        self.hold_s = hold_s

    def maintain(self) -> str:
        self.calls += 1
        self.threads.append(threading.get_ident())
        time.sleep(self.hold_s)
        return json.dumps({"vacuum": {"elapsed_ms": 1}, "archive": {"total_removed": 0}, "elapsed_ms": 1})


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    engine = Engine()
    monkeypatch.setattr("ciris_engine.logic.persistence.get_persist_engine", lambda: engine)
    monkeypatch.setattr("ciris_engine.logic.utils.path_resolution.get_data_dir", lambda: tmp_path)
    monkeypatch.delenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", raising=False)
    service = DatabaseMaintenanceService.__new__(DatabaseMaintenanceService)
    return service, engine, tmp_path / ".persist_maintained"


def _age(stamp: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(stamp, (then, then))


def test_due_by_the_age_of_the_stamp(tmp_path: Path) -> None:
    stamp = tmp_path / "data" / ".persist_maintained"
    assert persist_maintenance_due(stamp, DAY) is False, "a new store was vacuumed at once"
    assert stamp.exists(), "the first look must start the clock"
    assert persist_maintenance_due(stamp, DAY) is False
    _age(stamp, DAY + 5)
    assert persist_maintenance_due(stamp, DAY) is True
    _age(stamp, -3600)  # the clock was set back
    assert persist_maintenance_due(stamp, DAY) is True
    assert persist_maintenance_due(stamp, 0) is True, "0 must mean every cycle"


def test_a_stamp_that_cannot_be_written_runs_the_pass(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert persist_maintenance_due(blocker / "sub" / ".persist_maintained", DAY) is True


def test_interval_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", raising=False)
    assert persist_maintain_interval_seconds() == DAY
    monkeypatch.setenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", "0")
    assert persist_maintain_interval_seconds() == 0
    monkeypatch.setenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", "900")
    assert persist_maintain_interval_seconds() == 900
    monkeypatch.setenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", "hourly")
    assert persist_maintain_interval_seconds() == DAY


@pytest.mark.asyncio
async def test_restarts_do_not_each_run_the_pass(wired) -> None:
    service, engine, stamp = wired
    for _ in range(5):  # five starts, each with its 60 s first run
        await service._invoke_persist_maintenance()
    assert engine.calls == 0, "a store younger than a day was vacuumed"

    _age(stamp, DAY + 5)
    for _ in range(5):
        await service._invoke_persist_maintenance()
    assert engine.calls == 1, "the pass ran more than once in a day"
    assert time.time() - stamp.stat().st_mtime < 60, "a finished pass must restart the clock"


@pytest.mark.asyncio
async def test_a_failed_pass_is_tried_again_next_cycle(wired) -> None:
    service, engine, stamp = wired
    await service._invoke_persist_maintenance()
    _age(stamp, DAY + 5)
    engine.maintain = Mock(side_effect=RuntimeError("store busy"))  # type: ignore[method-assign]
    await service._invoke_persist_maintenance()
    await service._invoke_persist_maintenance()
    assert engine.maintain.call_count == 2, "a pass that failed was counted as done"


@pytest.mark.asyncio
async def test_the_pass_runs_off_the_event_loop(wired, monkeypatch: pytest.MonkeyPatch) -> None:
    service, engine, _stamp = wired
    engine.hold_s = 0.6
    monkeypatch.setenv("CIRIS_PERSIST_MAINTAIN_INTERVAL_S", "0")

    run = asyncio.ensure_future(service._invoke_persist_maintenance())
    worst, last = 0.0, time.monotonic()
    while not run.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    await run

    assert engine.calls == 1 and engine.threads[0] != threading.get_ident(), "the vacuum ran on the loop thread"
    assert worst < 0.3, f"the loop stopped for {worst:.2f} s during the vacuum"
    assert svc_mod.PERSIST_MAINTAIN_INTERVAL_SECONDS == DAY
