"""Say what the interpreter was doing when the event loop stopped turning.

A phone on 3.0.8 answered nothing for 19 seconds: chat history and the trust
read both waited, and no log line was written by any thread. The log could
say THAT it happened (a gap) but not WHAT held the loop.

A plain thread looks several times a second how long ago the loop last turned.
Once that is longer than the threshold it writes every thread's stack to
`logs/stall_stacks.log`, under a line with the UTC time, the pid and the agent
version, before the stall ends. When the loop turns again, one WARNING in the
main log and a second dated line below the stacks say three things:

  * how long the loop stood still;
  * whether that plain thread stalled too. If it did, the GIL was held or the
    whole process was stopped; if it did not, only the loop was blocked;
  * the CPU time the process used across the stall. Near zero means it was
    blocked or frozen, about one core means something was computing.

THE STACKS ARE TAKEN WITH THE GIL HELD. From 3.0.9 to 3.1.4 it was
`faulthandler.dump_traceback_later` that wrote them, from a C thread that does
not wait for the GIL. That is only safe while every other thread stands still.
A phone freezes an app in the background and lets it go on later: the timer had
long run out and fired at the very moment all threads began to run again, read
frames that were just being freed, and the process died without a word. In a
test with 12 seconds of standing still it did so in 2 of 8 tries.

What it costs: where one call holds the GIL, the stacks are written when it lets
go and not while it holds it. The thread that made the call is still at it then:
it was asked for the GIL all the time, and gives it up right after the call
returns. A process that never lets go of the GIL again leaves no stacks.

`CIRIS_STALL_DUMP_S` sets the threshold in seconds (default 5); 0 turns it off.
On Android, where an app process inherits no environment, the system property
`debug.ciris.stall_dump_s` does the same.

The watchdog is armed before logging is configured, so its "armed" line goes
nowhere. `announce()` is called when logging is configured and says it again,
with a count of any stall already recorded.
"""

import asyncio
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import IO, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD_S = 5.0
_MAX_FILE_BYTES = 1024 * 1024
_MAX_FRAMES = 100
_ENV = "CIRIS_STALL_DUMP_S"
_ANDROID_PROP = "debug.ciris.stall_dump_s"


