"""Windows: a peer resetting a socket is not an agent error.

On Windows the event loop is the ProactorEventLoop. When an HTTP client closes
its connection abruptly (the desktop app polling, a browser tab closing, a
health probe), the transport's own cleanup calls ``socket.shutdown`` on a socket
the peer has already reset. That raises ``ConnectionResetError`` (WinError
10054) inside ``_ProactorBasePipeTransport._call_connection_lost``, and asyncio's
default exception handler logs it at ERROR, with a traceback, from the
``asyncio`` logger. The connection is already gone and nothing in the agent
caused it, but the line lands in the incidents log as an agent error.
(CPython: the same callback on POSIX swallows the reset.)

The CIRISHarness Windows leg found this: run 49062822260 had one such line
during the first run, and the log gate denied it.

``install(loop)`` adds a loop exception handler that logs exactly that case at
DEBUG and passes every other context to the default handler, unchanged. It is a
no-op on other platforms.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

_CALLBACK = "_call_connection_lost"


def is_peer_reset(context: "dict[str, Any]") -> bool:
    """The Proactor transport's cleanup tripping over a socket the peer already reset."""
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError):
        return False
    return _CALLBACK in repr(context.get("handle")) or _CALLBACK in str(context.get("message", ""))


def _handler(loop: asyncio.AbstractEventLoop, context: "dict[str, Any]") -> None:
    if is_peer_reset(context):
        logger.debug("a peer reset its connection before the transport closed it: %s", context.get("exception"))
        return
    loop.default_exception_handler(context)


def install(loop: asyncio.AbstractEventLoop, platform: str = sys.platform) -> bool:
    """Install the handler on `loop` (Windows only). True when installed."""
    if platform != "win32" or loop.get_exception_handler() is not None:
        return False
    loop.set_exception_handler(_handler)
    return True
