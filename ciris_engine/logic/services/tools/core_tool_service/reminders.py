"""Reminders and timers: "remind me at six", "ten minutes for the eggs", "every Monday and Thursday at eight".

They are tasks a person plans, like those from the app's own screen, and live in the same scheduler: a restart loses
none, and one whose hour passed meanwhile comes late and says so. At its hour it becomes a task in the chat it was asked
for in, and the assistant answers there as to any other request.

Whose they are is read from the task that asks, never from what the model writes. Everybody sees and changes their own.
"""

import logging
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Callable, List, NamedTuple, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ciris_engine.logic.utils.cron import next_run
from ciris_engine.logic.utils.location_utils import get_user_location
from ciris_engine.logic.utils.places import plain
from ciris_engine.schemas.adapters.tools import ToolDMAGuidance, ToolInfo, ToolParameterSchema, ToolResult
from ciris_engine.schemas.runtime.extended import ScheduledTaskInfo
from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.logic.services.lifecycle.scheduler import TaskSchedulerService

logger = logging.getLogger(__name__)

_MOST_OPEN = 50
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")

SET, LIST, CANCEL = "set_reminder", "list_reminders", "cancel_reminder"

TOOLS = {
    SET: ToolInfo(
        name=SET,
        description="Set a reminder or a timer. At its time the person gets a message in this chat",
        parameters=ToolParameterSchema(
            type="object",
            properties={
                "text": {"type": "string", "description": "What to remind them of, in their own words"},
                "in_minutes": {"type": "number", "description": "For a timer: minutes from now. 0.5 is half a minute"},
                "at": {
                    "type": "string",
                    "description": "Instead: when, by the person's own clock. YYYY-MM-DDTHH:MM, or HH:MM for the next time "
                    "it is that late",
                },
                "repeat": {
                    "type": "string",
                    "description": "Only for one that comes again: hourly, daily, weekdays, weekends, weekly, monthly, "
                    "yearly, or days such as 'mon,thu'",
                },
                "instead_of": {
                    "type": "string",
                    "description": "To change one: its id, or words of it. What isn't given stays as it was",
                },
            },
            required=["text"],
        ),
        category="reminders",
        when_to_use="'Remind me ...', 'set a timer', 'wake me', or to move or change one that is set",
        dma_guidance=ToolDMAGuidance(
            ethical_considerations="Tell the person the time that comes back, so a mistake shows. It comes only while "
            "the assistant is running: say so when something important depends on it."
        ),
    ),
    LIST: ToolInfo(
        name=LIST,
        description="The person's open reminders and timers, with the time each comes",
        parameters=ToolParameterSchema(type="object", properties={}, required=[]),
        category="reminders",
        when_to_use="What reminders do I have, how long does my timer still run",
    ),
    CANCEL: ToolInfo(
        name=CANCEL,
        description="Cancel a reminder or a timer of the person's",
        parameters=ToolParameterSchema(
            type="object",
            properties={"which": {"type": "string", "description": "Its id, words of it, or 'all'"}},
            required=["which"],
        ),
        category="reminders",
        when_to_use="Forget the reminder, stop the timer",
    ),
}


class _Asks(NamedTuple):
    user_id: str
    channel_id: str


class _No(Exception):
    """Why it can't be done, for the assistant to pass on or to put right."""


class _When(NamedTuple):
    once: Optional[datetime]
    cron: Optional[str]


def _who_asks(params: JSONDict) -> _Asks:
    """The person whose request is being worked on, and their chat. The tool handler names the task, not the model."""
    from ciris_engine.logic.persistence import get_task_by_id_any_occurrence

    task = get_task_by_id_any_occurrence(str(params.get("task_id") or ""))
    user_id = getattr(getattr(task, "context", None), "user_id", None)
    channel_id = getattr(task, "channel_id", None)
    if not user_id or not channel_id:
        raise _No("Nobody in a chat asked for this, so there is nobody to remind.")
    return _Asks(str(user_id), str(channel_id))


def _own_zone() -> Optional[ZoneInfo]:
    """The person's time zone; None where they haven't said where they live, and then the machine's clock counts."""
    try:
        return ZoneInfo(get_user_location().timezone or "")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _read_time(text: str, now: datetime, zone: Optional[tzinfo]) -> datetime:
    here = now.astimezone(zone)
    if match := re.fullmatch(r"(\d{1,2}):(\d{2})", text):
        hour, minute = int(match[1]), int(match[2])
        if hour > 23 or minute > 59:
            raise _No(f"{text} is no time of the day.")
        when = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return when if when > here else when + timedelta(days=1)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise _No(f"'{text}' is no time. Write it as YYYY-MM-DDTHH:MM, such as {here:%Y-%m-%dT18:00}.") from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=zone) if zone is not None else when.astimezone()
    if when <= now:
        raise _No(f"That time is over: it is {here:%A %Y-%m-%d %H:%M} where the person lives.")
    return when


