"""Say what this process was doing while something in it was slow.

A phone upgraded to 3.0.13 took 10 to 30 s to answer reads of chats, contacts
and notes. Its log said how long each took and nothing about why: the node runs
in this process, on its own threads and the same database, so "slow" can mean
too much computing, threads waiting for a core, the disk, or a lock with nobody
computing at all. Each of those leaves a different line here:

    [BUSY] 10.0 s, 35 s after start: 3.10 of 8 cores (ciris-node x8 2.20, resource-monitor 0.60);
    waited for a core 0.4 s; disk read 52.1 MB, written 3.0 MB, 2 threads on it; database 180 MB,
    wal 64 MB; memory 830 MB; 74 threads

  * many cores used: the threads named are the ones computing;
  * a long wait for a core: the phone gave the process too little processor;
  * a lot of disk, or threads on it: the storage;
  * a slow answer beside a quiet line: something held a lock, or waited on the network.

One line per window for the first minutes after a start, and again after the
process was suspended (a phone in the background); then one a minute while busy
and one every five minutes otherwise. A plain thread does it, so it keeps
reporting while the event loop is stopped. Names and numbers only: no content,
no paths, no addresses.

The thread, core-wait and disk figures come from /proc (Linux and Android).
Elsewhere the line has the process's total alone.
"""

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

WINDOW_S = 10.0
EVERY_WINDOW_FOR_S = 300.0
BUSY_EVERY_S = 60.0
QUIET_EVERY_S = 300.0
#: What counts as busy once the every-window phase is over.
BUSY_CORES = 0.8
BUSY_CORE_WAIT = 0.5
BUSY_DISK_BYTES_PER_S = 2_000_000
_TOP = 5
_TASKS = Path("/proc/self/task")


@dataclass(frozen=True)
class ThreadUse:
    """One thread's totals since it started."""

    name: str
    cpu_s: float
    waited_s: float
    on_disk: bool


@dataclass(frozen=True)
class Sample:
    """The process at one moment. Totals, so two samples make a window."""

    at: float
    wall: float
    cpu_s: float
    threads: Dict[int, ThreadUse] = field(default_factory=dict)
    read_bytes: int = 0
    written_bytes: int = 0
    memory_bytes: int = 0
    files: Tuple[Tuple[str, int], ...] = ()


def _ticks() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100.0


