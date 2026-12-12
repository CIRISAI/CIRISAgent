"""The five-platform gate's "Stop everything" step: pressed through the client, judged from outside.

A gate is not trusted until it is shown to fail: the second test is an agent that keeps answering after the press.
"""

import asyncio
from typing import List

import pytest

from tools.qa_runner.modules.web_ui import stop_everything as se


class FakeApp:
    def __init__(self, tags: List[str]) -> None:
        self.tags = set(tags)
        self.clicked: List[str] = []

    async def click(self, tag: str) -> bool:
        self.clicked.append(tag)
        return tag in self.tags

    async def wait_for(self, tag: str, timeout: int) -> bool:
        return tag in self.tags

    async def is_present(self, tag: str) -> bool:
        return tag in self.tags


def _health(answers: List[str]):
    seen = iter(answers)
    last = [answers[-1]]

    async def read(api_base: str) -> str:
        return next(seen, last[0])

    return read


def _run(app: FakeApp, answers: List[str], deadline: float = 5.0) -> se.StopEverythingResult:
    return asyncio.run(
        se.press_stop_everything(
            "http://127.0.0.1:8080", app.click, app.wait_for, app.is_present, deadline_s=deadline, health=_health(answers)
        )
    )


def test_a_press_that_stops_the_agent_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(se.asyncio, "sleep", no_sleep)
    app = FakeApp([se.OPEN_TAG, se.CONFIRM_TAG, "state_stop_sent", "state_stop_stopped"])
    result = _run(app, ["200", "200", "ConnectError"])
    assert result.stopped and result.health_after == "ConnectError"
    assert result.sheet_outcome == "state_stop_stopped", "the sheet's final word wins over its interim one"
    assert app.clicked == [se.OPEN_TAG, se.CONFIRM_TAG]


def test_an_agent_that_keeps_answering_is_not_stopped() -> None:
    """Negative control: the button was pressed and nothing stopped."""
    app = FakeApp([se.OPEN_TAG, se.CONFIRM_TAG, "state_stop_not_confirmed"])
    result = _run(app, ["200"], deadline=1.5)
    assert not result.stopped and result.seconds_to_stop is None and result.health_after == "200"
    assert result.sheet_outcome == "state_stop_not_confirmed"


def test_no_running_agent_before_the_press_is_an_error_not_a_pass() -> None:
    with pytest.raises(RuntimeError, match="no running agent to stop"):
        _run(FakeApp([se.OPEN_TAG, se.CONFIRM_TAG]), ["ConnectError"])


def test_the_no_agent_sheet_on_a_running_agent_is_named() -> None:
    with pytest.raises(RuntimeError, match="stop_nothing_running"):
        _run(FakeApp([se.OPEN_TAG, se.NOTHING_RUNNING_TAG]), ["200"])


def test_a_missing_button_is_an_error() -> None:
    with pytest.raises(RuntimeError, match="btn_stop_everything could not be clicked"):
        _run(FakeApp([]), ["200"])


def test_a_sheet_that_says_stopped_while_the_agent_answers_is_still_a_failure() -> None:
    """The outside read decides: the app's own word is recorded, never trusted."""
    app = FakeApp([se.OPEN_TAG, se.CONFIRM_TAG, "state_stop_stopped"])
    result = _run(app, ["200"], deadline=1.5)
    assert not result.stopped and result.sheet_outcome == "state_stop_stopped"


def test_an_older_client_that_only_says_sent_still_passes_on_the_outside_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(se.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(se, "SHEET_READ_S", 0.05)
    result = _run(FakeApp([se.OPEN_TAG, se.CONFIRM_TAG, "state_stop_sent"]), ["200", "ConnectError"])
    assert result.stopped and result.sheet_outcome == "state_stop_sent"
