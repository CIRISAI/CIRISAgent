"""The whole start of the node, with a stand-in for the wheel that binds a port of its own (CIRISAgent#1171).

What has to be true afterwards, and what must not be when the node didn't come up: the home carries this version's mark
only once the node served, since the repair of a broken home goes by it.
"""

import json
import logging
import socket
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List, Tuple
from unittest.mock import Mock

import pytest

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.runtime import node_fold, oauth_provider_sync
from ciris_engine.logic.setup.bricked_install import INSTALL_MARKER


class Wheel:
    """`ciris_server` as far as the start uses it."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.calls: List[Tuple[str, Any]] = []
        self.ended = threading.Event()
        self.phase: Any = {}
        self.serves: Callable[[], None] = self.binds

    def binds(self) -> None:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            self.ended.wait(30)

    def serve_with_python_adapter(self, adapter: Any, home: str, key_id: str) -> None:
        upstreams = {route["upstream"] for route in adapter.proxy_routes()}
        self.calls.append(("serve", (upstreams, home, key_id)))
        self.serves()

    def shutdown_node(self, timeout_secs: float) -> bool:
        self.calls.append(("shutdown", timeout_secs))
        return True

    def compose_status(self) -> str:
        return json.dumps(self.phase)


@pytest.fixture
def wheel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Wheel]:
    with socket.socket() as probe:  # never the real port: a node may be running on this machine
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    it = Wheel(port)
    module = types.ModuleType("ciris_server")
    for name in ("serve_with_python_adapter", "shutdown_node", "compose_status"):
        setattr(module, name, getattr(it, name))
    monkeypatch.setitem(sys.modules, "ciris_server", module)
    monkeypatch.setattr(node_fold, "NODE_FOLD_PORT", port)
    for name, clean in (("_node_thread", None), ("_node_error", None), ("_node_ready", False)):
        monkeypatch.setattr(node_fold, name, clean)
    for name in ("sync_oauth_providers_to_node", "ensure_native_apple_provider"):
        monkeypatch.setattr(oauth_provider_sync, name, lambda name=name: it.calls.append((name, None)))
    monkeypatch.setattr(node_fold.time, "sleep", lambda _s: it.ended.wait(0.02))
    monkeypatch.setenv("CIRIS_NODE_FOLD", "true")
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    yield it
    it.ended.set()
    if node_fold._node_thread is not None:
        node_fold._node_thread.join(30)


def _start(home: Path, **more: Any) -> None:
    node_fold.start_node_fold(8099, home=str(home), key_id="a-key-of-this-test", **more)


def test_a_node_that_comes_up(wheel: Wheel, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=node_fold.logger.name):
        _start(tmp_path)
    assert [name for name, _ in wheel.calls] == [
        "shutdown",  # what is left of an earlier one goes first
        "serve",
        "sync_oauth_providers_to_node",
        "ensure_native_apple_provider",
    ]
    assert wheel.calls[1][1] == ({"http://127.0.0.1:8099"}, str(tmp_path), "a-key-of-this-test")
    assert "LISTENING" in caplog.text
    assert node_fold.fold_status() == {"folded": True, "reachable": True} and not node_fold.node_booting()
    assert json.loads((tmp_path / INSTALL_MARKER).read_text(encoding="utf-8"))["version"] == CIRIS_VERSION


def test_a_second_call_starts_no_second_node(wheel: Wheel, tmp_path: Path) -> None:
    _start(tmp_path)
    _start(tmp_path)
    assert [name for name, _ in wheel.calls].count("serve") == 1


def test_sign_in_providers_that_fail_do_not_end_the_start(
    wheel: Wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails() -> None:
        raise OSError("the node did not take it")

    monkeypatch.setattr(oauth_provider_sync, "sync_oauth_providers_to_node", fails)
    _start(tmp_path)
    assert node_fold.fold_status() == {"folded": True, "reachable": True}


def test_a_node_that_fails_ends_the_agents_start(wheel: Wheel, tmp_path: Path) -> None:
    def fails() -> None:
        raise ValueError("no such key")

    wheel.serves = fails
    with pytest.raises(RuntimeError, match="ValueError: no such key"):
        _start(tmp_path)
    assert node_fold.fold_status() == {"folded": False, "reachable": False}
    assert not (tmp_path / INSTALL_MARKER).exists()


def test_a_node_that_never_serves_is_named_with_what_it_was_doing(
    wheel: Wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(node_fold, "NODE_BIND_WINDOW_S", 1.5)
    wheel.serves = lambda: wheel.ended.wait(30) and None
    wheel.phase = {"completed": False, "current": {"phase": "opening the store", "elapsed_s": 7, "stuck": True}}
    with caplog.at_level(logging.INFO, logger=node_fold.logger.name):
        with pytest.raises(RuntimeError, match=r"did not bind .* opening the store \(7s STUCK\)"):
            _start(tmp_path)
    assert "[COMPOSE] phase: opening the store" in caplog.text
    assert not (tmp_path / INSTALL_MARKER).exists()
    assert not any(name.endswith("provider") or name.startswith("sync") for name, _ in wheel.calls)


@pytest.mark.parametrize("missing", ["the wheel", "the call"])
def test_without_a_wheel_that_can_serve_the_agent_says_what_is_missing(
    wheel: Wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setitem(
        sys.modules, "ciris_server", None if missing == "the wheel" else types.ModuleType("ciris_server")
    )
    with pytest.raises(
        RuntimeError, match="not importable" if missing == "the wheel" else "serve_with_python_adapter unavail"
    ):
        _start(tmp_path)


def test_the_agent_is_told_when_somebody_else_stopped_the_node(wheel: Wheel, tmp_path: Path) -> None:
    """The app asks the node on 4243, which stops by itself. The agent stayed, without its node, and held the home."""
    told = threading.Event()
    _start(tmp_path, on_stopped=told.set)
    assert not told.wait(0.2)
    wheel.ended.set()
    assert told.wait(20)


def test_the_agent_is_not_told_of_its_own_stop_or_of_a_node_that_never_served(wheel: Wheel, tmp_path: Path) -> None:
    told: List[str] = []

    def stops_when_told(timeout_secs: float) -> bool:
        wheel.ended.set()
        thread.join(20)
        return True

    _start(tmp_path, on_stopped=lambda: told.append("own stop"))
    thread = node_fold._node_thread
    assert thread is not None
    sys.modules["ciris_server"].shutdown_node = stops_when_told  # type: ignore[attr-defined]
    assert node_fold.stop_node_fold() is True

    wheel.serves = lambda: None
    with pytest.raises(RuntimeError, match="did not bind"):
        _start(tmp_path, on_stopped=lambda: told.append("never served"))
    assert told == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stops_already", [False, True])
async def test_the_agent_stops_with_its_node(stops_already: bool) -> None:
    from ciris_engine.logic.adapters.api.adapter import ApiPlatform

    service = Mock()
    platform = object.__new__(ApiPlatform)
    platform.runtime = SimpleNamespace(shutdown_service=service, _shutdown_in_progress=stops_already)
    platform._stop_with_the_node()
    assert service.arm_emergency_stop.called is service.release_emergency_stop.called is (not stops_already)
    assert platform.runtime._shutdown_in_progress is True
