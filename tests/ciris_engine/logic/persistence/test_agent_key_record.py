"""The agent writes its own key record when its engine starts; a failure is an error, never silence."""

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

from ciris_engine.logic.persistence.db import core

_REAL_PAUSES = core.AGENT_KEY_RETRY_PAUSES  # read before the fixture below shortens them


@pytest.fixture(autouse=True)
def _no_inherited_end(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(core.IDENTITY_TTL_ENV, raising=False)
    monkeypatch.setattr(core, "AGENT_KEY_RETRY_PAUSES", (0.001, 0.001))  # the same three tries, without the wait
    core._agent_key_valid_until.cache_clear()
    yield
    core._agent_key_valid_until.cache_clear()


class _Engine:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list = []

    def register_self_federation_key(self, identity_type: str) -> str:
        self.calls.append(identity_type)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return str(self.outcome)


def test_the_record_is_written_with_identity_agent(caplog: pytest.LogCaptureFixture) -> None:
    engine = _Engine("urn:ietf:params:oauth:ckt:sha-256:abc")
    with caplog.at_level(logging.INFO, logger=core.logger.name):
        core._register_agent_key(engine)
    assert engine.calls == ["agent"]
    assert any("agent key record in place: urn:ietf" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "failure",
    [
        TypeError("register_self_federation_key() missing 1 required positional argument: 'identity_ref'"),
        ValueError("composite_signing_unavailable: no ML-DSA-65 half"),
        RuntimeError("store closed"),
    ],
)
def test_every_failure_is_logged_as_an_error_and_never_raised(failure: Exception, caplog: pytest.LogCaptureFixture) -> None:
    """A TypeError used to be read as "an older engine" and logged at DEBUG: the agent then ran with every
    signature reading verify_unknown_key and nothing said why. There is no older engine on 3.0."""
    with caplog.at_level(logging.DEBUG, logger=core.logger.name):
        core._register_agent_key(_Engine(failure))
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "was NOT written" in errors[0].getMessage() and type(failure).__name__ in errors[0].getMessage()


class _FailsAtFirst:
    """A store that refuses the write `times` times and then takes it."""

    def __init__(self, times: int, failure: Exception) -> None:
        self.left, self.failure, self.tries = times, failure, 0

    def register_self_federation_key(self, identity_type: str) -> str:
        self.tries += 1
        if self.left:
            self.left -= 1
            raise self.failure
        return "urn:ietf:params:oauth:ckt:sha-256:abc"


def test_a_write_that_fails_once_is_tried_again_and_the_record_stands(caplog: pytest.LogCaptureFixture) -> None:
    """At the first start the node comes up next and registers a key without a record as its own (#1551)."""
    engine = _FailsAtFirst(1, RuntimeError("database is locked"))
    with caplog.at_level(logging.DEBUG, logger=core.logger.name):
        core._register_agent_key(engine)
    assert engine.tries == 2
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("agent key record in place" in r.getMessage() for r in caplog.records)


def test_a_write_that_keeps_failing_is_tried_three_times_and_then_said_once() -> None:
    engine = _FailsAtFirst(99, RuntimeError("database is locked"))
    core._register_agent_key(engine)
    assert engine.tries == 3


def test_a_call_that_is_not_this_one_is_not_tried_again() -> None:
    engine = _FailsAtFirst(99, TypeError("missing 1 required positional argument"))
    core._register_agent_key(engine)
    assert engine.tries == 1


def test_the_real_pauses_are_short() -> None:
    """They are spent inside the start, before anything else may use the store."""
    assert len(_REAL_PAUSES) == 2 and sum(_REAL_PAUSES) <= 2.0


def test_an_engine_without_the_call_is_an_error_too(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=core.logger.name):
        core._register_agent_key(object())
    assert [r.levelno for r in caplog.records if "AGENT-KEY" in r.getMessage()] == [logging.ERROR]


NOW = datetime(2026, 12, 16, 12, 0, 0, 123456, tzinfo=timezone.utc)


@pytest.mark.parametrize("raw", [None, "", "  ", "a day", "-600", "86400.5", "\u00b2", str(365 * 86400), "9" * 5000])
def test_no_end_is_passed_when_none_usable_is_asked_for(raw: Optional[str]) -> None:
    """A year or more is refused by the store, and the agent would then have no key record at all."""
    assert core._identity_end(raw, NOW) is None


def test_the_end_is_now_plus_the_ttl_with_three_decimals() -> None:
    assert core._identity_end("86400", NOW) == "2026-12-17T12:00:00.123Z"
    assert core._identity_end("5", NOW) == "2026-12-16T12:10:00.123Z", "the floor is 600 s"


def test_an_end_on_a_whole_second_moves_one_millisecond() -> None:
    assert core._identity_end("600", NOW.replace(microsecond=999)) == "2026-12-16T12:10:00.001Z"


class _EndEngine:
    def __init__(self) -> None:
        self.calls: list = []

    def register_self_federation_key(self, identity_type: str, valid_until: Optional[str] = None) -> str:
        self.calls.append((identity_type, valid_until))
        return "ref"


def test_the_end_is_passed_and_is_the_same_for_the_whole_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(core.IDENTITY_TTL_ENV, "3600")
    engine = _EndEngine()
    core._register_agent_key(engine)
    core._register_agent_key(engine)
    assert engine.calls[0][0] == "agent" and engine.calls[0][1] is not None
    assert engine.calls[0] == engine.calls[1]


def test_the_real_store_takes_the_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Against the installed ciris-server: the written record ends when the test run asked, not in a year."""
    import os
    import sqlite3

    from ciris_engine.logic.persistence._substrate import Engine  # type: ignore[import-untyped]
    from tests.fixtures.database import _release_persist_engine

    monkeypatch.setenv(core.IDENTITY_TTL_ENV, "3600")
    (tmp_path / "ed").write_bytes(os.urandom(32))
    (tmp_path / "pq").write_bytes(os.urandom(32))
    db = tmp_path / "t.db"
    _release_persist_engine()
    engine = Engine(
        f"sqlite:///{db}",
        "k",
        local_key_id="k",
        local_key_path=str(tmp_path / "ed"),
        local_pqc_key_id="k-pqc",
        local_pqc_key_path=str(tmp_path / "pq"),
    )
    try:
        core._register_agent_key(engine)
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            ends = [r[0] for r in conn.execute("select valid_until from federation_keys")]
    finally:
        del engine
        _release_persist_engine()
    assert len(ends) == 1
    left = datetime.fromisoformat(ends[0].replace("Z", "+00:00")) - datetime.now(timezone.utc)
    assert timedelta(minutes=50) < left <= timedelta(hours=1, seconds=1)