def _android_prop() -> str:
    """`adb shell setprop debug.ciris.stall_dump_s N`: an app process inherits no environment."""
    if not (os.environ.get("ANDROID_ROOT") or os.environ.get("ANDROID_DATA")):
        return ""
    try:
        import subprocess

        out = subprocess.run(["getprop", _ANDROID_PROP], capture_output=True, text=True, timeout=5)
        return (out.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def threshold_from_env() -> float:
    """The stall threshold in seconds; 0 means the watchdog is off."""
    raw = os.environ.get(_ENV, "").strip() or _android_prop()
    if not raw:
        return DEFAULT_THRESHOLD_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %.0f s", _ENV, raw, DEFAULT_THRESHOLD_S)
        return DEFAULT_THRESHOLD_S
    return max(0.0, value)


def _identity() -> str:
    """`pid N ciris-agent V`: which process, and which build, wrote a line."""
    from ciris_engine.constants import CIRIS_VERSION

    return f"pid {os.getpid()} ciris-agent {CIRIS_VERSION}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _stack(frame: Optional[FrameType]) -> List[str]:
    lines: List[str] = []
    while frame is not None and len(lines) < _MAX_FRAMES:
        lines.append(f'  File "{frame.f_code.co_filename}", line {frame.f_lineno} in {frame.f_code.co_name}')
        frame = frame.f_back
    return lines if frame is None else [*lines, "  ..."]


def _stacks(first: Optional[int]) -> str:
    """What every thread is doing, the thread `first` before the others. In faulthandler's form."""
    # Without `threading.enumerate`: it takes a lock, and a thread that stands still can have it.
    active: Dict[int, threading.Thread] = dict(getattr(threading, "_active", {}))
    out: List[str] = []
    frames = sys._current_frames()
    for ident in sorted(frames, key=lambda i: i != first):
        thread = active.get(ident)
        name = "the event loop" if ident == first else thread.name if thread is not None else "not Python's"
        out.append(f"Thread 0x{ident:016x} [{name}] (most recent call first):")
        out += [*_stack(frames[ident]), ""]
    return "\n".join(out)


class StallWatchdog:
    """Write all stacks down when the running loop stalls past `threshold_s`."""

    def __init__(self, path: Path, threshold_s: float = DEFAULT_THRESHOLD_S) -> None:
        self.path = path
        self.threshold_s = threshold_s
        self.stalls_seen = 0
        self.armed_since: Optional[str] = None
        self._not_armed: Optional[str] = None
        self._file: Optional[IO[bytes]] = None
        self._task: Optional["asyncio.Task[None]"] = None
        self._loop_thread: Optional[int] = None
        self._who = _identity()  # an import: not while something stands still
        self._stop = threading.Event()
        # Of the stall that may be going on now: since when, and what the thread has seen and done of it.
        self._lock = threading.Lock()
        self._turned_at = 0.0
        self._turned_cpu = 0.0
        self._thread_late = 0.0
        self._written = False

    def start(self) -> bool:
        """Arm the watchdog on the running loop. False when it cannot be armed."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Unbuffered: what is written is on disk before the stall ends.
            self._file = open(self.path, "ab", buffering=0)  # noqa: SIM115 - held for the process's life
        except OSError as exc:
            # The watchdog is a diagnostic, never a reason not to start.
            self._not_armed = f"{type(exc).__name__}: {exc}"
            logger.warning("Stall watchdog not armed: %s", self._not_armed)
            return False
        self._loop_thread = threading.get_ident()
        self._turned_at, self._turned_cpu = time.monotonic(), time.process_time()
        threading.Thread(target=self._watch, name="stall-watch", daemon=True).start()
        self._task = asyncio.get_running_loop().create_task(self._beat(), name="stall-watchdog")
        self.armed_since = _utc_now()
        logger.info(self._armed_line())
        return True

    def _armed_line(self) -> str:
        return (
            f"Stall watchdog armed since {self.armed_since} ({self._who}): loop stalls over "
            f"{self.threshold_s:g} s are written to {self.path}"
        )

    def announce(self) -> None:
        """Say in the log, now that there is one, that the watchdog is armed.

        The watchdog is armed first, before logging is configured, so what
        `start` logged went nowhere. Stalls from before this line are counted
        in it; their stacks are in the file, each dated.
        """
        if self._not_armed is not None:
            logger.warning("Stall watchdog not armed: %s", self._not_armed)
            return
        if self.armed_since is None:
            return
        logger.info(self._armed_line())
        if self.stalls_seen:
            logger.warning(
                "%d event-loop stall(s) were recorded before logging was configured. Stacks, each dated: %s",
                self.stalls_seen,
                self.path,
            )

    def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                self._task.cancel()
            except RuntimeError:
                # The loop it ran on is closed (an in-process restart): nothing to cancel.
                pass
            self._task = None
        with self._lock:
            if self._file is not None:
                try:
                    self._file.close()
                except OSError:
                    pass
                self._file = None

    def _watch(self) -> None:
        """The plain thread. It shares nothing with the loop but the GIL, so how late its own sleeps return says whether
        the GIL could be had."""
        period = min(0.5, self.threshold_s / 4)
        while True:
            before = time.monotonic()
            if self._stop.wait(period):
                return
            now = time.monotonic()
            with self._lock:
                self._thread_late = max(self._thread_late, now - before - period)
                stood_still = now - self._turned_at
                if not self._written and stood_still >= self.threshold_s:
                    self._written = self._write(
                        f"=== {_utc_now()} {self._who}: the event loop has not turned for {stood_still:.1f} s. "
                        f"What every thread is doing ===\n{_stacks(self._loop_thread)}"
                    )

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(self.threshold_s / 4)
            now, cpu = time.monotonic(), time.process_time()
            with self._lock:
                # From one turn to the next. Up to a quarter of the threshold of it is this sleep.
                stalled, cpu_used = now - self._turned_at, cpu - self._turned_cpu
                self._turned_at, self._turned_cpu = now, cpu
                late, self._thread_late = self._thread_late, 0.0
                written, self._written = self._written, False
            if written or stalled >= self.threshold_s:
                self._report(describe_stall(stalled, late, cpu_used), written)

    def _report(self, line: str, written: bool) -> None:
        self.stalls_seen += 1
        # After a freeze the loop can turn before the thread has looked. Then nobody stood still any more.
        where = f"Stacks: {self.path}" if written else "It went on before the stacks could be taken"
        logger.warning("%s %s", line, where)
        with self._lock:
            self._write(f"^ {_utc_now()} {self._who}: {line}\n\n")

    def _write(self, text: str) -> bool:
        if self._file is None:
            return False
        try:
            # An app that is frozen ten times a day writes one each time, and its process can live for weeks.
            if text.startswith("===") and os.fstat(self._file.fileno()).st_size > _MAX_FILE_BYTES:
                os.ftruncate(self._file.fileno(), 0)
            self._file.write(text.encode("utf-8", errors="replace"))
        except OSError:
            return False
        return True


def describe_stall(stalled: float, thread_late: float, cpu_used: float) -> str:
    """One sentence saying how long the loop stalled and what kind of stall it was."""
    if thread_late >= stalled * 0.5:
        scope = (
            f"a plain thread stalled too ({thread_late:.1f} s): the GIL was held by a call that did "
            "not release it, or the whole process was stopped"
        )
    else:
        scope = (
            f"a plain thread kept running (latest {thread_late:.1f} s): only the loop thread was "
            "blocked, by a call made on it"
        )
    work = "computing" if cpu_used >= stalled * 0.5 else "blocked or waiting, not computing"
    return (
        f"Event loop stalled {stalled:.1f} s; {scope}. The process used {cpu_used:.1f} s of CPU "
        f"in that time ({work})."
    )


_installed: Optional[StallWatchdog] = None


def install(logs_dir: Path) -> Optional[StallWatchdog]:
    """Arm one watchdog for this process, on the running loop. Idempotent."""
    global _installed
    threshold = threshold_from_env()
    if threshold <= 0:
        return None
    if _installed is not None:
        _installed.stop()
    watchdog = StallWatchdog(logs_dir / "stall_stacks.log", threshold)
    armed = watchdog.start()
    # Kept even when it could not be armed, so `announce` can say why.
    _installed = watchdog
    return watchdog if armed else None


def announce() -> None:
    """Called when logging is configured: the installed watchdog says it is armed."""
    if _installed is not None:
        _installed.announce()
