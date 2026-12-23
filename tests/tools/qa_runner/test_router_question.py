"""A run must get past the question about the router's port, and must never say yes to it."""

from typing import Dict, List, Optional

import pytest

from tools.qa_runner import harness_screen
from tools.qa_runner.harness_screen import ROUTER_NOT_NOW, ROUTER_YES, ROUTER_YES_ENV, AutomationScreen, ScreenError


class FakeApp(AutomationScreen):
    """An app that draws the question over its page until it is answered."""

    def __init__(self, asks: bool, stuck: bool = False) -> None:
        super().__init__()
        self.asks, self.stuck = asks, stuck
        self.pressed: List[str] = []

    def _call(self, method: str, route: str, body: Optional[Dict[str, object]] = None):  # type: ignore[no-untyped-def, override]
        if route == "/click":
            tag = str((body or {})["testTag"])
            if tag == ROUTER_NOT_NOW:
                if self.stuck:
                    raise ScreenError("not pressable yet")
                self.asks = False
            self.pressed.append(tag)
            return {"success": True}
        over = [{"testTag": t} for t in (ROUTER_NOT_NOW, *sorted(ROUTER_YES))] if self.asks else []
        return {"elements": [{"testTag": "btn_stop_everything"}, *over]}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_screen.time, "sleep", lambda s: None)
    monkeypatch.delenv(ROUTER_YES_ENV, raising=False)


def test_the_question_is_answered_not_now() -> None:
    app = FakeApp(asks=True)
    assert [e.test_tag for e in app.tree()] == ["btn_stop_everything"]
    assert app.pressed == [ROUTER_NOT_NOW]


def test_nothing_is_pressed_where_nothing_is_asked() -> None:
    app = FakeApp(asks=False)
    app.tree()
    assert app.pressed == []


def test_a_question_that_cannot_be_pressed_yet_is_no_error() -> None:
    assert ROUTER_NOT_NOW in [e.test_tag for e in FakeApp(asks=True, stuck=True).tree()]


@pytest.mark.parametrize("tag", sorted(ROUTER_YES))
def test_yes_is_refused_unless_the_run_is_for_that(tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FakeApp(asks=True)
    with pytest.raises(ScreenError, match="opens a port on the router"):
        app.click(tag)
    assert app.pressed == []
    monkeypatch.setenv(ROUTER_YES_ENV, "1")
    app.click(tag)
    assert app.pressed == [tag]
