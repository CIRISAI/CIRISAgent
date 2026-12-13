"""A peer resetting its socket on Windows is logged at DEBUG; every other loop error still reaches the default handler."""

from __future__ import annotations

import asyncio
import logging

import pytest

from ciris_engine.logic.utils import win_asyncio


class _Handle:
    def __repr__(self) -> str:
        return "<Handle _ProactorBasePipeTransport._call_connection_lost(None)>"


def _reset_context() -> dict:
    return {
        "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)",
        "exception": ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
        "handle": _Handle(),
    }


def test_the_proactor_reset_is_recognised() -> None:
    assert win_asyncio.is_peer_reset(_reset_context())


def test_other_errors_are_not() -> None:
    ctx = _reset_context()
    ctx["exception"] = RuntimeError("boom")
    assert not win_asyncio.is_peer_reset(ctx)
    assert not win_asyncio.is_peer_reset({"message": "Task exception was never retrieved",
                                          "exception": ConnectionResetError()})


def test_installed_only_on_windows() -> None:
    loop = asyncio.new_event_loop()
    try:
        assert win_asyncio.install(loop, platform="linux") is False
        assert loop.get_exception_handler() is None
        assert win_asyncio.install(loop, platform="win32") is True
        assert loop.get_exception_handler() is not None
        assert win_asyncio.install(loop, platform="win32") is False  # an existing handler is kept
    finally:
        loop.close()


def test_the_reset_is_debug_and_anything_else_still_errors(caplog: pytest.LogCaptureFixture) -> None:
    loop = asyncio.new_event_loop()
    try:
        win_asyncio.install(loop, platform="win32")
        with caplog.at_level(logging.DEBUG):
            loop.call_exception_handler(_reset_context())
            loop.call_exception_handler({"message": "real trouble", "exception": RuntimeError("boom")})
    finally:
        loop.close()
    asyncio_errors = [r for r in caplog.records if r.name == "asyncio" and r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in asyncio_errors] == ["real trouble"]
    assert any(r.levelno == logging.DEBUG and r.name == win_asyncio.__name__ for r in caplog.records)
