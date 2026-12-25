"""A repeating plan by the clock of the machine: nine is nine where the person is, and on phones too."""

import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from ciris_engine.logic.utils.cron import is_cron, next_run

THURSDAY = datetime(2026, 1, 1, 12, 0, 30)


@pytest.fixture
def zone(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("Windows takes its zone from the system alone")

    def be_in(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    before = os.environ.get("TZ")
    be_in("UTC")
    yield be_in
    monkeypatch.undo()
    assert os.environ.get("TZ") == before
    time.tzset()


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("0 9 * * *", datetime(2026, 1, 2, 9)),
        ("0 9 * * 1", datetime(2026, 1, 5, 9)),  # the app's "every Monday"
        ("0 */2 * * *", datetime(2026, 1, 1, 14)),  # the app's "every two hours"
        ("* * * * *", datetime(2026, 1, 1, 12, 1)),
        ("0 12 * * *", datetime(2026, 1, 2, 12)),  # 30 s ago is over
        ("*/20 8-10,17 * * *", datetime(2026, 1, 1, 17)),
        ("0 9 * * sun", datetime(2026, 1, 4, 9)),
        ("0 9 * * 7", datetime(2026, 1, 4, 9)),
        ("0 9 * * fri-sat", datetime(2026, 1, 2, 9)),
        ("30 6 1 mar *", datetime(2026, 3, 1, 6, 30)),
        ("0 0 31 * *", datetime(2026, 1, 31)),
        ("0 0 31 4-6 *", datetime(2026, 5, 31)),
        ("0 0 29 2 *", datetime(2028, 2, 29)),
        ("0 0 29 2/12 1", datetime(2026, 2, 2)),  # the 29th or a Monday
        ("0 0 13 * 5", datetime(2026, 1, 2)),  # the 13th or a Friday
        ("0 0 */15 * *", datetime(2026, 1, 16)),
        ("5/20 23 * * *", datetime(2026, 1, 1, 23, 5)),
    ],
)
def test_the_next_time(zone, expression: str, expected: datetime) -> None:
    assert next_run(expression, THURSDAY.replace(tzinfo=timezone.utc)) == expected.replace(tzinfo=timezone.utc)
    assert is_cron(expression)


@pytest.mark.parametrize(
    "expression",
    ["", "nine o'clock", "0 9 * *", "0 0 9 * * *", "60 * * * *", "0 24 * * *", "0 9 0 * *", "0 9 * 13 *", "0 9 * * 8",
     "5-1 * * * *", "*/0 * * * *", "0 9 * * funday", "-1 * * * *", "1,,2 * * * *", "0 0 30 2 *"],
)  # fmt: skip
def test_what_is_none(expression: str) -> None:
    assert not is_cron(expression)
    with pytest.raises(ValueError):
        next_run(expression, datetime.now(timezone.utc))


@pytest.mark.parametrize(
    "place, hour_in_utc", [("America/Chicago", 15), ("Asia/Tokyo", 0), ("Asia/Kolkata", 3), ("UTC", 9)]
)
def test_nine_is_nine_where_the_machine_stands(zone, place: str, hour_in_utc: int) -> None:
    zone(place)
    run = next_run("0 9 * * *", datetime(2026, 1, 1, 16, tzinfo=timezone.utc))
    assert run.hour == hour_in_utc
    assert (run.astimezone().hour, run.tzinfo) == (9, timezone.utc)


def test_nine_stays_nine_when_the_clocks_change(zone) -> None:
    zone("Europe/Berlin")
    run = datetime(2026, 3, 27, 12, tzinfo=timezone.utc)
    times = []
    for _ in range(4):
        run = next_run("0 9 * * *", run)
        times.append((run.day, run.hour))
    assert times == [(28, 8), (29, 7), (30, 7), (31, 7)]


def test_every_hour_of_the_night_the_clocks_change_comes_once(zone) -> None:
    zone("Europe/Berlin")
    run, seen = datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc), []
    for _ in range(4):
        run = next_run("0 * * * *", run)
        seen.append(run)
    assert seen == sorted(set(seen)) and seen[-1] - seen[0] == timedelta(hours=3)


def test_in_the_hour_that_comes_twice_nothing_runs_again_and_again(zone) -> None:
    """Planned in its second coming, the next time was one in its first: over, so due at every look."""
    zone("America/Chicago")
    now = datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc)  # midnight; the clocks go back at 07:00 UTC
    ran, last = [], now
    while now < datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc):
        if now >= next_run("*/15 * * * *", last):
            ran.append(now)
            last = now
        now += timedelta(minutes=1)
    assert len(ran) == len(set(ran)) and all(
        later - earlier >= timedelta(minutes=15) for earlier, later in zip(ran, ran[1:])
    )

    second_coming = datetime(2026, 11, 1, 7, 20, tzinfo=timezone.utc)
    assert next_run("*/15 * * * *", second_coming) == datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
