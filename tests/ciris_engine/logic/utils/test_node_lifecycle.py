"""The phone tells its node to sleep and to wake (ciris_engine.logic.utils.node_lifecycle).

The node's rules, each held here against a fake `ciris_server`:
a wake only after a sleep; a wake after EVERY sleep, including one that raised;
one call at a time, in the order asked; nothing here ever raises into the host.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from ciris_engine.logic.utils import node_lifecycle as nl
from ciris_engine.schemas.runtime.node_lifecycle import NodeLifecycleAction

ROOT = Path(__file__).resolve().parents[4]

#: What ciris-server 0.6.11's enter_background answers on a node with nothing running.
REPORT = {
    "drained": True,
    "still_in_pass": 0,
    "waited_ms": 12,
    "transport_suspended": True,
    "transport": "suspended",
    "calls_left": 0,
}


class FakeNode:
    """`ciris_server`, as far as the lifecycle goes: it records every call and tracks its phase."""

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.phase = "foreground"
        self.background_raises: BaseException | None = None
        self.foreground_raises: BaseException | None = None
        self.report = dict(REPORT)
        self.hold_s = 0.0
        self.in_call = 0
        self.overlapped = False

    def enter_background(self, deadline_secs: float = 5.0) -> dict:
        self._enter()
        try:
            self.calls.append(f"background:{deadline_secs}")
            if self.background_raises is not None:
                raise self.background_raises
            time.sleep(self.hold_s)
            self.phase = "background"
            return dict(self.report)
        finally:
            self._leave()

    def enter_foreground(self) -> None:
        self._enter()
        try:
            self.calls.append("foreground")
            if self.foreground_raises is not None:
                raise self.foreground_raises
            self.phase = "foreground"
        finally:
            self._leave()

    def lifecycle_phase(self) -> str:
        return self.phase

    def _enter(self) -> None:
        self.in_call += 1
        if self.in_call > 1:
            self.overlapped = True

    def _leave(self) -> None:
        self.in_call -= 1


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> FakeNode:
    fake = FakeNode()
    monkeypatch.setitem(sys.modules, "ciris_server", fake)
    monkeypatch.setattr(nl, "_sleep_requested", False)
    return fake


def test_sleep_calls_the_node_with_the_deadline_and_reports_its_answer(node: FakeNode) -> None:
    result = nl.sleep_node(5.0, "host:android")
    assert node.calls == ["background:5.0"]
    assert (result.action, result.called, result.ok) == (NodeLifecycleAction.BACKGROUND, True, True)
    assert result.phase == "background"
    assert (result.drained, result.still_in_pass, result.waited_ms) == (True, 0, 12)
    assert (result.transport_suspended, result.transport, result.calls_left) == (True, "suspended", 0)
    assert nl.sleep_was_requested()


def test_a_wake_with_no_sleep_before_it_calls_nothing(node: FakeNode) -> None:
    result = nl.wake_node("host:android")
    assert node.calls == []
    assert (result.called, result.ok, result.skipped) == (False, True, "no_sleep_before")


def test_sleep_then_wake_calls_each_once_in_that_order(node: FakeNode) -> None:
    nl.sleep_node(5.0)
    woke = nl.wake_node()
    assert node.calls == ["background:5.0", "foreground"]
    assert (woke.called, woke.ok, woke.phase) == (True, True, "foreground")
    assert not nl.sleep_was_requested()
    # and the second return to the foreground, with no sleep in between, calls nothing
    assert nl.wake_node().skipped == "no_sleep_before"
    assert node.calls == ["background:5.0", "foreground"]


def test_a_sleep_that_raises_is_logged_with_its_type_and_still_followed_by_the_wake(
    node: FakeNode, caplog: pytest.LogCaptureFixture
) -> None:
    node.background_raises = RuntimeError("mesh would not suspend")
    with caplog.at_level("WARNING"):
        result = nl.sleep_node(5.0, "host:android")
    assert (result.called, result.ok) == (False, False)
    assert result.error == "RuntimeError: mesh would not suspend"
    assert "RuntimeError" in caplog.text
    # the node may be half asleep: the wake must go out
    assert nl.wake_node().called is True
    assert node.calls == ["background:5.0", "foreground"]


def test_a_wake_that_raises_is_tried_again_on_the_next_return(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    nl.sleep_node(5.0)
    node.foreground_raises = OSError("link down")
    with caplog.at_level("WARNING"):
        failed = nl.wake_node()
    assert (failed.ok, failed.error) == (False, "OSError: link down")
    assert "OSError" in caplog.text
    assert nl.sleep_was_requested()
    node.foreground_raises = None
    assert nl.wake_node().ok is True
    assert node.calls == ["background:5.0", "foreground", "foreground"]
    assert not nl.sleep_was_requested()


def test_no_ciris_server_is_a_warning_naming_the_exception_and_never_an_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", None)  # `import ciris_server` raises ImportError
    monkeypatch.setattr(nl, "_sleep_requested", False)
    with caplog.at_level("WARNING"):
        slept = nl.sleep_node(5.0)
        woke = nl.wake_node()
    assert (slept.called, slept.ok) == (False, False)
    assert slept.error is not None and slept.error.startswith(("ImportError", "ModuleNotFoundError"))
    assert (woke.called, woke.ok) == (False, False)
    assert "ImportError" in caplog.text or "ModuleNotFoundError" in caplog.text


def test_a_wheel_without_the_verbs_is_a_warning_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace())
    monkeypatch.setattr(nl, "_sleep_requested", False)
    slept = nl.sleep_node(5.0)
    assert slept.ok is False and slept.error is not None and slept.error.startswith("AttributeError")


def test_two_host_threads_never_overlap_in_the_node(node: FakeNode) -> None:
    """A wake overlapping a sleep's suspend leaves the mesh suspended with the loops running."""
    node.hold_s = 0.2
    sleeper = threading.Thread(target=nl.sleep_node, args=(5.0,))
    sleeper.start()
    deadline = time.monotonic() + 2
    while not node.calls and time.monotonic() < deadline:
        time.sleep(0.005)
    woke = nl.wake_node()  # asked for while the sleep is still inside the node
    sleeper.join()
    assert node.overlapped is False
    assert node.calls == ["background:5.0", "foreground"]
    assert woke.called is True and node.phase == "foreground"


