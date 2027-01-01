"""Reminders and timers: set in the person's own words and by their own clock, theirs alone, and there in time.

The scheduler and the store are the real ones. Only the clock and the reading of a constitutional halt are stood in for.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_engine.logic.formatters.system_snapshot import _where_the_person_lives
from ciris_engine.logic.services.lifecycle.scheduler import service as scheduler_module
from ciris_engine.logic.services.lifecycle.scheduler.service import TaskSchedulerService
from ciris_engine.logic.services.tools.core_tool_service.reminders import repeats
from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService
from ciris_engine.logic.utils.cron import next_run
from ciris_engine.schemas.runtime.enums import TaskStatus

#: Tuesday, six in the morning in London; nine in Nairobi, seven in Berlin.
SIX = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.time = SIX

    def now(self) -> datetime:
        return self.time

    def now_iso(self) -> str:
        return self.time.isoformat()

    def timestamp(self) -> float:
        self.time += timedelta(microseconds=1)  # ids are made from it
        return self.time.timestamp()


@pytest.fixture(autouse=True)
def nairobi(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The person lives in Nairobi, and the machine stands somewhere else."""
    monkeypatch.setenv("TZ", "America/New_York")
    if hasattr(time, "tzset"):
        time.tzset()
    monkeypatch.setenv("CIRIS_USER_TIMEZONE", "Africa/Nairobi")
    yield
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


class Chat:
    """Somebody in a chat with the assistant, which uses its tools for them."""

    def __init__(self, tools: CoreToolService, clock: Clock, user: Optional[str]) -> None:
        from ciris_engine.logic.persistence.models.tasks import add_task
        from ciris_engine.logic.utils.task_thought_factory import create_task

        task = create_task(
            description="hello",
            channel_id=f"api_{user}",
            agent_occurrence_id="default",
            correlation_id=f"c-{user}",
            time_service=clock,  # type: ignore[arg-type]
            user_id=user,
        )
        add_task(task)
        self.tools, self.task_id = tools, task.task_id

    async def uses(self, tool: str, **parameters: Any) -> Any:
        return await self.tools.execute_tool(tool, {**parameters, "task_id": self.task_id, "channel_id": "api_other"})

    async def set(self, **parameters: Any) -> Dict[str, Any]:
        result = await self.uses("set_reminder", **parameters)
        assert result.success, result.error
        return dict(result.data)

    async def refused(self, tool: str = "set_reminder", **parameters: Any) -> str:
        result = await self.uses(tool, **parameters)
        assert not result.success
        return str(result.error)

    async def open(self) -> List[Dict[str, Any]]:
        return list((await self.uses("list_reminders")).data["reminders"])


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def scheduler(clock: Clock, tmp_path: Path) -> TaskSchedulerService:
    path = tmp_path / "scheduled_tasks.default.json"
    return TaskSchedulerService(db_path=":memory:", time_service=clock, store_path=path)  # type: ignore[arg-type]


@pytest.fixture
def tools(clock: Clock, scheduler: TaskSchedulerService) -> CoreToolService:
    service = CoreToolService(secrets_service=MagicMock(), time_service=clock)  # type: ignore[arg-type]
    service.reminders.scheduler = scheduler
    return service


@pytest.fixture
def ada(tools: CoreToolService, clock: Clock) -> Chat:
    return Chat(tools, clock, "ada")


def _in_the_chat_of(user: str) -> List[str]:
    from ciris_engine.logic.persistence.models.tasks import get_tasks_by_status

    pending = get_tasks_by_status(TaskStatus.PENDING)
    return [task.description for task in pending if task.channel_id == f"api_{user}" and task.description != "hello"]


async def test_a_reminder_by_the_persons_own_clock(ada: Chat, clock: Clock, scheduler: TaskSchedulerService) -> None:
    told = await ada.set(text="call the dentist", at="18:00")
    assert told["comes"] == "Tuesday 2026-12-29 18:00, in 9 h 0 min"
    assert "repeats" not in told
    clock.time = SIX + timedelta(hours=8, minutes=59)
    await scheduler._run_scheduled_task()
    assert _in_the_chat_of("ada") == []
    clock.time = SIX + timedelta(hours=9)
    await scheduler._run_scheduled_task()
    [asked] = _in_the_chat_of("ada")
    assert "call the dentist" in asked
    assert "late" not in asked
    assert await ada.open() == []


@pytest.mark.parametrize(
    "at,comes",
    [
        ("08:59", "Wednesday 2026-12-30 08:59, in 23 h 59 min"),  # over for today
        ("2027-01-02T07:30", "Saturday 2027-01-02 07:30, in 3 days"),
        ("2027-01-02 07:30", "Saturday 2027-01-02 07:30, in 3 days"),
        ("2026-12-29T09:20Z", "Tuesday 2026-12-29 12:20, in 3 h 20 min"),
    ],
)
async def test_how_a_time_can_be_said(ada: Chat, at: str, comes: str) -> None:
    assert (await ada.set(text="x", at=at))["comes"] == comes


