"""The opening of the store is bounded and says what it does (#937).

An agent once stood 15 minutes in Persist's constructor. Nothing was in the log, and docker said that it was running.
"""

import logging
import threading
import time
from typing import Callable

import pytest

from ciris_engine.logic.persistence.db import core
from ciris_engine.logic.persistence.models import graph as graph_persistence

STORE = "sqlite:////var/lib/ciris/ciris_engine.db"


def test_how_long_it_may_take(monkeypatch: pytest.MonkeyPatch) -> None:
    """After an update a full store on a slow phone takes minutes, and an app that gives up does not start."""
    monkeypatch.delenv(core.DB_INIT_TIMEOUT_ENV, raising=False)
    assert core._db_init_timeout_seconds() == core.DB_INIT_TIMEOUT_SECONDS >= 900
    monkeypatch.setenv(core.DB_INIT_TIMEOUT_ENV, "42")
    assert core._db_init_timeout_seconds() == 42.0
    monkeypatch.setenv(core.DB_INIT_TIMEOUT_ENV, "not-a-number")
    assert core._db_init_timeout_seconds() == core.DB_INIT_TIMEOUT_SECONDS


def _hangs(until: threading.Event) -> Callable[[], object]:
    def construct() -> object:
        until.wait(timeout=30)
        return object()

    return construct


def test_one_that_hangs_ends_the_start_and_is_told_of_meanwhile(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(core.DB_INIT_TIMEOUT_ENV, "0.3")
    monkeypatch.setattr(core, "DB_INIT_PROGRESS_INTERVAL_SECONDS", 0.05)
    release, started = threading.Event(), time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger=core.__name__):
            with pytest.raises(core.DatabaseInitializationTimeout) as told:
                core._construct_engine_bounded(_hangs(release), STORE)
    finally:
        release.set()

    assert time.monotonic() - started < 10
    assert STORE in str(told.value) and core.DB_INIT_TIMEOUT_ENV in str(told.value)
    said = [r.getMessage() for r in caplog.records if "phase=engine-construct" in r.getMessage()]
    assert len(said) > 1 and "still running after" in said[0]
    assert isinstance(told.value, TimeoutError)  # the initialization service may catch that


def test_it_gives_back_what_was_made_or_raises_what_went_wrong() -> None:
    made = object()
    assert core._construct_engine_bounded(lambda: made, STORE) is made

    def fails() -> object:
        raise RuntimeError("disk I/O error")

    with pytest.raises(RuntimeError, match="disk I/O error"):
        core._construct_engine_bounded(fails, STORE)


def test_zero_is_no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(core.DB_INIT_TIMEOUT_ENV, "0")
    monkeypatch.setattr(core, "DB_INIT_PROGRESS_INTERVAL_SECONDS", 0.02)

    def slow() -> str:
        time.sleep(0.1)
        return "engine"

    assert core._construct_engine_bounded(slow, STORE) == "engine"


def test_the_begin_the_end_and_a_failure_are_in_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(core, "_bootstrap_persist_engine", lambda db_path: None)
    with caplog.at_level(logging.INFO, logger=core.__name__):
        core.initialize_database("/var/lib/ciris/ciris_engine.db")
    assert "phase=bootstrap begin" in caplog.text and "phase=bootstrap complete" in caplog.text

    def times_out(db_path: str) -> None:
        raise core.DatabaseInitializationTimeout("simulated")

    monkeypatch.setattr(core, "_bootstrap_persist_engine", times_out)
    with caplog.at_level(logging.ERROR, logger=core.__name__), pytest.raises(core.DatabaseInitializationTimeout):
        core.initialize_database("/var/lib/ciris/ciris_engine.db")
    assert "phase=bootstrap FAILED" in caplog.text


@pytest.mark.parametrize(
    "platform, error, tries",
    [
        # Half an hour is gone by then, and a second try would take another.
        ("ios", core.DatabaseInitializationTimeout("the store is blocked"), 1),
        # An iPhone has one process: a lock that can't be taken is nobody else's.
        ("ios", RuntimeError("bootstrap flock: Operation not permitted (os error 1)"), 2),
        ("ios", RuntimeError("database is locked"), 2),
        # Elsewhere it is another agent's, and this one has to stay out.
        ("linux", RuntimeError("database is locked"), 1),
        ("ios", RuntimeError("disk I/O error"), 1),
    ],
)
def test_who_gets_a_second_try(monkeypatch: pytest.MonkeyPatch, platform: str, error: Exception, tries: int) -> None:
    tried: list[str] = []

    def refuses(construct: object, dsn: str, bump_stack: bool = False) -> object:
        tried.append(dsn)
        raise error

    monkeypatch.setattr(core.sys, "platform", platform)
    monkeypatch.setattr(core, "_construct_engine_bounded", refuses)
    monkeypatch.setattr(graph_persistence, "_engine", None)
    monkeypatch.setattr(graph_persistence, "_engine_dsn", None)
    with pytest.raises(type(error)):
        # Never opened (the patch raises first), so the path need not exist.
        core._bootstrap_persist_engine("/var/lib/ciris/ciris_engine.db")
    assert tried == [STORE] * tries