def test_a_sleep_asked_for_on_the_asyncio_loop_is_refused(node: FakeNode) -> None:
    async def on_loop() -> object:
        return nl.sleep_node(5.0)

    result = asyncio.run(on_loop())
    assert node.calls == []
    assert (result.called, result.skipped) == (False, "on_event_loop")  # type: ignore[attr-defined]
    assert not nl.sleep_was_requested()


def test_a_wake_asked_for_on_the_asyncio_loop_still_wakes_the_node(node: FakeNode) -> None:
    nl.sleep_node(5.0)

    async def on_loop() -> object:
        return nl.wake_node()

    asyncio.run(on_loop())
    assert node.calls == ["background:5.0", "foreground"]


@pytest.mark.parametrize(("asked", "sent"), [(0.0, 0.5), (-3, 0.5), (10.0, 10.0), (600, 25.0), (float("nan"), 5.0)])
def test_the_deadline_is_kept_inside_what_a_host_can_wait(node: FakeNode, asked: float, sent: float) -> None:
    nl.sleep_node(asked)
    assert node.calls == [f"background:{sent}"]


# ── the live-call seam ───────────────────────────────────────────────────────


def test_the_node_has_no_live_call_read_today_so_the_seam_says_none() -> None:
    assert nl.live_calls() == 0


def test_a_live_call_holds_the_sleep_back_and_leaves_nothing_to_wake(
    node: FakeNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nl, "live_calls", lambda: 1)
    held = nl.sleep_node(5.0)
    assert node.calls == []
    assert (held.called, held.ok, held.skipped) == (False, True, nl.SKIPPED_CALL_LIVE)
    assert not nl.sleep_was_requested()
    assert nl.wake_node().skipped == "no_sleep_before"
    # the call ended: the next grace sleeps
    monkeypatch.setattr(nl, "live_calls", lambda: 0)
    assert nl.sleep_node(5.0).called is True