async def test_what_is_no_time_is_said_in_a_way_that_helps(ada: Chat) -> None:
    assert "it is Tuesday 2026-12-29 09:00" in await ada.refused(text="x", at="2026-12-29T08:00")
    assert "such as 2026-12-29T18:00" in await ada.refused(text="x", at="tomorrow")
    assert "no time of the day" in await ada.refused(text="x", at="25:00")
    assert "When?" in await ada.refused(text="x")
    assert "no number" in await ada.refused(text="x", in_minutes="soon")
    assert "more than no time" in await ada.refused(text="x", in_minutes=-5)
    assert "about" in await ada.refused(text=" ", in_minutes=5)
    assert await ada.open() == []


async def test_a_timer_says_its_second(ada: Chat) -> None:
    told = await ada.set(text="eggs", in_minutes=10)
    assert told["comes"] == "Tuesday 2026-12-29 09:10:00, in 10 min"
    assert (await ada.set(text="tea", in_minutes="0.5"))["comes"].endswith("in 30 s")
    assert [entry["text"] for entry in await ada.open()] == ["tea", "eggs"]


@pytest.mark.parametrize(
    "repeat,said,following",
    [
        ("daily", "every day", 24),
        ("weekdays", "every weekday", 24),
        ("weekly", "every Tuesday", 7 * 24),
        ("mon, Thursday", "every Monday and Thursday", 48),
        ("hourly", "every hour", 1),
        ("monthly", "every month on day 29", 31 * 24),
        ("yearly", "every year on 12-29", 365 * 24),
    ],
)
async def test_one_that_comes_again(
    ada: Chat, clock: Clock, scheduler: TaskSchedulerService, repeat: str, said: str, following: int
) -> None:
    """At nine in Nairobi, wherever the machine stands."""
    clock.time = SIX - timedelta(seconds=30)
    told = await ada.set(text="water the plants", at="2026-12-29T09:00", repeat=repeat)
    assert told["repeats"] == said
    first = next(iter(scheduler._active_tasks.values()))
    runs = [scheduler._next_time(first)]
    clock.time = runs[0] or SIX
    await scheduler._run_scheduled_task()
    assert len(_in_the_chat_of("ada")) == 1
    runs.append(scheduler._next_time(first))
    assert runs[0] is not None
    assert runs[1] is not None
    assert runs[0] == (SIX + timedelta(hours=48) if repeat.startswith("mon,") else SIX)
    after_that = 4 * 24 if repeat.startswith("mon,") else following
    assert runs[1] - runs[0] == timedelta(hours=after_that)


async def test_nine_stays_nine_when_the_clocks_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    berlin, run = ZoneInfo("Europe/Berlin"), datetime(2027, 3, 26, 12, tzinfo=timezone.utc)
    hours = []
    for _ in range(4):
        run = next_run("0 9 * * *", run, berlin)
        hours.append((run.hour, run.astimezone(berlin).hour))
    assert hours == [(8, 9), (7, 9), (7, 9), (7, 9)]


async def test_what_cannot_repeat(ada: Chat) -> None:
    assert "days such as 'mon,thu'" in await ada.refused(text="x", at="18:00", repeat="fortnightly")


async def test_changing_one_keeps_what_was_not_said(ada: Chat) -> None:
    await ada.set(text="call the dentist", at="18:00")
    moved = await ada.set(text="", at="19:30", instead_of="dentist")
    assert moved["text"] == "call the dentist"
    assert moved["comes"].startswith("Tuesday 2026-12-29 19:30")
    renamed = await ada.set(text="call the doctor", instead_of=moved["id"])
    assert renamed["comes"].startswith("Tuesday 2026-12-29 19:30")
    assert renamed["instead_of"] == "call the dentist"
    assert [entry["text"] for entry in await ada.open()] == ["call the doctor"]

    await ada.set(text="run", at="07:00", repeat="mon,thu")
    later = await ada.set(text="run", at="08:15", instead_of="run")
    assert later["repeats"] == "every Monday and Thursday"
    assert "08:15" in later["comes"]
    once = await ada.set(text="run", at="08:15", repeat="once", instead_of="run")
    assert "repeats" not in once
    assert len(await ada.open()) == 2


async def test_cancelling(ada: Chat) -> None:
    for text in ("eggs", "egg salad", "Café"):
        await ada.set(text=text, in_minutes=5)
    unsure = (await ada.uses("cancel_reminder", which="egg")).data
    assert "Which one?" in unsure["result"]
    assert len(unsure["reminders"]) == 2
    assert len(await ada.open()) == 3
    assert (await ada.uses("cancel_reminder", which="eggs")).data == {"cancelled": ["eggs"]}
    assert (await ada.uses("cancel_reminder", which="cafe")).data == {"cancelled": ["Café"]}
    assert "Open are: 'egg salad'." in await ada.refused("cancel_reminder", which="nonsense")
    assert (await ada.uses("cancel_reminder", which="all")).data == {"cancelled": ["egg salad"]}
    assert (await ada.uses("list_reminders")).data == {"reminders": [], "result": "None is open."}


