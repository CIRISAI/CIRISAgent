#!/usr/bin/env python3
"""Which machine a benchmark ran on, and how fast it is at three fixed pieces of work.

The Memory Benchmark's 1000-message stage has a time limit, and the hosted runners differ. Without these lines a run that
was slow because its machine was slow cannot be told from one that was slow because the agent got slower. (2026-12-31:
two runs took 959 and 984 of 1000 messages inside the 600 s; the same code took all of them in 403 s on two other
runners. Which processors the slow two had, nothing said.)
"""
import hashlib
import os
import platform
import sqlite3
import sys
import tempfile
import time
from typing import Callable, Sequence


def cpu_model() -> str:
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as lines:
            for line in lines:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def timed(work: Callable[[], None]) -> float:
    start = time.perf_counter()
    work()
    return time.perf_counter() - start


def loop() -> None:
    total = 0
    for i in range(20_000_000):
        total += i * i % 7


def hashing() -> None:
    hashlib.sha256(b"x" * 400_000_000).hexdigest()


def commits() -> None:
    with tempfile.TemporaryDirectory() as folder:
        db = sqlite3.connect(os.path.join(folder, "speed.db"))
        db.execute("pragma journal_mode=wal")
        db.execute("create table t (a, b)")
        for i in range(2000):
            db.execute("insert into t values (?, ?)", (i, "x" * 200))
            db.commit()
        db.close()


def line(when: str, took: Sequence[float]) -> str:
    """The line a reader of the log looks for: `Speed:` at the start of a job, `Speed at the end:` after its work."""
    name = f"Speed {when}" if when else "Speed"
    return f"{name}: python loop {took[0]:.2f} s, sha256 of 400 MB {took[1]:.2f} s, 2000 sqlite commits {took[2]:.2f} s"


def report(when: str = "") -> None:
    """`when` names a second measurement, such as "at the end": a hosted machine does not give the same all the time,
    and one figure from before the work cannot show that (CIRISAgent#1572)."""
    print(f"CPU: {os.cpu_count()} cores, {cpu_model()}")
    print(line(when, (timed(loop), timed(hashing), timed(commits))))


if __name__ == "__main__":
    report(" ".join(sys.argv[1:]))
