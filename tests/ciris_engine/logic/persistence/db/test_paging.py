"""A list longer than a page is read to its end, and no row between two pages is left out."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, List

import pytest

from ciris_engine.logic.persistence import add_task, add_thought
from ciris_engine.logic.persistence.db.paging import next_page_cursor, rows_of
from ciris_engine.logic.persistence.models import tasks, thoughts
from ciris_engine.schemas.runtime.enums import TaskStatus, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Task, Thought

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def _ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


@pytest.fixture
def ten(persist_engine: Any) -> Any:
    """Ten tasks with a thought each, one begun every hour and each over an hour and a half later."""
    for n in range(10):
        times = {"created_at": _ago(20 - n), "updated_at": _ago(18.5 - n)}
        add_task(Task(task_id=f"t{n}", channel_id="c", description="d", status=TaskStatus.COMPLETED, **times))
        add_thought(
            Thought(
                thought_id=f"h{n}", source_task_id=f"t{n}", thought_type=ThoughtType.STANDARD,
                status=ThoughtStatus.COMPLETED, round_number=0, content="x", **times,
            )  # fmt: skip
        )
    return persist_engine


@pytest.mark.parametrize("at_once", [1, 2, 3, 4, 10, 200])
def test_every_row_is_read_once_however_long_a_page_is(ten: Any, monkeypatch: pytest.MonkeyPatch, at_once: int) -> None:
    """The next page used to begin where the last row was created, and the list is in the order of the last change: with
    four to a page, two of the ten tasks were in no page. In the store of a busy agent a page has 200."""
    for module in (tasks, thoughts):
        monkeypatch.setattr(module, "ROWS_AT_ONCE", at_once)
    assert [t.task_id for t in tasks._list_with_filter({})] == [f"t{n}" for n in reversed(range(10))]
    assert [t.task_id for t in tasks.walk_tasks()] == [f"t{n}" for n in reversed(range(10))]
    assert [t.thought_id for t in thoughts._list_with_filter({})] == [f"h{n}" for n in reversed(range(10))]
    assert tasks._count_with_filter({}) == thoughts._count_with_filter({}) == 10


def test_the_task_that_ended_last_comes_first(ten: Any) -> None:
    """Persist's order is that of the last change. `get_recent_completed_tasks` reads no more than it gives."""
    add_task(
        Task(
            task_id="long",
            channel_id="c",
            description="d",
            status=TaskStatus.COMPLETED,
            created_at=_ago(99),
            updated_at=_ago(1),
        )
    )
    assert [t.task_id for t in tasks.get_recent_completed_tasks(limit=2)] == ["long", "t9"]


def test_it_begins_at_a_time_and_ends_when_enough_is_read(ten: Any) -> None:
    asked: List[Any] = []

    def listing(*request: Any) -> Any:
        asked.append(request)
        return ten.task_list(*request)

    older = rows_of(listing, {}, not_after=_ago(14), at_once=3)
    assert [next(older)["task_id"] for _ in range(3)] == ["t4", "t3", "t2"]
    assert len(asked) == 1
    assert [row["task_id"] for row in older] == ["t1", "t0"] and len(asked) == 2


def test_an_empty_list_and_a_page_as_a_plain_object() -> None:
    assert list(rows_of(lambda *_: '{"items": []}', {})) == []
    pages = [{"items": [{"n": 1}], "next_cursor": {"a": 1}}, {"items": [{"n": 2}]}]
    said = iter(pages)
    asked: List[Any] = []
    rows = rows_of(lambda *request: asked.append(request) or next(said), {"scope": "LOCAL"}, at_once=1)
    assert [row["n"] for row in rows] == [1, 2]
    assert asked == [('{"scope": "LOCAL"}', None, 1), ('{"scope": "LOCAL"}', '{"a": 1}', 1)]


def test_the_cursor_is_persists() -> None:
    assert next_page_cursor({"items": [1], "next_cursor": {"version": "v1"}}) == json.dumps({"version": "v1"})
    assert [next_page_cursor(page) for page in ({}, {"next_cursor": None}, None, [])] == [None] * 4


def test_nobody_makes_a_cursor_by_hand() -> None:
    from pathlib import Path

    engine = Path(__file__).resolve().parents[5] / "ciris_engine"
    by_hand = [str(f.relative_to(engine)) for f in engine.rglob("*.py") if "last_ts" in f.read_text(encoding="utf-8")]
    assert by_hand == ["logic/persistence/db/paging.py"]