def _cron(repeat: str, first: datetime) -> str:
    at, day = f"{first.minute} {first.hour}", first.isoweekday() % 7
    known = {
        "hourly": f"{first.minute} * * * *",
        "daily": f"{at} * * *",
        "weekdays": f"{at} * * 1-5",
        "weekends": f"{at} * * 0,6",
        "weekly": f"{at} * * {day}",
        "monthly": f"{at} {first.day} * *",
        "yearly": f"{at} {first.day} {first.month} *",
    }
    if repeat in known:
        return known[repeat]
    days = [word[:3] for word in re.split(r"[^a-z]+", repeat) if word]
    if not days or any(day_name not in _DAYS for day_name in days):
        raise _No(f"'{repeat}' is none of {', '.join(known)}, nor days such as 'mon,thu'.")
    return f"{at} * * {','.join(str(i) for i, name in enumerate(_DAYS) if name in days)}"


def repeats(cron: str) -> str:
    """ "every Monday and Thursday", for the kinds that are made here; the expression itself for any other."""
    fields = cron.split()
    if len(fields) != 5:
        return cron
    minute, hour, day, month, weekday = fields
    if hour == day == month == weekday == "*" and minute.isdigit():
        return "every hour"
    if not (minute.isdigit() and hour.isdigit()):
        return cron
    if day == month == "*":
        named = {"*": "every day", "1-5": "every weekday", "0,6": "every Saturday and Sunday"}
        if weekday in named:
            return named[weekday]
        if re.fullmatch(r"[0-6](,[0-6])*", weekday):
            return "every " + " and ".join(_DAY_NAMES[int(number)] for number in weekday.split(","))
    if weekday == "*" and day.isdigit():
        return f"every month on day {day}" if month == "*" else f"every year on {int(month):02d}-{int(day):02d}"
    return cron


