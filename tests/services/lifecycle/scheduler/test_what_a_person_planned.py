"""A task planned in the app runs at its hour, in the chat of whoever planned it, also after a restart in between.

Up to 3.1.2 every one of them ended as FAILED at its first hour, because it looked for a task row that nothing had ever
made (#1477); a restart lost them all, and the timers of the agent's own deferrals with them (#1478); and one planned
time without a time zone stopped the check for every other task.

The store is the real one. Only the clock and the reading of a constitutional halt are stood in for.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, List
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies.auth import require_admin, require_observer
from ciris_engine.logic.adapters.api.routes import scheduler as routes
from ciris_engine.logic.services.lifecycle.scheduler import service as scheduler_module
from ciris_engine.logic.services.lifecycle.scheduler.service import TaskSchedulerService
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.enums import TaskStatus

NINE = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.time = NINE

    def now(self) -> datetime:
        return self.time

    def now_iso(self) -> str:
        return self.time.isoformat()

    def timestamp(self) -> float:
        return self.time.timestamp()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A repeating task goes by the machine's clock, so the tests say where the machine stands."""

    def be_in(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        if hasattr(time, "tzset"):
            time.tzset()

    be_in("UTC")
    yield be_in
    monkeypatch.undo()
    if hasattr(time, "tzset"):
        time.tzset()


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    import ciris_engine.logic.persistence.models.graph as graph_mod
    from ciris_engine.logic.persistence._substrate import Engine, reset_engine  # type: ignore[import-untyped]

    before = graph_mod._engine, graph_mod._engine_dsn
    reset_engine()
    dsn = f"sqlite:///{tmp_path / 'agent.db'}"
    graph_mod.set_persist_engine(Engine(dsn, "test-key"), dsn=dsn)
    monkeypatch.setattr(scheduler_module, "read_halt_latch", AsyncMock(return_value=SimpleNamespace(halted=False)))
    yield
    graph_mod._engine, graph_mod._engine_dsn = before


async def _start(clock: Clock, folder: Path) -> TaskSchedulerService:
    """The scheduler as a start makes it, without its loop: the tests say when it looks."""
    service = TaskSchedulerService(
        time_service=clock, occurrence="default", old_file=folder / "scheduled_tasks.default.json"  # type: ignore[arg-type]
    )
    await service._load_active_tasks()
    return service


def _app(service: Any) -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    app.state.task_scheduler = service
    for needed in (require_admin, require_observer):
        app.dependency_overrides[needed] = lambda: MagicMock(user_id="wa-ada", role=UserRole.ADMIN)
    return TestClient(app)


def _plan(client: TestClient, **when: str) -> str:
    answer = client.post(
        "/scheduler/tasks",
        json={"name": "Medicine", "goal_description": "I forget it", "trigger_prompt": "Remind me of my tea", **when},
    )
    assert answer.status_code == 200, answer.text
    return str(answer.json()["data"]["task_id"])


def _in_the_chat() -> List[Any]:
    from ciris_engine.logic.persistence.models.tasks import get_tasks_by_status

    return [task for task in get_tasks_by_status(TaskStatus.PENDING) if task.channel_id == "api_wa-ada"]


@pytest.mark.asyncio
async def test_at_its_hour_it_is_a_task_in_the_chat_of_whoever_planned_it(clock: Clock, tmp_path: Path) -> None:
    service = await _start(clock, tmp_path)
    client = _app(service)
    _plan(client, defer_until="2026-12-25T10:00:00Z")

    await service._run_scheduled_task()
    assert _in_the_chat() == [], "not before its hour"

    clock.time = NINE + timedelta(hours=1)
    await service._run_scheduled_task()

    [task] = _in_the_chat()
    assert "Remind me of my tea" in task.description and "late" not in task.description
    assert task.context.user_id == "wa-ada" and task.context.verified_sender is None, "nobody was there to verify"
    assert task.context.envelope is not None, "or it could use no tool"
    listed = client.get("/scheduler/tasks").json()["data"]
    assert listed["tasks"] == [], "done, and neither FAILED nor due again"
    await service._run_scheduled_task()
    assert len(_in_the_chat()) == 1


@pytest.mark.asyncio
async def test_a_restart_loses_nothing_and_what_fell_due_meanwhile_runs_late(clock: Clock, tmp_path: Path) -> None:
    _plan(_app(await _start(clock, tmp_path)), defer_until="2026-12-25T10:00:00Z")
    assert list(tmp_path.glob("scheduled_tasks*")) == [], "they are in the store, and in no file"

    clock.time = NINE + timedelta(hours=5)
    await (await _start(clock, tmp_path))._run_scheduled_task()

    [task] = _in_the_chat()
    assert "it is late, because the agent was not running then" in task.description
    assert (await _start(clock, tmp_path))._active_tasks == {}, "and it does not run again at the next start"


@pytest.mark.asyncio
async def test_the_file_of_an_earlier_version_is_taken_in_once(clock: Clock, tmp_path: Path) -> None:
    before = await _start(clock, tmp_path)
    _plan(_app(before), defer_until="2026-12-25T10:00:00Z")
    [(task_id, task)] = before._active_tasks.items()
    del before._active_tasks[task_id]
    before._save()
    old = tmp_path / "scheduled_tasks.default.json"
    old.write_text(json.dumps({"tasks": [task.model_dump(mode="json", exclude_none=True)]}))

    for _ in range(2):
        assert list((await _start(clock, tmp_path))._active_tasks) == [task_id]
        assert not old.exists()


@pytest.mark.asyncio
async def test_each_occurrence_keeps_its_own(clock: Clock, tmp_path: Path) -> None:
    _plan(_app(await _start(clock, tmp_path)), defer_until="2026-12-25T10:00:00Z")
    other = TaskSchedulerService(time_service=clock, occurrence="second")  # type: ignore[arg-type]
    await other._load_active_tasks()
    assert other._active_tasks == {}


@pytest.mark.asyncio
async def test_a_repeating_one_waits_for_its_next_time_after_a_restart(clock: Clock, tmp_path: Path) -> None:
    _plan(_app(await _start(clock, tmp_path)), schedule_cron="0 10 * * *")

    clock.time = NINE + timedelta(hours=12)
    after = await _start(clock, tmp_path)
    await after._run_scheduled_task()
    assert _in_the_chat() == [], "the morning's task does not come in the evening"

    for day in (1, 2):
        clock.time = NINE + timedelta(days=day, hours=1)
        await after._run_scheduled_task()
        assert len(_in_the_chat()) == day


@pytest.mark.asyncio
async def test_a_repeating_one_runs_once_at_its_minute(clock: Clock, tmp_path: Path) -> None:
    """It could run in the last second before its minute, and then again in the minute itself."""
    service = await _start(clock, tmp_path)
    _plan(_app(service), schedule_cron="0 10 * * *")

    ran = {}
    for seconds in (-1, 0, 59, 60, 119):
        clock.time = NINE + timedelta(hours=1, seconds=seconds)
        await service._run_scheduled_task()
        ran[seconds] = len(_in_the_chat())

    assert ran == {-1: 0, 0: 1, 59: 1, 60: 1, 119: 1}


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows takes its zone from the system alone")
@pytest.mark.asyncio
async def test_nine_in_the_morning_is_nine_where_the_person_is(clock: Clock, tmp_path: Path, zone: Any) -> None:
    zone("America/Chicago")
    service = await _start(clock, tmp_path)
    _plan(_app(service), schedule_cron="0 9 * * *")

    clock.time = NINE + timedelta(hours=5, minutes=59)
    await service._run_scheduled_task()
    assert _in_the_chat() == [], "nine in UTC is three in the morning there"

    clock.time = NINE + timedelta(hours=6)
    await service._run_scheduled_task()
    assert len(_in_the_chat()) == 1


@pytest.mark.asyncio
async def test_the_timer_of_a_deferral_outlives_a_restart_too(clock: Clock, tmp_path: Path) -> None:
    service = await _start(clock, tmp_path)
    timer = await service.schedule_deferred_task("th_1", "task_1", (NINE + timedelta(hours=1)).isoformat(), "later")

    restored = (await _start(clock, tmp_path))._active_tasks[timer.task_id]

    assert restored.deferral_history[-1]["deferred_task_id"] == "task_1" and restored.origin_thought_id == "th_1"


@pytest.mark.asyncio
async def test_what_was_cancelled_stays_cancelled(clock: Clock, tmp_path: Path) -> None:
    client = _app(await _start(clock, tmp_path))
    assert client.delete(f"/scheduler/tasks/{_plan(client, defer_until='2026-12-25T10:00:00Z')}").status_code == 200
    assert (await _start(clock, tmp_path))._active_tasks == {}


@pytest.mark.asyncio
async def test_a_time_that_names_no_zone_does_not_stop_the_others(clock: Clock, tmp_path: Path) -> None:
    service = await _start(clock, tmp_path)
    client = _app(service)
    _plan(client, defer_until="2027-01-01T08:00:00")
    clock.time += timedelta(seconds=1)
    _plan(client, defer_until="2026-12-25T09:30:00Z")

    clock.time = NINE + timedelta(hours=1)
    await service._run_scheduled_task()

    assert len(_in_the_chat()) == 1


@pytest.mark.parametrize("content", ["", "{", '{"tasks": 3}', '{"tasks": [{"name": "no more than this"}]}', "[]"])
@pytest.mark.asyncio
async def test_a_damaged_file_costs_its_tasks_and_not_the_start(clock: Clock, tmp_path: Path, content: str) -> None:
    (tmp_path / "scheduled_tasks.default.json").write_text(content)
    assert (await _start(clock, tmp_path))._active_tasks == {}


@pytest.mark.asyncio
async def test_the_counts_are_of_all_and_not_of_the_page(clock: Clock, tmp_path: Path) -> None:
    client = _app(await _start(clock, tmp_path))
    for minute in range(3):
        clock.time += timedelta(seconds=1)
        _plan(client, defer_until=f"2026-12-26T10:0{minute}:00Z")
    clock.time += timedelta(seconds=1)
    _plan(client, schedule_cron="0 10 * * *")

    page = client.get("/scheduler/tasks", params={"limit": 2}).json()["data"]

    assert len(page["tasks"]) == 2
    assert (page["total"], page["active_count"], page["recurring_count"]) == (4, 4, 1)
