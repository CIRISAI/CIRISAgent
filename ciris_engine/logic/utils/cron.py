"""When a repeating plan runs next: a cron expression of five fields, by the clock of the person or of the machine.

"0 9 * * *" is nine in the morning where the person is. The times in between are kept in UTC, so it was three in the
morning in Chicago. Phones had no library for it at all, and called every repeating plan invalid. The five fields are
simple enough to need none: minute, hour, day of the month, month, day of the week, each of them `*`, a number, a range
`1-5`, a step `*/2`, or several of these with commas; months and weekdays by name as well.
"""

from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Set

_MONTHS = {name: i for i, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_DAYS = {name: i for i, name in enumerate("sun mon tue wed thu fri sat".split())}
#: Feb 29 on a given weekday comes back after 28 years at most, and after 40 around a year like 2100.
_LOOK_AHEAD = timedelta(days=41 * 366)


class _Cron(NamedTuple):
    minutes: List[int]
    hours: List[int]
    days: FrozenSet[int]
    months: FrozenSet[int]
    weekdays: FrozenSet[int]
    #: Both kinds of day are named: then either is enough, as cron has always had it.
    either_day: bool

    def has_day(self, day: datetime) -> bool:
        in_month, in_week = day.day in self.days, day.isoweekday() % 7 in self.weekdays
        return day.month in self.months and ((in_month or in_week) if self.either_day else (in_month and in_week))


def _numbers(field: str, low: int, high: int, names: Dict[str, int]) -> List[int]:
    found: Set[int] = set()
    for part in field.lower().split(","):
        span, slash, step = part.partition("/")
        first, dash, last = (str(low), "-", str(high)) if span == "*" else span.partition("-")
        start = names[first] if first in names else int(first)
        if dash:
            end = names[last] if last in names else int(last)
        else:
            end = high if slash else start
        every = int(step) if slash else 1
        if not (low <= start <= end <= high and every > 0):
            raise ValueError(f"{part!r} is not between {low} and {high}")
        found.update(range(start, end + 1, every))
    return sorted(found)


@lru_cache(maxsize=256)
def _read(expression: str) -> _Cron:
    fields: Sequence[str] = expression.split()
    if len(fields) != 5:
        raise ValueError(f"a cron expression has five fields, this one has {len(fields)}")
    minute, hour, day, month, weekday = fields
    return _Cron(
        minutes=_numbers(minute, 0, 59, {}),
        hours=_numbers(hour, 0, 23, {}),
        days=frozenset(_numbers(day, 1, 31, {})),
        months=frozenset(_numbers(month, 1, 12, _MONTHS)),
        weekdays=frozenset(d % 7 for d in _numbers(weekday, 0, 7, _DAYS)),  # 7 is Sunday too
        either_day=not day.startswith("*") and not weekday.startswith("*"),
    )


def next_run(expression: str, after: datetime, zone: Optional[tzinfo] = None) -> datetime:
    """The first time after `after`, in UTC, by the clock of `zone`, or of this machine when none is named.

    ValueError when it isn't a cron expression or its day never comes.
    """
    cron = _read(expression)
    local = after.astimezone(zone).replace(tzinfo=None)
    day, limit = local.replace(hour=0, minute=0, second=0, microsecond=0), local + _LOOK_AHEAD
    while day < limit:
        if cron.has_day(day):
            for hour in cron.hours:
                for minute in cron.minutes:
                    if (run := day.replace(hour=hour, minute=minute)) <= local:
                        continue
                    # By the rules of the place, so nine stays nine when the clocks change. In the hour that comes twice
                    # in autumn a time means its first coming, and that can be over: then it is the next one.
                    if (moment := run.replace(tzinfo=zone).astimezone(timezone.utc)) > after:
                        return moment
        day += timedelta(days=1)
    raise ValueError(f"{expression!r} names a day that never comes")


def is_cron(expression: str) -> bool:
    """Whether a plan can be made with it."""
    try:
        next_run(expression, datetime.now(timezone.utc))
    except ValueError:
        return False
    return True