def _in(until: timedelta) -> str:
    seconds = max(0, round(until.total_seconds()))
    if seconds < 90:
        return f"in {seconds} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"in {minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"in {hours} h {minutes} min" if hours < 48 else f"in {hours // 24} days"


class Reminders:
    """The three tools, over the scheduler."""

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self.scheduler: Optional["TaskSchedulerService"] = None

    async def run(self, tool: str, params: JSONDict) -> ToolResult:
        try:
            who = _who_asks(params)
            if tool == SET:
                return ToolResult(success=True, data=await self._set(who, params))
            if tool == CANCEL:
                return ToolResult(success=True, data=await self._cancel(who, str(params.get("which") or "")))
            return ToolResult(success=True, data=self._all(await self._of(who)))
        except _No as refusal:
            return ToolResult(success=False, error=str(refusal))

    @property
    def _tasks(self) -> "TaskSchedulerService":
        if self.scheduler is None:
            raise _No("The scheduler isn't running, so no reminder can be set or read.")
        return self.scheduler

    # --- What they are told

    def _next(self, task: ScheduledTaskInfo) -> Optional[datetime]:
        if task.schedule_cron:
            try:
                return next_run(task.schedule_cron, self._now(), ZoneInfo(task.timezone) if task.timezone else None)
            except (ValueError, ZoneInfoNotFoundError, OSError):
                return None
        return datetime.fromisoformat(task.defer_until) if task.defer_until else None

    def _told(self, task: ScheduledTaskInfo) -> JSONDict:
        told: JSONDict = {"id": task.task_id, "text": task.name}
        when = self._next(task)
        if when is not None:
            now, there = self._now(), when.astimezone(_own_zone())
            seconds = (
                f"{there:%A %Y-%m-%d %H:%M:%S}" if when - now < timedelta(hours=1) else f"{there:%A %Y-%m-%d %H:%M}"
            )
            told["comes"] = f"{seconds}, {_in(when - now)}"
        if task.schedule_cron:
            told["repeats"] = repeats(task.schedule_cron)
        return told

    def _all(self, tasks: List[ScheduledTaskInfo]) -> JSONDict:
        open_ones: List[JSONDict] = [self._told(task) for task in tasks]
        return {"reminders": list(open_ones)} if open_ones else {"reminders": [], "result": "None is open."}

    # --- Finding, setting, cancelling

    async def _of(self, who: _Asks) -> List[ScheduledTaskInfo]:
        """The person's own that are still to come, the next one first."""
        far = datetime.max.replace(tzinfo=timezone.utc)
        own = [task for task in await self._tasks.get_scheduled_tasks() if task.user_id == who.user_id]
        return sorted((task for task in own if task.status != "FAILED"), key=lambda task: self._next(task) or far)

    async def _meant(self, who: _Asks, which: str) -> List[ScheduledTaskInfo]:
        """The one of that id, else those with these words in them."""
        own = await self._of(who)
        words = plain(which)
        if not words:
            raise _No("Which one? Give its id or words of it.")
        found = [task for task in own if task.task_id == which.strip()]
        found = found or [task for task in own if plain(task.name) == words]
        found = found or [task for task in own if words in plain(task.name)]
        if not found:
            names = "; ".join(f"'{task.name}'" for task in own[:10]) or "none"
            raise _No(f"No open reminder is called '{which}'. Open are: {names}.")
        return found

    async def _cancel(self, who: _Asks, which: str) -> JSONDict:
        everything = plain(which) in ("all", "*")
        meant = await self._of(who) if everything else await self._meant(who, which)
        if len(meant) > 1 and not everything:
            return {"result": "Several are meant. Which one?", **self._all(meant)}
        cancelled = [task.name for task in meant if await self._tasks.cancel_task(task.task_id)]
        return {"cancelled": list(cancelled)}

    def _first_time(
        self, params: JSONDict, before: Optional[ScheduledTaskInfo], zone: Optional[ZoneInfo]
    ) -> Optional[datetime]:
        """When it is first due: in so many minutes, at a time, or when the one it replaces was."""
        now, minutes, at = self._now(), params.get("in_minutes"), str(params.get("at") or "").strip()
        if minutes not in (None, ""):
            try:
                first = now + timedelta(minutes=float(str(minutes)))
            except (ValueError, OverflowError):
                raise _No(f"'{minutes}' is no number of minutes.") from None
            if first <= now:
                raise _No("A timer runs for more than no time.")
            return first
        if at:
            return _read_time(at, now, zone)
        if before is not None:
            return self._next(before)
        return None

    def _when(self, params: JSONDict, before: Optional[ScheduledTaskInfo], zone: Optional[ZoneInfo]) -> _When:
        minutes, at = params.get("in_minutes"), str(params.get("at") or "").strip()
        repeat = str(params.get("repeat") or "").strip().lower()
        first = self._first_time(params, before, zone)
        if first is None:
            raise _No("When? Give 'in_minutes', or 'at' as YYYY-MM-DDTHH:MM.")
        if repeat and repeat not in ("no", "none", "never", "once"):
            return _When(None, _cron(repeat, first.astimezone(zone)))
        if before is not None and before.schedule_cron and not repeat:
            if minutes in (None, "") and not at:
                return _When(None, before.schedule_cron)
            local = first.astimezone(zone)
            return _When(None, " ".join([str(local.minute), str(local.hour), *before.schedule_cron.split()[2:]]))
        return _When(first, None)

    async def _set(self, who: _Asks, params: JSONDict) -> JSONDict:
        which = str(params.get("instead_of") or "").strip()
        before: Optional[ScheduledTaskInfo] = None
        if which:
            meant = await self._meant(who, which)
            if len(meant) > 1:
                return {"result": "Several are meant. Which one is to be changed?", **self._all(meant)}
            before = meant[0]
        elif len(await self._of(who)) >= _MOST_OPEN:
            raise _No(f"There are {_MOST_OPEN} open already. Cancel some first.")
        text = " ".join(str(params.get("text") or "").split())[:500] or (before.name if before else "")
        if not text:
            raise _No("What is the reminder about? Say it in 'text'.")
        zone = _own_zone()
        once, cron = self._when(params, before, zone)
        task = await self._tasks.schedule_task(
            name=text,
            goal_description="to be reminded at this time",
            trigger_prompt=f"Remind me now, in a sentence or two: {text}",
            origin_thought_id=str(params.get("task_id")),
            defer_until=once.astimezone(timezone.utc).isoformat() if once else None,
            schedule_cron=cron,
            channel_id=who.channel_id,
            user_id=who.user_id,
            zone=zone.key if zone is not None else None,
        )
        told = next(self._told(t) for t in await self._tasks.get_scheduled_tasks() if t.task_id == task.task_id)
        if before is not None:
            await self._tasks.cancel_task(before.task_id)
            told["instead_of"] = before.name
        return told


__all__ = ["CANCEL", "LIST", "Reminders", "SET", "TOOLS", "repeats"]
