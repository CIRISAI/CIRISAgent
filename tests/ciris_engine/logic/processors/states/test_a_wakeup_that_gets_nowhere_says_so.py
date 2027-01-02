"""A wakeup that stops getting anywhere is called out, once (CIRISAgent#1069).

The counter behind it had no test. It was renamed because its name differed from the limit's only by its letters'
case (SonarCloud python:S1845), and a rename with no test is a rename nobody checked.
"""

import logging
from types import SimpleNamespace
from typing import List

import pytest

from ciris_engine.logic.processors.states.wakeup_processor import WakeupProcessor

LIMIT = WakeupProcessor._STALL_ROUNDS


def _processor() -> SimpleNamespace:
    """What the method reads of a processor: its step tasks and the limit."""
    return SimpleNamespace(wakeup_tasks=[], _STALL_ROUNDS=LIMIT)


def _rounds(processor: SimpleNamespace, count: int, processed: int = 0, first: int = 1) -> None:
    for round_number in range(first, first + count):
        WakeupProcessor._note_wakeup_progress(processor, round_number, processed)  # type: ignore[arg-type]


def _said(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [r.getMessage() for r in caplog.records if "WAKEUP IS NOT PROGRESSING" in r.getMessage()]


def test_below_the_limit_nothing_is_said(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        _rounds(_processor(), LIMIT - 1)
    assert _said(caplog) == []


def test_at_the_limit_it_is_said_once_and_not_again(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        _rounds(_processor(), LIMIT + 25)
    said = _said(caplog)
    assert len(said) == 1
    assert f"{LIMIT} consecutive rounds" in said[0] and f"(round {LIMIT})" in said[0]


def test_a_round_that_processed_something_starts_the_count_anew(caplog: pytest.LogCaptureFixture) -> None:
    processor = _processor()
    with caplog.at_level(logging.ERROR):
        _rounds(processor, LIMIT - 1)
        _rounds(processor, 1, processed=1, first=LIMIT)
        _rounds(processor, LIMIT - 1, first=LIMIT + 1)
    assert _said(caplog) == []


def test_after_progress_a_new_stall_is_said_again(caplog: pytest.LogCaptureFixture) -> None:
    processor = _processor()
    with caplog.at_level(logging.ERROR):
        _rounds(processor, LIMIT)
        _rounds(processor, 1, processed=2, first=LIMIT + 1)
        _rounds(processor, LIMIT, first=LIMIT + 2)
    assert len(_said(caplog)) == 2
