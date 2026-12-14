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

EVERY DUMP IS DATED, AND EVERY DUMP IS REPORTED. A bundle from a phone on 3.0.9
held two dumps headed only "Timeout (0:00:02)!" and no line about either in
the main log, so neither could be placed in time or tied to a run. Three
things were wrong, and each is closed here:

  * faulthandler writes no time. Before each timer is armed the loop now
    writes one line with the UTC time, the pid and the agent version. A timer
    that does not fire has its line removed when the next is armed, so the
    file holds one such line per dump, directly above it, and one for the
    timer armed now. The line is on disk before the stall, so a process that
    never turns its loop again still leaves a dated dump. When the loop does
    turn, a second dated line goes directly below the dump.
  * the report was keyed to arithmetic that disagreed with the timer. The
    timer fires `threshold` after it was armed; the report waited for the loop
    to be `threshold` late for a sleep of `threshold / 4`, so a stall between
    0.75 and 1.0 of the threshold wrote a dump and no report. The report is now
    keyed to the dump: the file grew past the timer's line, so the timer fired.
  * the watchdog is armed before logging is configured, so its "armed" line
    went nowhere. `announce()` is called when logging is configured and says
    it again, with a count of any stall already recorded.

Removing a line means cutting the file back, which is only safe for a file
with one writer. Two agents started from one directory share `logs/`, so the
watchdog takes an advisory lock on the file: the process that holds it dates
its timers as above; one that does not (or a platform with no `flock`) only
appends, and dates each dump with the line below it.
"""

import asyncio
import faulthandler
import logging
import os
import threading
import time
from datetime import datetime, timezone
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


def _identity() -> str:
    """`pid N ciris-agent V`: which process, and which build, wrote a line."""
    from ciris_engine.constants import CIRIS_VERSION

    return f"pid {os.getpid()} ciris-agent {CIRIS_VERSION}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _sole_writer(fd: int) -> bool:
    """True when this process holds the file's advisory lock, so it may cut the file back."""
    try:
        import fcntl
    except ImportError:
        # Windows: no flock. The file is only ever appended to there.
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


class StallWatchdog:
    """Dump all stacks when the running loop stalls past `threshold_s`."""

    def __init__(self, path: Path, threshold_s: float = DEFAULT_THRESHOLD_S) -> None:
        self.path = path
        self.threshold_s = threshold_s
        self._file: Optional[IO[bytes]] = None
        self._task: Optional["asyncio.Task[None]"] = None
        self._heartbeat = _ThreadHeartbeat(period_s=min(0.5, threshold_s / 4))
        self.stalls_seen = 0
        self.armed_since: Optional[str] = None
        self._not_armed: Optional[str] = None
        # True while this process is the file's one writer and dates each timer
        # before arming it. Then everything before `_kept` is past dumps and
        # their lines, and `_armed_end` is where the armed timer's line ends:
        # the file is longer than that only if the timer fired.
        self._dated = False
        self._kept = 0
        self._armed_end = 0
        self._armed_at = 0.0
        self._armed_cpu = 0.0

    def start(self) -> bool:
        """Arm the watchdog on the running loop. False when it cannot be armed."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > _MAX_FILE_BYTES:
                self.path.unlink()
            # Unbuffered bytes: the timer's C thread and this class write the
            # same descriptor, and a dated line must be on disk before a stall.
            self._file = open(self.path, "ab", buffering=0)  # noqa: SIM115 - held for the process's life
            self._dated = _sole_writer(self._file.fileno())
            self._kept = os.fstat(self._file.fileno()).st_size
            self._arm()
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            # No real file descriptor, or a build without faulthandler: the
            # watchdog is a diagnostic, never a reason not to start.
            self._not_armed = f"{type(exc).__name__}: {exc}"
            logger.warning("Stall watchdog not armed: %s", self._not_armed)
            self._drop_armed_line()
            self._close()
            return False
        self._heartbeat.start()
        self._task = asyncio.get_running_loop().create_task(self._beat(), name="stall-watchdog")
        self.armed_since = _utc_now()
        logger.info(self._armed_line())
        return True

    def _armed_line(self) -> str:
        return (
            f"Stall watchdog armed since {self.armed_since} ({_identity()}): loop stalls over "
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
        self._drop_armed_line()
        self._close()

    def _drop_armed_line(self) -> None:
        """Remove the dated line of a timer that will now never fire."""
        if self._file is None or not self._dated:
            return
        try:
            if os.fstat(self._file.fileno()).st_size == self._armed_end:
                os.ftruncate(self._file.fileno(), self._kept)
        except OSError:
            pass

    def _close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

    def _arm(self) -> None:
        """Date a new timer, then start it. The previous timer must be cancelled already."""
        if self._file is None:
            return
        fd = self._file.fileno()
        if self._dated:
            try:
                # The previous timer did not fire, or its dump is before
                # `_kept`: cut back to the last thing worth keeping, or the
                # file would gain a line every `threshold / 4` seconds for ever.
                os.ftruncate(fd, self._kept)
                self._file.write(
                    f"=== {_utc_now()} {_identity()}: the event loop turned. Stacks directly below this line "
                    f"were taken {self.threshold_s:g} s after it, the loop not having turned since ===\n".encode()
                )
            except OSError as exc:
                # A file that cannot be cut back must not grow without bound.
                # Stop dating timers; each dump is still dated by its report.
                self._dated = False
                logger.warning("Stall watchdog: each dump is now dated by the line below it only: %s", exc)
            self._armed_end = os.fstat(fd).st_size
        self._armed_at = time.monotonic()
        self._armed_cpu = time.process_time()
        faulthandler.dump_traceback_later(self.threshold_s, repeat=False, file=self._file)

    def _timer_fired(self, now: float) -> bool:
        """True when the timer armed last wrote its stacks. Call with the timer cancelled."""
        if self._file is not None and self._dated:
            # The one writer: the file is longer than the timer's dated line.
            return os.fstat(self._file.fileno()).st_size > self._armed_end
        # A shared file's size says nothing about this process: go by the clock
        # the timer itself runs on. It fires `threshold_s` after it is armed.
        return now - self._armed_at >= self.threshold_s

    async def _beat(self) -> None:
        period = self.threshold_s / 4
        while True:
            await asyncio.sleep(period)
            now = time.monotonic()
            cpu = time.process_time()
            # Returns once a dump in progress is complete, so the size is final.
            faulthandler.cancel_dump_traceback_later()
            fired = self._timer_fired(now)
            # How long the loop went without turning, measured as the timer
            # measures it: from the arming. Up to `period` of it is this sleep.
            stalled = now - self._armed_at
            thread_late = self._heartbeat.take_worst()
            if fired:
                self._report(stalled, thread_late, cpu - self._armed_cpu)
            self._arm()

    def _report(self, stalled: float, thread_late: float, cpu_used: float) -> None:
        self.stalls_seen += 1
        line = describe_stall(stalled, thread_late, cpu_used)
        logger.warning("%s Stacks at the %g s mark: %s", line, self.threshold_s, self.path)
        if self._file is not None:
            try:
                self._file.write(f"^ {_utc_now()} {_identity()}: {line}\n\n".encode())
                self._kept = os.fstat(self._file.fileno()).st_size
            except OSError:
                pass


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
