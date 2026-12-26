"""The agent process behind the desktop window, and its new start after a reset.

"Reset account" and "Wipe signing key" clear the home and end the agent process. The window stays open and waits for
the agent to come back as a first run. The launcher started that process, so the launcher starts the next one: the
window never starts an agent, only a bare node, which would leave the person without their AI assistant.

Only a reset starts it again. A stop the person asked for, a crash, or a stop for an upgrade leaves it stopped.
"""

import http.client
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, List, Optional

WINDOWS = os.name == "nt"
POLL_SECS = 1.0
#: The window's own erase (Reset on the sign-in screen) deletes the home's files one by one after the process ends.
#: Starting into that would write files it is about to delete: wait until the home has been still this long.
SETTLE_POLLS = 4


def _entries(home: Path) -> List[str]:
    try:
        return sorted(p.name for p in home.iterdir())
    except OSError:
        return []


def ask_to_stop(port: int) -> bool:
    """Ask the agent on this device to stop. True when it says that it does."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/v1/system/local-shutdown", body=b"")
        return connection.getresponse().status in (200, 202)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _ended(process: "subprocess.Popen[bytes]", within_secs: float) -> bool:
    try:
        process.wait(timeout=within_secs)
        return True
    except subprocess.TimeoutExpired:
        return False


def end(process: "subprocess.Popen[bytes]", port: int, deadline_secs: float) -> None:
    """Have the agent stop, and end its process when it doesn't.

    `terminate()` is a signal the agent answers with a stop of its own, except on Windows. There it ends the process
    where it stands, and the node with it: whatever it was writing, and its links to others, which only notice when it
    has been silent for a while. So on Windows the agent is asked first, by the route the app uses on phones.
    """
    if process.poll() is not None:
        return
    if WINDOWS and ask_to_stop(port) and _ended(process, deadline_secs):
        return
    process.terminate()
    if not _ended(process, deadline_secs):
        print(f"Server did not stop within {deadline_secs:.0f}s; ending it.", file=sys.stderr)
        process.kill()


class DesktopServer:
    """The current agent process. `watch` replaces it once per reset; `process` is always the one to stop."""

    def __init__(self, start: Callable[[], "subprocess.Popen[bytes]"], home: Path) -> None:
        self._start = start
        self._home = home
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self.process = start()

    def close(self) -> None:
        """No new start from here on. Called before the process is stopped, so a stop is never undone."""
        with self._lock:
            self._closed.set()

    def watch(self) -> None:
        threading.Thread(target=self._watch, name="desktop-server-reset", daemon=True).start()

    def _watch(self, poll_secs: float = POLL_SECS) -> None:
        settings = self._home / ".env"
        was_set_up = False
        still_for = 0
        before: Optional[List[str]] = None
        while not self._closed.wait(poll_secs):
            if settings.exists():
                was_set_up, still_for, before = True, 0, None
                continue
            if not was_set_up or self.process.poll() is None:
                continue
            now = _entries(self._home)
            still_for = still_for + 1 if now == before else 0
            before = now
            if still_for < SETTLE_POLLS:
                continue
            with self._lock:
                if self._closed.is_set():
                    return
                print("\nCIRIS was reset. Starting it again as a new install...", file=sys.stderr)
                self.process = self._start()
            was_set_up, still_for, before = False, 0, None
