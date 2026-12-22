"""A reset that a file in use held up is finished before anything is opened, or the start fails."""

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ciris_engine.logic.setup.pending_reset import NOTE, finish_pending_reset

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def server(monkeypatch):
    module = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "ciris_server", module)
    return module


def test_an_ordinary_start_does_not_touch_the_server(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "ciris_server", None)  # importing it would raise
    assert finish_pending_reset(tmp_path) is False


def test_it_is_finished_by_the_node(tmp_path, server):
    (tmp_path / NOTE).write_text("{}")
    asked = []
    server.finish_pending_reset = lambda home: (asked.append(home), (tmp_path / NOTE).unlink())
    assert finish_pending_reset(tmp_path) is True
    assert asked == [str(tmp_path)]


def test_a_failure_stops_the_start(tmp_path, server):
    (tmp_path / NOTE).write_text("{}")

    def in_use(home):
        raise RuntimeError("data/ciris_engine.db is in use")

    server.finish_pending_reset = in_use
    with pytest.raises(RuntimeError, match="in use"):
        finish_pending_reset(tmp_path)


def test_a_note_that_stays_stops_the_start(tmp_path, server):
    (tmp_path / NOTE).write_text("{}")
    server.finish_pending_reset = lambda home: None
    with pytest.raises(RuntimeError, match="could not be finished"):
        finish_pending_reset(tmp_path)


def test_a_server_that_cannot_finish_it_stops_the_start(tmp_path, server):
    (tmp_path / NOTE).write_text("{}")
    with pytest.raises(RuntimeError, match="Update ciris-server"):
        finish_pending_reset(tmp_path)


@pytest.mark.parametrize(
    "entry, scope",
    [
        ("main.py", None),
        ("apps/android/src/main/python/mobile_main.py", "setup_android_environment"),
        ("apps/ios/Resources/app/ciris_ios/ios_main.py", "setup_ios_environment"),
    ],
)
def test_every_entry_point_does_it_before_the_env_is_read(entry, scope):
    tree = ast.parse((ROOT / entry).read_text(encoding="utf-8"))
    body = tree if scope is None else next(n for n in tree.body if getattr(n, "name", "") == scope)
    calls = {}
    for node in ast.walk(body):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.setdefault(node.func.id, node.lineno)
    reads = [calls[n] for n in ("load_boot_env", "load_dotenv") if n in calls]
    assert reads and calls["finish_pending_reset"] < min(reads)
