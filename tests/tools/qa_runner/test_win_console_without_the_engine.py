"""The runner prints ✅ and ❌. On a Windows cp1252 console that kills the process unless the streams are UTF-8."""

import io
import sys

import pytest

from tools.qa_runner import win_console


def _cp1252(monkeypatch):
    """Called in the test itself: pytest sets its own streams again between a fixture and the test."""
    streams = [io.TextIOWrapper(io.BytesIO(), encoding="cp1252") for _ in range(2)]
    monkeypatch.setattr(sys, "stdout", streams[0])
    monkeypatch.setattr(sys, "stderr", streams[1])
    return streams


@pytest.fixture
def no_engine(monkeypatch):
    monkeypatch.setitem(sys.modules, "ciris_engine.logic.utils", None)  # importing it now raises ImportError


def test_a_windows_console_takes_the_glyphs_without_the_engine(no_engine, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    streams = _cp1252(monkeypatch)
    with pytest.raises(UnicodeEncodeError):
        streams[0].write("✅ PASS")
    win_console.setup()
    win_console.setup()
    for stream in streams:
        stream.write("✅ PASS")
        stream.flush()
        assert stream.buffer.getvalue() == "✅ PASS".encode()


def test_nothing_changes_off_windows(no_engine, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    streams = _cp1252(monkeypatch)
    win_console.setup()
    assert [s.encoding for s in streams] == ["cp1252", "cp1252"]


def test_the_engines_shim_is_used_when_it_is_there(monkeypatch):
    from ciris_engine.logic.utils import win_console as engine_shim

    calls = []
    monkeypatch.setattr(engine_shim, "setup", lambda: calls.append("setup"))
    win_console.setup()
    assert calls == ["setup"]
