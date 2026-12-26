"""A panic in the node arrives in Python as pyo3's PanicException, which is no Exception.

Caught as one, it cut the agent's own stop short where it came up, and a node that died of one while it served was
still reported as serving.
"""

import socket
import sys
import threading
import types
from typing import Any, List

import pytest

from ciris_engine.logic.runtime import node_fold, oauth_provider_sync


class PanicException(BaseException):
    """As pyo3 defines it."""


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(node_fold, "_node_thread", None)
    monkeypatch.setattr(node_fold, "_node_error", None)
    monkeypatch.setattr(node_fold, "_node_ready", False)
    monkeypatch.setattr(node_fold, "_node_stopping", False)


def _wheel(monkeypatch: pytest.MonkeyPatch, **functions: Any) -> None:
    wheel = types.ModuleType("ciris_server")
    for name, function in functions.items():
        setattr(wheel, name, function)
    monkeypatch.setitem(sys.modules, "ciris_server", wheel)


def _panics(**_: Any) -> bool:
    raise PanicException("Cannot drop a runtime in a context where blocking is not allowed")


def test_the_agents_stop_goes_on(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _wheel(monkeypatch, shutdown_node=_panics)
    monkeypatch.setattr(node_fold, "_node_thread", threading.current_thread())
    monkeypatch.setattr(node_fold, "_node_ready", True)
    assert node_fold.stop_node_fold() is False
    assert "PanicException" in caplog.text
    assert (node_fold._node_thread, node_fold._node_ready, node_fold._node_stopping) == (None, False, False)


@pytest.mark.parametrize("told_to", [KeyboardInterrupt, SystemExit])
def test_what_ends_the_process_still_ends_it(monkeypatch: pytest.MonkeyPatch, told_to: Any) -> None:
    def interrupted(**_: Any) -> bool:
        raise told_to()

    _wheel(monkeypatch, shutdown_node=interrupted)
    monkeypatch.setattr(node_fold, "_node_thread", threading.current_thread())
    with pytest.raises(told_to):
        node_fold.stop_node_fold()


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """start_node_fold up to its thread, with a node that ends as the test says."""
    ends: List[threading.Event] = [threading.Event()]

    def serve(*_: Any) -> None:
        ends[0].wait(20)
        raise PanicException("boom")

    # Never the real port, nor what is written to a node once it serves: a node may be running on this machine.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(node_fold, "NODE_FOLD_PORT", probe.getsockname()[1])
    monkeypatch.setattr(oauth_provider_sync, "sync_oauth_providers_to_node", lambda *_: None)
    monkeypatch.setattr(oauth_provider_sync, "ensure_native_apple_provider", lambda *_: None)
    monkeypatch.setattr(node_fold.time, "sleep", lambda _s: None)
    monkeypatch.setattr(node_fold, "_wait_until_it_serves", lambda *_: True)

    def start() -> threading.Thread:
        node_fold.start_node_fold(8080, home=str(tmp_path), key_id="a-key-of-this-test")
        assert node_fold._node_thread is not None
        return node_fold._node_thread

    monkeypatch.setenv("CIRIS_NODE_FOLD", "true")
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))  # where a start that came up leaves its mark
    return types.SimpleNamespace(serve=serve, start=start, end=ends[0])


def test_a_node_that_panics_while_it_serves_is_not_reported_as_serving(
    monkeypatch: pytest.MonkeyPatch, served: Any
) -> None:
    _wheel(monkeypatch, serve_with_python_adapter=served.serve, shutdown_node=lambda **_: True)
    thread = served.start()
    assert node_fold.fold_status() == {"folded": True, "reachable": True}
    served.end.set()
    thread.join(20)
    assert node_fold._node_error == "PanicException: boom"
    assert node_fold.fold_status() == {"folded": False, "reachable": False}


def test_a_panic_while_stopping_does_not_stand_against_the_next_start(
    monkeypatch: pytest.MonkeyPatch, served: Any
) -> None:
    """A phone restarts the runtime inside the same process: the last node's end must not fail the next one's start."""
    running: List[threading.Thread] = []

    def stop(**_: Any) -> bool:
        if running:  # a start asks for a stop too, when there is nothing to stop
            served.end.set()
            running.pop().join(20)
        return True

    _wheel(monkeypatch, serve_with_python_adapter=served.serve, shutdown_node=stop)
    first = served.start()
    running.append(first)
    assert node_fold.stop_node_fold() is True
    assert not first.is_alive() and node_fold._node_error is None
    served.end.clear()
    assert served.start() is not first
    assert node_fold.fold_status() == {"folded": True, "reachable": True}
    served.end.set()