def _read_thread(task: Path, python_names: Dict[int, str], ticks: float) -> ThreadUse:
    # `tid (name) state ...`: the name can hold spaces and brackets, so split after the last one.
    head, _, rest = (task / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")
    fields = rest.split()
    waited = 0.0
    try:
        waited = int((task / "schedstat").read_text().split()[1]) / 1e9
    except (OSError, IndexError, ValueError):
        pass  # not every kernel has it
    name = python_names.get(int(task.name)) or head.split("(", 1)[-1]
    return ThreadUse(name=name, cpu_s=(int(fields[11]) + int(fields[12])) / ticks, waited_s=waited, on_disk=fields[0] == "D")


def _read_threads(tasks: Path) -> Dict[int, ThreadUse]:
    names = {t.native_id: t.name for t in threading.enumerate() if t.native_id is not None}
    ticks = _ticks()
    out: Dict[int, ThreadUse] = {}
    try:
        entries = list(tasks.iterdir())
    except OSError:
        return out
    for task in entries:
        try:
            out[int(task.name)] = _read_thread(task, names, ticks)
        except (OSError, ValueError, IndexError):
            continue  # the thread ended while it was being read
    return out


def _read_numbers(path: Path) -> Dict[str, int]:
    """`key: 123 ...` lines."""
    out: Dict[str, int] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition(":")
            words = value.split()
            if words and words[0].isdigit():
                out[key] = int(words[0])
    except OSError:
        pass
    return out


def _sizes(database: Optional[Path]) -> Tuple[Tuple[str, int], ...]:
    if database is None:
        return ()
    out = []
    for label, path in (("database", database), ("wal", Path(f"{database}-wal"))):
        try:
            out.append((label, path.stat().st_size))
        except OSError:
            continue
    from ciris_engine.logic.persistence.store_size import folder_size, store_folder

    folder = store_folder(database)
    if folder.is_dir():
        out.append(("store", folder_size(folder)))
    return tuple(out)


def take_sample(database: Optional[Path] = None, tasks: Path = _TASKS) -> Sample:
    io = _read_numbers(tasks.parent / "io")
    return Sample(
        at=time.monotonic(),
        wall=time.time(),
        cpu_s=time.process_time(),
        threads=_read_threads(tasks),
        read_bytes=io.get("read_bytes", 0),
        written_bytes=io.get("write_bytes", 0),
        memory_bytes=_read_numbers(tasks.parent / "status").get("VmRSS", 0) * 1024,
        files=_sizes(database),
    )


def _group(name: str) -> str:
    """Pool threads differ by a number: `tokio-rt-worker-3` and `ThreadPoolExecutor-0_2` are one pool each."""
    return re.sub(r"[-_ #]*\d+(?:_\d+)?$", "", name) or name


@dataclass(frozen=True)
class Window:
    """What happened between two samples."""

    seconds: float
    cores: float
    waited_s: float
    disk_bytes_per_s: float
    line: str

    @property
    def busy(self) -> bool:
        return (
            self.cores >= BUSY_CORES
            or self.waited_s >= BUSY_CORE_WAIT * self.seconds
            or self.disk_bytes_per_s >= BUSY_DISK_BYTES_PER_S
        )


def _busiest(before: Sample, after: Sample, seconds: float) -> List[str]:
    used: Dict[str, Tuple[int, float]] = {}
    for tid, now in after.threads.items():
        then = before.threads.get(tid)
        spent = now.cpu_s - (then.cpu_s if then else 0.0)
        count, total = used.get(_group(now.name), (0, 0.0))
        used[_group(now.name)] = (count + 1, total + max(0.0, spent))
    top = sorted(used.items(), key=lambda item: item[1][1], reverse=True)[:_TOP]
    return [f"{name}{f' x{n}' if n > 1 else ''} {cpu / seconds:.2f}" for name, (n, cpu) in top if cpu / seconds >= 0.01]


def _mb(size: float) -> str:
    return f"{size / 1e6:.1f} MB" if size < 10e6 else f"{size / 1e6:.0f} MB"


def compare(before: Sample, after: Sample, since_start_s: float) -> Window:
    seconds = max(after.at - before.at, 0.001)
    cores = max(0.0, after.cpu_s - before.cpu_s) / seconds
    waited = sum(
        max(0.0, now.waited_s - (before.threads[tid].waited_s if tid in before.threads else 0.0))
        for tid, now in after.threads.items()
    )
    read, written = after.read_bytes - before.read_bytes, after.written_bytes - before.written_bytes
    busiest = _busiest(before, after, seconds)
    parts = [f"{cores:.2f} of {os.cpu_count() or '?'} cores" + (f" ({', '.join(busiest)})" if busiest else "")]
    if after.threads:
        on_disk = sum(t.on_disk for t in after.threads.values())
        parts.append(f"waited for a core {waited:.1f} s")
        parts.append(f"disk read {_mb(read)}, written {_mb(written)}" + (f", {on_disk} threads on it" if on_disk else ""))
    if after.files:
        parts.append(", ".join(f"{label} {_mb(size)}" for label, size in after.files))
    if after.memory_bytes:
        parts.append(f"memory {_mb(after.memory_bytes)}")
    if after.threads:
        parts.append(f"{len(after.threads)} threads")
    line = f"[BUSY] {seconds:.1f} s, {since_start_s:.0f} s after start: {'; '.join(parts)}"
    return Window(seconds, cores, waited, (read + written) / seconds, line)


class BusyProbe:
    """Samples on its own thread and logs a window when it is due."""

    def __init__(self, database: Optional[Path] = None, window_s: float = WINDOW_S) -> None:
        self._database = database
        self._window_s = window_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="busy-probe", daemon=True)
        self._started = time.monotonic()
        self._closely_until = self._started + EVERY_WINDOW_FOR_S
        self._last_said = 0.0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def due(self, window: Window, now: float) -> bool:
        """Whether this window is logged: all of them at first, then fewer."""
        if now <= self._closely_until:
            return True
        return now - self._last_said >= (BUSY_EVERY_S if window.busy else QUIET_EVERY_S)

    def suspended_for(self, before: Sample, after: Sample) -> float:
        """Seconds the process was not running beyond the window: frozen, or the phone asleep."""
        return max(after.at - before.at, after.wall - before.wall) - self._window_s

    def observe(self, before: Sample, after: Sample) -> None:
        away = self.suspended_for(before, after)
        if away > 2 * self._window_s:
            # Coming back is a start as far as slowness goes: watch closely again.
            self._closely_until = after.at + EVERY_WINDOW_FOR_S
            logger.info("[BUSY] the process was suspended for about %.0f s; watching closely again", away)
        window = compare(before, after, after.at - self._started)
        if self.due(window, after.at):
            self._last_said = after.at
            logger.info("%s", window.line)

    def _run(self) -> None:
        before = take_sample(self._database)
        while not self._stop.wait(self._window_s):
            try:
                after = take_sample(self._database)
                self.observe(before, after)
                before = after
            except Exception as exc:  # noqa: BLE001 - a diagnostic never takes anything down
                logger.warning("[BUSY] probe stopped: %s: %s", type(exc).__name__, exc)
                return


_installed: Optional[BusyProbe] = None


def install(database: Optional[Path] = None) -> BusyProbe:
    """One probe for this process; a second call replaces the first (an in-process restart)."""
    global _installed
    if _installed is not None:
        _installed.stop()
    _installed = BusyProbe(database)
    _installed.start()
    return _installed

