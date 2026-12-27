"""Somebody ends the agent while it is still starting, or its start fails: the node is stopped first, to the end.

The node runs on a daemon thread, and Python takes those away where they stand when it ends. The runtime stops the node
at the end of its own stop, which a start that is given up never reaches.
"""

import asyncio
import os
import signal
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, List, cast

import pytest

import main
from ciris_engine.logic.runtime import node_fold

ROOT = Path(__file__).resolve().parents[4]

#: A process with a node that needs a moment for its stop, and says so when it got to the end. It leaves as the test says.
A_START = """
import sys, threading, types
from ciris_engine.logic.runtime import node_fold, oauth_provider_sync

serves, asked = threading.Event(), threading.Event()

def serve(*_):
    serves.set()
    asked.wait(60)
    threading.Event().wait(0.3)
    print("the node got to the end of its stop", flush=True)

def shutdown_node(timeout_secs):
    if serves.is_set():
        asked.set()
    return True  # as the real one: when the port is free, before its thread has ended

sys.modules["ciris_server"] = types.SimpleNamespace(serve_with_python_adapter=serve, shutdown_node=shutdown_node)
oauth_provider_sync.sync_oauth_providers_to_node = oauth_provider_sync.ensure_native_apple_provider = lambda *_: None
node_fold._wait_until_it_serves = lambda *_: True
node_fold.NODE_FOLD_PORT = 1  # nobody answers there: a node may be running on this machine
node_fold.start_node_fold(8080, home=sys.argv[1], key_id="a-key-of-this-test")
"""


@pytest.mark.parametrize("leaves", ["sys.exit(0)", "raise RuntimeError('the start failed')", ""])
def test_a_process_that_ends_stops_its_node_first(tmp_path: Path, leaves: str) -> None:
    env = {**os.environ, "CIRIS_HOME": str(tmp_path), "CIRIS_NODE_FOLD": "true", "PYTHONPATH": str(ROOT)}
    ended = subprocess.run(
        [sys.executable, "-c", A_START + leaves, str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert "the node got to the end of its stop" in ended.stdout, ended.stderr[-2000:]
    assert ended.returncode == (1 if "raise" in leaves else 0)


def _node(monkeypatch: pytest.MonkeyPatch, last_steps: Callable[[], Any]) -> threading.Thread:
    asked = threading.Event()

    def shutdown_node(timeout_secs: float) -> bool:
        asked.set()
        return True

    def serve() -> None:
        asked.wait(20)
        last_steps()

    monkeypatch.setitem(sys.modules, "ciris_server", types.SimpleNamespace(shutdown_node=shutdown_node))
    thread = threading.Thread(target=serve, daemon=True)
    monkeypatch.setattr(node_fold, "_node_thread", thread)
    thread.start()
    return thread


def test_the_stop_waits_for_the_nodes_last_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    thread = _node(monkeypatch, lambda: threading.Event().wait(0.3))
    assert node_fold.stop_node_fold() is True
    assert not thread.is_alive()


def test_but_not_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()
    monkeypatch.setattr(node_fold, "NODE_LAST_STEPS_S", 0.05)
    thread = _node(monkeypatch, lambda: released.wait(20))
    assert node_fold.stop_node_fold() is True
    assert thread.is_alive()
    released.set()
    thread.join(20)


# --- a signal before the agent runs ----------------------------------------------------------------------------------


@pytest.fixture
def signals() -> Iterator[None]:
    names = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
    before = {sig: signal.signal(sig, signal.SIG_DFL) for sig in names}
    yield
    for sig, handler in before.items():
        signal.signal(sig, handler)


def _arrives(sig: int) -> None:
    """The signal, as Python hands it on. Not sent for real: where nobody has taken it, it would end the test's process."""
    handler = signal.getsignal(sig)
    assert callable(handler), "nobody has taken this signal: it ends the process where it stands"
    handler(sig, None)


async def _gives_way() -> None:
    await asyncio.sleep(60)


async def _swallows_the_cancel() -> None:
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        pass


async def _makes_an_error_of_it() -> None:
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError as exc:
        raise RuntimeError("the adapters did not start") from exc


def _start(initialize: Callable[[], Awaitable[None]], first: Callable[[], Any]) -> None:
    async def run() -> None:
        asyncio.get_running_loop().call_later(0.05, first)
        await main._start(cast(Any, types.SimpleNamespace(initialize=initialize)))

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("initialize", [_gives_way, _swallows_the_cancel, _makes_an_error_of_it])
def test_a_signal_to_stop_ends_the_start_as_ctrl_c_does(signals: None, initialize: Any, name: str) -> None:
    if not hasattr(signal, name):
        pytest.skip(f"no {name} on this system")
    with pytest.raises(KeyboardInterrupt, match=name):
        _start(initialize, lambda: _arrives(getattr(signal, name)))


def test_a_signal_that_is_to_be_ignored_stays_ignored(signals: None) -> None:
    """`nohup`: whoever closes the terminal doesn't end the start."""
    if not hasattr(signal, "SIGHUP"):
        pytest.skip("no SIGHUP on this system")
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    seen: List[Any] = []

    async def initialize() -> None:
        seen.append(signal.getsignal(signal.SIGHUP))

    _start(initialize, lambda: None)
    assert seen == [signal.SIG_IGN]


def test_a_start_that_ends_otherwise_says_so(signals: None) -> None:
    async def fails() -> None:
        raise RuntimeError("the database is of a newer version")

    with pytest.raises(RuntimeError, match="newer version"):
        _start(fails, lambda: None)


def test_the_program_starts_the_agent_that_way() -> None:
    """The two belong together: until the agent runs the one answers a signal, from then on the other."""
    program = Path(main.__file__).read_text(encoding="utf-8")
    assert "        await _start(runtime)\n        setup_signal_handlers(runtime)\n" in program
    assert program.count("runtime.initialize()") == 1  # and nowhere past `_start`
