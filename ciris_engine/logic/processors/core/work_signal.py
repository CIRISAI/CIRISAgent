"""Wake the processing loop when new work arrives, instead of waiting out the idle poll.

The WORK round delay is an idle poll (3 s). A message that lands just after a round
waited up to that long before its thought started (2026-12-15 Samsung run: task
created 08:05:17.13, thought started 08:05:19.31). The observer signals here when it
creates a task; the WORK delay waits on this alongside the stop event, so the next
round starts at once. The poll stays as the fallback for anything that does not signal.

Safe from any thread: the event belongs to the loop that first waits on it, and a
signal from another thread is handed to that loop.
"""

import asyncio
import threading
from typing import Optional

_lock = threading.Lock()
_event: Optional[asyncio.Event] = None
_loop: Optional[asyncio.AbstractEventLoop] = None


def work_event() -> asyncio.Event:
    """The event the processing loop waits on. Call from the processing loop."""
    global _event, _loop
    loop = asyncio.get_running_loop()
    with _lock:
        if _event is None or _loop is not loop:
            _event = asyncio.Event()
            _loop = loop
        return _event


def signal_new_work() -> None:
    """New work exists: end the current idle wait. Never raises."""
    with _lock:
        event, loop = _event, _loop
    if event is None or loop is None or loop.is_closed():
        return  # nothing waiting yet; the first round will see the work anyway
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    try:
        if running is loop:
            event.set()
        else:
            loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass  # loop shutting down


__all__ = ["signal_new_work", "work_event"]
