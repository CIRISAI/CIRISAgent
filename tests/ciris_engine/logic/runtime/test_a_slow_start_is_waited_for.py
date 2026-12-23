"""A slow phone with a full store starts slowly. Giving up on it ends a start that would have come through."""

import socket
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from ciris_engine import node_only
from ciris_engine.logic.runtime import node_fold
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime


@pytest.fixture
def a_port(monkeypatch: pytest.MonkeyPatch) -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    monkeypatch.setattr(node_fold, "NODE_FOLD_PORT", port)
    monkeypatch.setattr(node_fold, "_node_error", None)
    return port


def test_a_node_that_serves_late_is_waited_for(a_port: int) -> None:
    listener = socket.socket()

    def serve_later() -> None:
        time.sleep(1.2)
        listener.bind(("127.0.0.1", a_port))
        listener.listen()

    threading.Thread(target=serve_later, daemon=True).start()
    try:
        assert node_fold._wait_until_it_serves(lambda: True, lambda: "store")
    finally:
        listener.close()


def test_a_node_whose_thread_has_ended_is_not(a_port: int) -> None:
    t0 = time.monotonic()
    assert not node_fold._wait_until_it_serves(lambda: False, lambda: None)
    assert time.monotonic() - t0 < 1


def test_a_failure_the_node_reports_ends_the_wait(a_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(node_fold, "_node_error", "RuntimeError: no")
    monkeypatch.setattr(node_fold, "_repair_if_bricked_then_raise", MagicMock(side_effect=RuntimeError("no")))
    with pytest.raises(RuntimeError):
        node_fold._wait_until_it_serves(lambda: True, lambda: None)


def test_the_step_outlasts_the_node_it_starts() -> None:
    """The step timed out first once, and failed a boot that the node would have finished."""
    steps: Dict[str, Dict[str, Any]] = {}
    manager = SimpleNamespace(register_step=lambda **step: steps.setdefault(step["name"], step))
    CIRISRuntime._register_initialization_steps(MagicMock(), manager)  # type: ignore[arg-type]
    assert steps["Start Adapters"]["timeout"] > node_fold.NODE_BIND_WINDOW_S >= 600


def test_without_ai_a_node_that_comes_up_late_still_gets_its_sign_in_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([ConnectionError(), ConnectionError()])
    told: List[str] = []

    class Up:
        status = 200

        def __enter__(self) -> "Up":
            return self

        def __exit__(self, *a: object) -> None:
            return None

    def urlopen(url: str, timeout: float) -> Up:
        for error in answers:
            raise error
        return Up()

    monkeypatch.setattr(node_only.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(node_only, "register_oauth_providers", told.append)
    node_only._register_when_serving("http://127.0.0.1:1", poll_s=0.01).join(5)
    assert told == ["http://127.0.0.1:1"]
