"""A log file is kept 14 days. What people write to the agent can stand in its log."""

import logging
import os
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterator, List
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.services.infrastructure.database_maintenance import service as maintenance_module
from ciris_engine.logic.services.infrastructure.database_maintenance.service import DatabaseMaintenanceService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.utils import logging_config


@pytest.fixture
def log_folder(tmp_path: Path) -> Iterator[Path]:
    handler = RotatingFileHandler(tmp_path / "ciris_agent_now.log", backupCount=3, encoding="utf-8")
    root = logging.getLogger()
    root.addHandler(handler)
    yield tmp_path
    root.removeHandler(handler)
    handler.close()


def _line(when: datetime) -> str:
    return when.astimezone().strftime("%Y-%m-%d %H:%M:%S") + ".000 - x - INFO - words\n"


def _file(path: Path, begun: datetime, written: datetime) -> Path:
    path.write_text(_line(begun), encoding="utf-8")
    os.utime(path, (written.timestamp(), written.timestamp()))
    return path


def test_log_files_go_after_14_days(log_folder: Path) -> None:
    now = datetime.now(timezone.utc)
    day = timedelta(days=1)
    old = _file(log_folder / "ciris_agent_a.log.1", now - 40 * day, now - 15 * day)
    young = _file(log_folder / "ciris_agent_b.log", now - 40 * day, now - 13 * day)
    foreign = _file(log_folder / "notes.log", now - 40 * day, now - 40 * day)
    running = _file(log_folder / "ciris_agent_now.log", now - 13 * day, now)
    assert logging_config.let_old_logs_go(now) == 1
    assert not old.exists() and young.exists() and foreign.exists()
    assert not Path(f"{running}.1").exists(), "the running file is young enough"

    _file(running, now - 15 * day, now)
    logging_config.let_old_logs_go(now)
    assert Path(f"{running}.1").exists() and running.read_text(encoding="utf-8") == ""


def test_a_running_file_that_cannot_be_closed_stops_nothing(log_folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    old = _file(log_folder / "ciris_agent_a.log.1", now - timedelta(days=40), now - timedelta(days=15))
    _file(log_folder / "ciris_agent_now.log", now - timedelta(days=15), now)
    monkeypatch.setattr(RotatingFileHandler, "doRollover", Mock(side_effect=PermissionError("in use")))
    assert logging_config.let_old_logs_go(now) == 1 and not old.exists()


@pytest.mark.asyncio
async def test_housekeeping_does_it_every_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    service = DatabaseMaintenanceService(time_service=TimeService())
    for other in (
        "_invoke_persist_maintenance",
        "_cleanup_stale_wakeup_tasks",
        "_cleanup_old_active_tasks",
        "_let_old_thoughts_go",
    ):
        monkeypatch.setattr(service, other, AsyncMock())
    monkeypatch.setattr(maintenance_module, "read_halt_latch", AsyncMock(return_value=Mock(halted=False)))
    asked: List[datetime] = []
    monkeypatch.setattr(logging_config, "let_old_logs_go", asked.append)
    await service._run_scheduled_task()
    assert len(asked) == 1