def test_calls_the_sleep_left_are_a_warning(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    node.report["calls_left"] = 2
    with caplog.at_level("WARNING"):
        result = nl.sleep_node(5.0)
    assert result.calls_left == 2
    assert "left 2 live call(s)" in caplog.text


# ── requests left as files (iOS) ─────────────────────────────────────────────


def _ask(directory: Path, seq: int, verb: str, text: str = "") -> None:
    (directory / f"{seq}.{verb}.req").write_text(text, encoding="utf-8")


def _ack(directory: Path, seq: int) -> dict:
    return dict(json.loads((directory / f"{seq}.ack").read_text(encoding="utf-8")))


def test_requests_are_handled_oldest_first_and_each_is_answered(node: FakeNode, tmp_path: Path) -> None:
    # written out of order, and with sequence numbers that sort wrongly as text (9 < 10)
    _ask(tmp_path, 10, "foreground")
    _ask(tmp_path, 9, "background", "10.0")
    results = nl.handle_host_requests(tmp_path)
    assert node.calls == ["background:10.0", "foreground"]
    assert [r.action for r in results] == [NodeLifecycleAction.BACKGROUND, NodeLifecycleAction.FOREGROUND]
    assert _ack(tmp_path, 9)["transport"] == "suspended"
    assert _ack(tmp_path, 10)["called"] is True
    assert not list(tmp_path.glob("*.req"))


def test_a_sleep_the_process_was_suspended_before_reading_is_not_dropped(node: FakeNode, tmp_path: Path) -> None:
    """Nothing is merged away: the sleep is sent, then the wake, as the events happened."""
    _ask(tmp_path, 1, "background", "10")
    _ask(tmp_path, 2, "foreground")
    _ask(tmp_path, 3, "background", "10")
    nl.handle_host_requests(tmp_path)
    assert node.calls == ["background:10.0", "foreground", "background:10.0"]
    assert nl.sleep_was_requested()


def test_a_background_request_with_no_readable_deadline_gets_the_ios_one(node: FakeNode, tmp_path: Path) -> None:
    _ask(tmp_path, 1, "background", "soon")
    nl.handle_host_requests(tmp_path)
    assert node.calls == [f"background:{nl.IOS_SLEEP_DEADLINE_S}"]


def test_other_files_in_the_directory_are_not_requests(node: FakeNode, tmp_path: Path) -> None:
    (tmp_path / "7.background.req.tmp").write_text("10")
    (tmp_path / ".dat.nosync1234.abc").write_text("10")  # Foundation's atomic-write auxiliary file
    (tmp_path / "x.background.req").write_text("10")
    assert nl.handle_host_requests(tmp_path) == []
    assert node.calls == []


def test_an_earlier_process_requests_are_removed_not_applied(node: FakeNode, tmp_path: Path) -> None:
    """A stale `background` must not put a freshly started node to sleep."""
    _ask(tmp_path, 5, "background", "10")
    (tmp_path / "4.ack").write_text("{}")
    stop = threading.Event()
    watcher = threading.Thread(target=nl.watch_host_requests, args=(tmp_path, "host:ios", 0.01, stop))
    watcher.start()
    try:
        deadline = time.monotonic() + 2
        while list(tmp_path.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert list(tmp_path.iterdir()) == []
        assert node.calls == []
        # and what arrives while it watches is handled
        _ask(tmp_path, 6, "background", "10")
        deadline = time.monotonic() + 2
        while not (tmp_path / "6.ack").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert node.calls == ["background:10.0"]
    finally:
        stop.set()
        watcher.join(timeout=2)


def test_a_missing_directory_is_no_requests_not_an_error(tmp_path: Path) -> None:
    assert nl.handle_host_requests(tmp_path / "absent") == []
    assert nl.clear_host_requests(tmp_path / "absent") == 0


# ── the hosts: one grace, named for what it is, and the same number ──────────

KOTLIN = ROOT / "apps" / "android" / "src" / "main" / "kotlin" / "ai" / "ciris" / "mobile"
SWIFT = ROOT / "apps" / "ios" / "iosApp"


def test_the_grace_is_thirty_seconds_in_python_kotlin_and_swift() -> None:
    assert nl.CALLBACK_GRACE_S == 30
    kotlin = (KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8")
    assert re.search(r"const val CALLBACK_GRACE_MS = 30_000L\b", kotlin)
    swift = (SWIFT / "NodeLifecycle.swift").read_text(encoding="utf-8")
    assert re.search(r"static let callbackGraceSeconds: TimeInterval = 30\b", swift)


def test_the_sleep_deadlines_are_the_nodes_five_on_android_and_ten_on_ios() -> None:
    assert (nl.ANDROID_SLEEP_DEADLINE_S, nl.IOS_SLEEP_DEADLINE_S) == (5.0, 10.0)
    assert re.search(r"const val SLEEP_DEADLINE_S = 5\.0\b", (KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8"))
    assert re.search(
        r"static let sleepDeadlineSeconds: TimeInterval = 10\b", (SWIFT / "NodeLifecycle.swift").read_text(encoding="utf-8")
    )


def test_no_three_minute_timer_is_left_in_the_phone_shells() -> None:
    stale = re.compile(r"180_000|= 180\b|3-minute|3 minutes|three minute", re.I)
    files = [*KOTLIN.glob("*.kt"), SWIFT / "ContentView.swift", SWIFT / "NodeLifecycle.swift"]
    hits = [f"{f.name}:{n}" for f in files for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1) if stale.search(line)]
    assert hits == []


def test_the_android_lifecycle_observer_is_the_process_not_the_service() -> None:
    """The service is stopped when the node sleeps; an observer that died with it could never wake the node."""
    service = (KOTLIN / "PythonRuntimeService.kt").read_text(encoding="utf-8")
    assert "ProcessLifecycleOwner" not in service.split("class PythonRuntimeService", 1)[1]
    assert "NodeLifecycle.install(this)" in (KOTLIN / "CIRISApplication.kt").read_text(encoding="utf-8")
    lifecycle = (KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8")
    assert "newSingleThreadExecutor" in lifecycle
    assert "ProcessLifecycleOwner.get().lifecycle.addObserver(this)" in lifecycle


def test_both_shells_reach_this_module_and_nothing_else_for_the_node_verbs() -> None:
    android = (ROOT / "apps" / "android" / "src" / "main" / "python" / "mobile_main.py").read_text(encoding="utf-8")
    ios = (ROOT / "apps" / "ios" / "Resources" / "app" / "ciris_ios" / "kmp_main.py").read_text(encoding="utf-8")
    assert "node_lifecycle import sleep_node" in android and "node_lifecycle import wake_node" in android
    assert "start_host_request_thread" in ios
    for text in (android, ios):
        assert "ciris_server.enter_background" not in text and "ciris_server.enter_foreground" not in text
