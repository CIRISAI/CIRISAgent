"""Say what the interpreter was doing when the event loop stopped turning.

A phone on 3.0.8 answered nothing for 19 seconds: chat history and the trust
read both waited, and no log line was written by any thread. The log could
say THAT it happened (a gap) but not WHAT held the loop, because whatever
holds the loop (or the GIL) also stops everything that could report on it.

`faulthandler.dump_traceback_later` is the one reporter that does not need
the GIL: a C thread writes every Python thread's stack straight to a file
descriptor. The loop re-arms that timer while it turns; when it stops turning
for longer than the threshold the timer fires and the stacks are on disk
before the stall ends.

Three facts are recorded for each stall, in `logs/stall_stacks.log` and as one
WARNING in the main log once the loop turns again:

  * the stacks (which frame the loop thread, and every other thread, was in);
  * whether a second, plain thread stalled too. If it did, the GIL was held
    or the whole process was stopped; if it did not, only the loop was blocked;
  * the CPU time the process used across the stall. Near zero means it was
    blocked or frozen, about one core means something was computing.

`CIRIS_STALL_DUMP_S` sets the threshold in seconds (default 5); 0 turns it off.
On Android, where an app process inherits no environment, the system property
`debug.ciris.stall_dump_s` does the same.
"""

import asyncio
import faulthandler
import logging
import os
import threading
import time
from pathlib import Path
from typing import IO, Optional

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD_S = 5.0
_MAX_FILE_BYTES = 1024 * 1024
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


class _ThreadHeartbeat:
    """A plain thread that notes how late its own sleeps return.

    It shares nothing with the event loop except the GIL, so the longest
    overshoot it saw across a loop stall says whether the GIL was available.
    """

    def __init__(self, period_s: float) -> None:
        self._period = period_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._worst = 0.0
        self._thread = threading.Thread(target=self._run, name="stall-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def take_worst(self) -> float:
        """The longest overshoot since the last call, in seconds."""
        with self._lock:
            worst, self._worst = self._worst, 0.0
        return worst

    def _run(self) -> None:
        while not self._stop.is_set():
            before = time.monotonic()
            self._stop.wait(self._period)
            late = time.monotonic() - before - self._period
            if late > 0:
                with self._lock:
                    self._worst = max(self._worst, late)


class StallWatchdog:
    """Dump all stacks when the running loop stalls past `threshold_s`."""

    def __init__(self, path: Path, threshold_s: float = DEFAULT_THRESHOLD_S) -> None:
        self.path = path
        self.threshold_s = threshold_s
        self._file: Optional[IO[str]] = None
        self._task: Optional["asyncio.Task[None]"] = None
        self._heartbeat = _ThreadHeartbeat(period_s=min(0.5, threshold_s / 4))
        self.stalls_seen = 0

    def start(self) -> bool:
        """Arm the watchdog on the running loop. False when it cannot be armed."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > _MAX_FILE_BYTES:
                self.path.unlink()
            self._file = open(self.path, "a", encoding="utf-8")  # noqa: SIM115 - held for the process's life
            faulthandler.dump_traceback_later(self.threshold_s, repeat=False, file=self._file)
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            # No real file descriptor, or a build without faulthandler: the
            # watchdog is a diagnostic, never a reason not to start.
            logger.warning("Stall watchdog not armed: %s: %s", type(exc).__name__, exc)
            self._close()
            return False
        self._heartbeat.start()
        self._task = asyncio.get_running_loop().create_task(self._beat(), name="stall-watchdog")
        logger.info("Stall watchdog armed: loop stalls over %.0f s are written to %s", self.threshold_s, self.path)
        return True

    def stop(self) -> None:
        if self._task is not None:
            try:
                self._task.cancel()
            except RuntimeError:
                # The loop it ran on is closed (an in-process restart): nothing to cancel.
                pass
            self._task = None
        self._heartbeat.stop()
        try:
            faulthandler.cancel_dump_traceback_later()
        except (RuntimeError, AttributeError):
            pass
        self._close()

    def _close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

    async def _beat(self) -> None:
        period = self.threshold_s / 4
        last = time.monotonic()
        last_cpu = time.process_time()
        while True:
            await asyncio.sleep(period)
            now = time.monotonic()
            cpu = time.process_time()
            stalled = now - last - period
            thread_late = self._heartbeat.take_worst()
            if stalled >= self.threshold_s:
                self._report(stalled, thread_late, cpu - last_cpu)
            last, last_cpu = now, cpu
            if self._file is not None:
                faulthandler.dump_traceback_later(self.threshold_s, repeat=False, file=self._file)

    def _report(self, stalled: float, thread_late: float, cpu_used: float) -> None:
        self.stalls_seen += 1
        line = describe_stall(stalled, thread_late, cpu_used)
        logger.warning("%s Stacks at the %.0f s mark: %s", line, self.threshold_s, self.path)
        if self._file is not None:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            self._file.write(f"^ {stamp} {line}\n\n")
            self._file.flush()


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
    _installed = watchdog if watchdog.start() else None
    return _installed
