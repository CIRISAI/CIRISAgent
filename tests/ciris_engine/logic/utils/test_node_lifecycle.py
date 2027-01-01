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
from typing import Callable, List

import pytest

from ciris_engine.logic.utils import node_lifecycle as nl
from ciris_engine.schemas.runtime.node_lifecycle import NodeLifecycleAction, NodeLifecycleResult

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
    monkeypatch.setattr(nl, "_call_reads_missing_warned", False)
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


# ── calls keep the session alive ─────────────────────────────────────────────
#
# `FakeNode` as it stands is ciris-server 0.6.11: it has neither read. A test
# that wants a wheel with one gives the fake that attribute and nothing more.


def _reads(node: FakeNode, **answers: Callable[[], object]) -> None:
    """Give the fake wheel `calls_joined` and/or `calls_ringing` (ciris-server 0.6.12)."""
    for name, read in answers.items():
        assert name in dict(nl.CALL_READS)
        setattr(node, name, read)


def _warnings(caplog: pytest.LogCaptureFixture, needle: str) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and needle in r.getMessage()]


def test_a_wheel_with_no_call_read_sleeps_and_says_so_once(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    """0.6.11: a call cannot be seen, so it does not hold the sleep off. Said once per process, never silently."""
    with caplog.at_level("DEBUG"):
        for _ in range(3):
            assert nl.live_calls() == 0
            assert nl.sleep_node(5.0).called is True
            assert nl.wake_node().called is True
    assert node.calls == ["background:5.0", "foreground"] * 3
    said = _warnings(caplog, "calls_joined()")
    assert len(said) == 1, said
    assert "calls_ringing()" in said[0]
    assert "cannot see a live call" in said[0] and "NOT hold the sleep off" in said[0]
    assert f">= {nl.CALL_READS_SINCE}" in said[0] and nl.CALL_READS_SINCE == "0.6.12"


def test_a_joined_call_holds_the_sleep_off_and_the_node_sleeps_once_it_ends(
    node: FakeNode, caplog: pytest.LogCaptureFixture
) -> None:
    answers = iter([2, 0])
    _reads(node, calls_joined=lambda: next(answers), calls_ringing=lambda: 0)
    with caplog.at_level("INFO"):
        held = nl.sleep_node(5.0, "host:android")
    assert node.calls == []  # nothing was sent to the node
    assert (held.called, held.ok, held.skipped) == (False, True, nl.SKIPPED_CALL_LIVE)
    assert (held.calls_joined, held.calls_ringing) == (2, 0)
    assert "a call is joined on this device" in caplog.text and "ringing on this device" not in caplog.text
    assert "joined=2 ringing=0" in caplog.text
    # nothing was slept, so there is nothing to wake
    assert not nl.sleep_was_requested()
    assert nl.wake_node().skipped == "no_sleep_before"
    assert node.calls == []
    # the call ended: the next grace sleeps
    slept = nl.sleep_node(5.0, "host:android")
    assert (slept.called, slept.skipped) == (True, None)
    assert (slept.calls_joined, slept.calls_ringing) == (None, None)
    assert node.calls == ["background:5.0"]
    assert _warnings(caplog, "") == []  # a wheel with both reads has nothing to warn about


def test_a_ringing_call_holds_the_sleep_off(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    _reads(node, calls_joined=lambda: 0, calls_ringing=lambda: 1)
    with caplog.at_level("INFO"):
        held = nl.sleep_node(5.0)
    assert node.calls == []
    assert (held.skipped, held.calls_joined, held.calls_ringing) == (nl.SKIPPED_CALL_LIVE, 0, 1)
    assert "a call is ringing on this device" in caplog.text and "joined on this device" not in caplog.text
    assert nl.live_calls() == 1


def test_a_joined_call_and_a_ring_together_are_both_named(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    _reads(node, calls_joined=lambda: 1, calls_ringing=lambda: 2)
    with caplog.at_level("INFO"):
        held = nl.sleep_node(5.0)
    assert node.calls == []
    assert (held.skipped, held.calls_joined, held.calls_ringing) == (nl.SKIPPED_CALL_LIVE, 1, 2)
    assert "a call is joined and a call is ringing on this device" in caplog.text
    assert nl.live_call_counts() == nl.LiveCallCounts(joined=1, ringing=2)
    assert nl.live_calls() == 3


@pytest.mark.parametrize(("has", "lacks"), [("calls_joined", "calls_ringing"), ("calls_ringing", "calls_joined")])
def test_a_wheel_with_only_one_of_the_reads_uses_the_one_it_has(
    node: FakeNode, caplog: pytest.LogCaptureFixture, has: str, lacks: str
) -> None:
    live = [1]
    _reads(node, **{has: lambda: live[0]})
    with caplog.at_level("INFO"):
        for _ in range(3):
            held = nl.sleep_node(5.0)
            assert held.skipped == nl.SKIPPED_CALL_LIVE
            assert (held.calls_joined, held.calls_ringing) == ((1, 0) if has == "calls_joined" else (0, 1))
        assert node.calls == []
        live[0] = 0
        assert nl.sleep_node(5.0).called is True
    assert node.calls == ["background:5.0"]
    said = _warnings(caplog, "has no")
    assert len(said) == 1, said
    assert f"{lacks}()" in said[0] and f"{has}()" not in said[0]
    assert "cannot see a live call" not in said[0]  # it can see one kind of call, and says which it cannot


@pytest.mark.parametrize("broken", ["calls_joined", "calls_ringing"])
def test_a_read_that_raises_is_cannot_tell_and_the_node_sleeps(
    node: FakeNode, caplog: pytest.LogCaptureFixture, broken: str
) -> None:
    """A phone that can never sleep on a broken read is the worse failure. The miss is a WARNING naming the type."""

    def boom() -> int:
        raise ConnectionResetError("node gone")

    _reads(node, calls_joined=lambda: 0, calls_ringing=lambda: 0)
    _reads(node, **{broken: boom})
    with caplog.at_level("INFO"):
        slept = nl.sleep_node(5.0)
    assert (slept.called, slept.ok, slept.skipped) == (True, True, None)
    assert node.calls == ["background:5.0"]
    said = _warnings(caplog, "cannot tell")
    assert len(said) == 1 and f"ciris_server.{broken}()" in said[0] and "ConnectionResetError: node gone" in said[0]


def test_one_read_raising_does_not_hide_a_call_the_other_read_sees(node: FakeNode, caplog: pytest.LogCaptureFixture) -> None:
    def boom() -> int:
        raise RuntimeError("no")

    _reads(node, calls_joined=boom, calls_ringing=lambda: 1)
    with caplog.at_level("WARNING"):
        held = nl.sleep_node(5.0)
    assert node.calls == []
    assert (held.skipped, held.calls_joined, held.calls_ringing) == (nl.SKIPPED_CALL_LIVE, 0, 1)
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize("answer", [None, "2", 2.0, True, [1]])
def test_an_answer_that_is_not_a_count_is_cannot_tell(node: FakeNode, caplog: pytest.LogCaptureFixture, answer: object) -> None:
    _reads(node, calls_joined=lambda: answer, calls_ringing=lambda: 0)
    with caplog.at_level("WARNING"):
        assert nl.sleep_node(5.0).called is True
    assert len(_warnings(caplog, "cannot tell")) == 1 and "TypeError" in caplog.text


def test_a_count_below_zero_is_no_call(node: FakeNode) -> None:
    _reads(node, calls_joined=lambda: -1, calls_ringing=lambda: 0)
    assert nl.live_call_counts() == nl.LiveCallCounts(0, 0)
    assert nl.sleep_node(5.0).called is True


def test_a_forty_minute_call_is_eighty_graces_with_nothing_sent_then_one_sleep(node: FakeNode) -> None:
    """The host asks once per grace for as long as the call lasts; the first ask after it ends sleeps."""
    asked = [0]
    graces_in_the_call = 40 * 60 // nl.CALLBACK_GRACE_S

    def joined() -> int:
        asked[0] += 1
        return 1 if asked[0] <= graces_in_the_call else 0

    _reads(node, calls_joined=joined, calls_ringing=lambda: 0)
    results = [nl.sleep_node(5.0, "host:android") for _ in range(graces_in_the_call)]
    assert graces_in_the_call == 80
    assert {r.skipped for r in results} == {nl.SKIPPED_CALL_LIVE}
    assert node.calls == [] and not nl.sleep_was_requested()
    assert nl.sleep_node(5.0, "host:android").called is True  # within one grace of the call ending
    assert node.calls == ["background:5.0"]
    assert nl.wake_node().called is True


def test_no_node_at_all_is_no_call_and_not_a_second_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", None)  # `import ciris_server` raises ImportError
    monkeypatch.setattr(nl, "_call_reads_missing_warned", False)
    with caplog.at_level("WARNING"):
        assert nl.live_call_counts() == nl.LiveCallCounts(0, 0)
    assert caplog.records == []


def test_a_held_sleep_tells_the_host_which_kind_of_call_in_the_json_it_reads(node: FakeNode) -> None:
    """Android reads `skipped`, `calls_joined` and `calls_ringing` from this JSON (NodeLifecycle.heldForCall)."""
    _reads(node, calls_joined=lambda: 0, calls_ringing=lambda: 1)
    doc = json.loads(nl.sleep_node(5.0).model_dump_json())
    assert (doc["skipped"], doc["calls_joined"], doc["calls_ringing"]) == ("call_live", 0, 1)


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


def test_a_sleep_request_with_a_call_live_is_answered_call_live_and_nothing_is_sent(node: FakeNode, tmp_path: Path) -> None:
    node.calls_joined = lambda: 1  # type: ignore[attr-defined]
    node.calls_ringing = lambda: 0  # type: ignore[attr-defined]
    _ask(tmp_path, 7, "background", "3.0")
    assert len(nl.handle_host_requests(tmp_path)) == 1
    ack = _ack(tmp_path, 7)
    assert (ack["skipped"], ack["called"], ack["calls_joined"]) == ("call_live", False, 1)
    assert node.calls == []
    # the short sleep iOS has room for after a second look
    node.calls_joined = lambda: 0  # type: ignore[attr-defined]
    _ask(tmp_path, 8, "background", "3.0")
    nl.handle_host_requests(tmp_path)
    assert node.calls == ["background:3.0"]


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
    """The observer outlives the service (Android can stop that for its time limit); one that died with it could
    never wake the node."""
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


def _block(text: str, opening: str) -> str:
    """The brace-delimited block that starts at `opening` (which ends with its `{`)."""
    start = text.index(opening) + len(opening)
    depth, i = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
    return text[start : i - 1]


def test_android_keeps_the_service_up_and_asks_again_while_a_call_is_live() -> None:
    """A call held the sleep off: the foreground service is what keeps the process, and the call, running."""
    kotlin = (KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8")
    after_sleep = _block(kotlin, "private fun afterSleep(result: String?) {")
    held = _block(after_sleep, "if (call != null) {")
    assert "stopServiceForSleep" not in held and "stopForSleep" not in held
    assert "sleepSent = false" in held  # nothing was sent, so the return to the foreground has nothing to wake
    assert "startGrace(graceMs())" in held and held.rstrip().endswith("return")  # asks again, every grace
    assert "PythonRuntimeService.noticeSays(if (call.joined > 0) STATUS_CALL_JOINED else STATUS_CALL_RINGING)" in held
    assert re.search(r'const val STATUS_CALL_JOINED = "A call is keeping CIRIS awake"', kotlin)
    assert re.search(r'const val STATUS_CALL_RINGING = "An incoming call is keeping CIRIS awake"', kotlin)
    # the three names the Python result carries
    for name in ("skipped", "calls_joined", "calls_ringing"):
        assert f'"{name}"' in kotlin and name in NodeLifecycleResult.model_fields
    assert f'SKIPPED_CALL_LIVE = "{nl.SKIPPED_CALL_LIVE}"' in kotlin


def _code(kotlin: str) -> str:
    """Kotlin with its comments taken out (a comment may name what the code must not do)."""
    return re.sub(r"//[^\n]*", "", re.sub(r"/\*.*?\*/", "", kotlin, flags=re.S))


def test_android_keeps_the_foreground_service_while_the_node_sleeps() -> None:
    """Eric, 2026-12-13, "Keep service, quiet": the service is what keeps the process. Stopped after the sleep,
    the process was a cached one that Android froze and killed two minutes later ("EXCESSIVE CPU
    USAGE"), and reopening the app was a cold start. The emulator scenario (android_lifecycle_crash.sh, scenario
    2) is the proof on a device; this is the tripwire for the source."""
    lifecycle = _code((KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8"))
    service = _code((KOTLIN / "PythonRuntimeService.kt").read_text(encoding="utf-8"))
    every = {f.name: _code(f.read_text(encoding="utf-8")) for f in KOTLIN.glob("*.kt")}

    # nothing in the app stops the service: not the lifecycle, not an activity, not a timer
    assert [n for n, text in every.items() if "stopService(" in text or "stopForSleep" in text] == []
    assert "stopSelf" not in lifecycle and not re.search(r"PythonRuntimeService\.stop\w*\(", lifecycle)
    # the service stops itself in three places only: a start that was refused (twice, each with its startId),
    # and Android's own time limit
    assert len(re.findall(r"stopSelf\(startId\)", service)) == 2
    assert len(re.findall(r"stopSelf\(\)", service)) == 1
    timeout = _block(service, "override fun onTimeout(startId: Int, fgsType: Int) {")
    assert "stopSelf()" in timeout and "stoppedByTimeLimit = true" in timeout and "isRunning = false" in timeout
    assert "callAttr" not in timeout and "Python." not in timeout, "the time limit stops the service, never the runtime"

    # asleep: the service is left alone, and its notice is one line on a silent channel
    after_sleep = _block(lifecycle, "private fun afterSleep(result: String?) {")
    assert "NotificationManager.IMPORTANCE_LOW" in service and "setSound" not in service and "setProgress" not in service
    # a sleep that did not happen is not called one
    slept = lifecycle.split("private fun slept(result: String?): Boolean", 1)[1].split("\n    }", 1)[0]
    assert 'optBoolean("called", false)' in slept and 'optBoolean("ok", false)' in slept
    # the return: the service is started again only after Android's limit stopped it
    on_start = _block(lifecycle, "override fun onStart(owner: LifecycleOwner) {")
    ensure = _block(lifecycle, "private fun ensureServiceRunning(from: String) {")
    assert ensure.lstrip().startswith("if (!PythonRuntimeService.stoppedByTimeLimit || PythonRuntimeService.isRunning) return")
    # a service started again attaches to the runtime that is already in the process
    assert "if (!runtimeEntered.compareAndSet(false, true)) {" in service
    assert "stoppedByTimeLimit = false" in _block(service, "override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {")
    # quiet: the Wi-Fi multicast lock is let go while the node sleeps and taken again on the return
    assert "PythonRuntimeService.holdMulticast(false)" in _block(after_sleep, "if (slept(result)) {")
    assert "PythonRuntimeService.holdMulticast(true)" in on_start


def test_android_shows_a_notice_only_while_the_app_is_not_in_use() -> None:
    """Eric, 2027-01-01: "These notifications are annoying". Once somebody allowed notifications, "CIRIS running" stood
    there all the time, and "CIRIS sleeps in 30s" came each time the app was left. The emulator scenario is the proof
    on a device that no notice is there while the app is, and that one is when it was left."""
    lifecycle = _code((KOTLIN / "NodeLifecycle.kt").read_text(encoding="utf-8"))
    service = _code((KOTLIN / "PythonRuntimeService.kt").read_text(encoding="utf-8"))
    assert "PythonRuntimeService.appInUse(true)" in _block(lifecycle, "override fun onStart(owner: LifecycleOwner) {")
    left = _block(lifecycle, "override fun onStop(owner: LifecycleOwner) {")
    # before the grace starts and whatever build this is: a few seconds later Android refuses it
    assert left.index("PythonRuntimeService.appInUse(false)") < left.index("if (sleepEnabled()) {")
    started = _block(service, "override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {")
    assert started.index("startForeground(") < started.index("if (NodeLifecycle.isAppInForeground) takeAwayNotice()")
    # nothing puts the notice up by another way, where it would stay with the app on the screen
    assert ".notify(" not in service and len(re.findall(r"\bstartForeground\(", service)) == 2
    assert "if (isRunning && !NodeLifecycle.isAppInForeground) service.showNotice(text)" in service
    assert "STOP_FOREGROUND_REMOVE" in service and "FOREGROUND_SERVICE_DEFERRED" in service


def test_the_emulator_scenario_fails_when_the_service_is_stopped_while_the_node_sleeps() -> None:
    script = (ROOT / "tools" / "qa_runner" / "android_lifecycle_crash.sh").read_text(encoding="utf-8")
    asleep = script.split('ASLEEP_HOLD_S=60', 1)[1].split('say "bring the app back', 1)[0]
    assert 'service_up || fail2 "the foreground service was stopped' in asleep
    assert "service_foreground || fail2" in asleep
    assert '= "$pid_before" ] || fail2 "the process did not survive' in asleep
    assert "answers http://127.0.0.1:8080/v1/system/health" in asleep
    assert "the foreground service is still running after the node slept" not in script  # the old, opposite check
    after = script.split('say "bring the app back', 1)[1]
    assert "service_up; then whole=1" in after and '[ "$pid_after" = "$pid_before" ]' in after


def test_ios_declares_no_background_mode_and_does_not_claim_to_keep_a_call_up() -> None:
    """Calls keep the session alive is NOT met on iOS: with no background mode iOS suspends the app anyway.

    If this fails because `UIBackgroundModes` was added: that is the owner's decision, and NodeLifecycle.swift
    (its expiration handler cancels the grace), apps/ios/CLAUDE.md and this test all have to change with it.
    """
    declared = [
        f.relative_to(ROOT).as_posix()
        for f in [SWIFT / "Info.plist", SWIFT / "iosApp.entitlements", SWIFT.parent / "project.yml"]
        if f.exists() and "UIBackgroundModes" in f.read_text(encoding="utf-8")
    ]
    assert declared == []
    swift = (SWIFT / "NodeLifecycle.swift").read_text(encoding="utf-8")
    logged = [line for line in swift.splitlines() if "NSLog(" in line]
    assert not [line for line in logged if re.search(r"keeping CIRIS awake|stays awake for the call", line)]
    assert len([line for line in logged if "call" in line and "NOT survive" in line]) == 2
    held = _block(swift, 'if Self.skipped(answer) == "call_live" {')
    assert "sleepSent = false" in held and "startGrace(afterCall: true)" in held and "endKeepAlive" not in held
    guide = (SWIFT.parent / "CLAUDE.md").read_text(encoding="utf-8")
    assert "UIBackgroundModes" in guide and "NOT met on iOS" in guide
