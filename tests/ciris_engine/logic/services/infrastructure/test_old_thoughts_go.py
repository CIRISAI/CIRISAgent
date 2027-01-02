"""A thought stays in the store for 14 days, and as long as its task is open. Nothing of it is written to a file."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ciris_engine.logic.persistence import add_task, add_thought, get_thought_by_id, get_thoughts_older_than
from ciris_engine.logic.services.infrastructure.database_maintenance.service import DatabaseMaintenanceService
from ciris_engine.schemas.runtime.enums import TaskStatus, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Task, Thought

NOW = datetime(2027, 1, 20, 12, 0, tzinfo=timezone.utc)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _task(name: str, status: TaskStatus = TaskStatus.COMPLETED, occurrence: str = "default") -> None:
    add_task(
        Task(
            task_id=name, channel_id="c", agent_occurrence_id=occurrence, description="d", status=status,
            created_at=_ago(40), updated_at=_ago(40),
        )  # fmt: skip
    )


def _thought(name: str, task: str, days: float, occurrence: str = "default") -> None:
    add_thought(
        Thought(
            thought_id=name, source_task_id=task, agent_occurrence_id=occurrence, thought_type=ThoughtType.STANDARD,
            status=ThoughtStatus.COMPLETED, created_at=_ago(days), updated_at=_ago(days), round_number=0, content="x",
        )  # fmt: skip
    )


@pytest.fixture
def housekeeping(persist_engine: Any) -> DatabaseMaintenanceService:
    return DatabaseMaintenanceService(time_service=SimpleNamespace(now=lambda: NOW))  # type: ignore[arg-type]


def test_a_list_of_older_thoughts_begins_at_that_time(persist_engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The younger ones, which are most of them, are not read for it. A new store has to begin there as well."""
    _task("t"), _task("t2", occurrence="other")
    for days in (1, 13, 15, 30):
        _thought(f"d{days}", "t", days)
    _thought("o20", "t2", 20, "other")
    read: list = []
    listed = type(persist_engine).thought_list
    monkeypatch.setattr(
        "ciris_engine.logic.persistence.models.thoughts._get_engine",
        lambda: SimpleNamespace(thought_list=lambda *a: read.append(listed(persist_engine, *a)) or read[-1]),
    )
    assert [t.thought_id for t in get_thoughts_older_than(_ago(14))] == ["d30", "d15"]
    assert [t.thought_id for t in get_thoughts_older_than(_ago(14), None)] == ["d30", "o20", "d15"]
    assert not any("d13" in page or 'd1"' in page for page in read)


@pytest.mark.asyncio
async def test_what_is_older_than_14_days_goes_with_its_follow_ups(housekeeping: DatabaseMaintenanceService) -> None:
    _task("over"), _task("other", occurrence="second")
    for name, days in (("old", 15), ("older", 40), ("young", 13)):
        _thought(name, "over", days)
    _thought("elsewhere", "other", 20, "second")
    await housekeeping._let_old_thoughts_go()
    assert [get_thought_by_id(n) is None for n in ("old", "older", "young")] == [True, True, False]
    assert get_thought_by_id("elsewhere", "second") is None
    assert housekeeping._records_deleted == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskStatus.DEFERRED, TaskStatus.ACTIVE, TaskStatus.PENDING])
async def test_a_question_that_still_waits_keeps_its_thoughts(
    housekeeping: DatabaseMaintenanceService, status: TaskStatus
) -> None:
    _task("open", status)
    _thought("why", "open", 30)
    await housekeeping._let_old_thoughts_go()
    assert get_thought_by_id("why") is not None


def test_the_files_of_earlier_versions_go_and_nothing_else(
    housekeeping: DatabaseMaintenanceService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Up to 3.1 every thought went into a file after a day, and every audit entry into another. Nobody read them."""
    monkeypatch.setattr("ciris_engine.logic.utils.path_resolution.get_data_dir", lambda: tmp_path)
    (tmp_path / "data_archive").mkdir()
    gone = [tmp_path / "audit_logs.jsonl", tmp_path / "data_archive" / "archive_thoughts_20261227_120000.jsonl"]
    stays = [tmp_path / "ciris_engine.db", tmp_path / "data_archive" / "a_handover.zip"]
    for path in gone + stays:
        path.write_text("x")
    housekeeping._delete_files_of_before()
    assert [path.exists() for path in gone + stays] == [False, False, True, True]