async def test_everybody_has_their_own(ada: Chat, tools: CoreToolService, clock: Clock) -> None:
    """Whose they are is read from the task: another chat's name among the parameters changes nothing."""
    ben = Chat(tools, clock, "ben")
    hers = await ada.set(text="surprise party for ben", in_minutes=5)
    assert await ben.open() == []
    assert (await ben.uses("cancel_reminder", which="all")).data == {"cancelled": []}
    for which in (hers["id"], "surprise"):
        assert (await ben.refused("cancel_reminder", which=which)).endswith("Open are: none.")
    assert [entry["text"] for entry in await ada.open()] == ["surprise party for ben"]
    assert (await ben.uses("set_reminder", text="x", in_minutes=1, instead_of=hers["id"])).success is False


async def test_nobody_asked(tools: CoreToolService, clock: Clock) -> None:
    assert "nobody to remind" in await Chat(tools, clock, None).refused(text="x", in_minutes=5)
    result = await tools.execute_tool("set_reminder", {"text": "x", "in_minutes": 5})
    assert not result.success


async def test_not_without_end(ada: Chat) -> None:
    for i in range(50):
        await ada.set(text=f"number {i}", in_minutes=5)
    assert "50 open already" in await ada.refused(text="one more", in_minutes=5)
    await ada.set(text="changed", instead_of="number 49")  # one goes when one comes


async def test_a_restart_loses_none_and_keeps_whose_clock_it_goes_by(
    ada: Chat, clock: Clock, scheduler: TaskSchedulerService
) -> None:
    await ada.set(text="water the plants", at="09:30", repeat="daily")
    await ada.set(text="eggs", in_minutes=10)
    again = TaskSchedulerService(
        db_path=":memory:", time_service=clock, store_path=scheduler._store_path  # type: ignore[arg-type]
    )
    await again._load_active_tasks()
    assert {task.name: task.timezone for task in again._active_tasks.values()} == {
        "water the plants": "Africa/Nairobi",
        "eggs": "Africa/Nairobi",
    }
    clock.time = SIX + timedelta(hours=2)
    await again._run_scheduled_task()
    plants, eggs = sorted(_in_the_chat_of("ada"), key=lambda asked: "eggs" in asked)
    assert "eggs" in eggs
    assert "it is late" in eggs
    assert "water the plants" in plants


async def test_without_a_place_the_clock_of_the_machine_counts(ada: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_USER_TIMEZONE")
    assert (await ada.set(text="x", at="18:00"))["comes"] == "Tuesday 2026-12-29 18:00, in 17 h 0 min"


async def test_a_timer_of_a_quarter_second_does_not_take_a_minute(tmp_path: Path, monkeypatch: Any) -> None:
    """The scheduler looked once a minute, so a timer came up to a minute late."""

    class RealClock(Clock):
        def now(self) -> datetime:
            return datetime.now(timezone.utc)

    service = TaskSchedulerService(db_path=":memory:", time_service=RealClock())  # type: ignore[arg-type]
    fired: List[float] = []
    start = time.monotonic()

    async def trigger(task: Any) -> None:
        fired.append(time.monotonic() - start)
        await service.cancel_task(task.task_id)

    monkeypatch.setattr(service, "_trigger_task", trigger)
    await service.start()
    try:
        await asyncio.sleep(0.05)  # it has looked once and waits
        await service.schedule_task(
            "x", "x", "x", "x", defer_until=(RealClock().now() + timedelta(seconds=0.25)).isoformat()
        )
        await asyncio.sleep(0.6)
    finally:
        await service.stop()
    assert len(fired) == 1
    assert fired[0] < 0.55


async def test_what_is_held_does_not_keep_the_scheduler_busy(clock: Clock) -> None:
    """Under a halt a due task stays due. Waiting for "the next one" must not mean not waiting at all."""
    service = TaskSchedulerService(db_path=":memory:", time_service=clock, check_interval_seconds=60)  # type: ignore[arg-type]
    await service.schedule_task("x", "x", "x", "x", defer_until=(SIX - timedelta(hours=1)).isoformat())
    waiting = service._wait_for_next_run()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(waiting, timeout=0.2)


def test_an_expression_from_the_app_is_told_as_it_is() -> None:
    assert repeats("*/15 8-18 * * *") == "*/15 8-18 * * *"
    assert repeats("0 9 * * 0,6") == "every Saturday and Sunday"


def test_the_assistant_sees_the_persons_own_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    line = "  Africa/Nairobi (where the person lives): Tuesday 2026-12-29T09:00:00+03:00"
    assert _where_the_person_lives("2026-12-29T06:00:00+00:00") == line
    assert _where_the_person_lives("not a time") == ""
    monkeypatch.setenv("CIRIS_USER_TIMEZONE", "Nowhere/Land")
    assert _where_the_person_lives("2026-12-29T06:00:00+00:00") == ""
    monkeypatch.delenv("CIRIS_USER_TIMEZONE")
    assert _where_the_person_lives("2026-12-29T06:00:00+00:00") == ""
