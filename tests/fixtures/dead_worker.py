"""How a test worker ended that ended in the middle of its work.

A crash in native code leaves "Fatal Python error" and a stack in the log. A worker that is ended from outside leaves
nothing: 3.1.3's release run lost one that way, and nobody can say any more who ended it. It was hardly the memory: the
same part of the tests needs 3.2 GB for all four workers.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from typing import Any, List, Optional

import pytest

_SYSTEM_SAYS = ("Out of memory", "oom-kill", "Killed process", "segfault", "traps:")


def how_it_ended(code: Optional[int]) -> str:
    if code is None:
        return "nobody knows how"
    if code < 0:
        try:
            return f"ended by {signal.Signals(-code).name}"
        except ValueError:
            return f"ended by signal {-code}"
    return f"it left with exit code {code}"


def memory_left() -> str:
    """What the machine has free now, after the worker's own share came back, and what lies in /dev/shm."""
    said: List[str] = []
    try:
        with open("/proc/meminfo", encoding="ascii") as lines:
            kb = {name: int(rest.split()[0]) for name, _, rest in (line.partition(":") for line in lines)}
        said.append(f"{kb['MemAvailable'] / 2**20:.1f} of {kb['MemTotal'] / 2**20:.1f} GB of memory free")
    except (OSError, KeyError, ValueError, IndexError):
        pass
    if os.path.isdir("/dev/shm"):
        used = shutil.disk_usage("/dev/shm")
        said.append(f"/dev/shm holds {used.used / 2**30:.1f} of {used.total / 2**30:.1f} GB")
    return ", ".join(said)


def what_the_system_says() -> List[str]:
    """The kernel's own lines about it. Only on GitHub's machines: nowhere else does a test ask for sudo."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or not sys.platform.startswith("linux"):
        return []
    try:
        log = subprocess.run(["sudo", "-n", "dmesg"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line for line in log.splitlines() if any(word in line for word in _SYSTEM_SAYS)][-4:]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    if not error:
        return  # its work was done
    process = getattr(getattr(node.gateway, "_io", None), "popen", None)
    try:
        code = process.wait(timeout=10) if process is not None else None
    except subprocess.TimeoutExpired:
        code = None
    lines = [f"[dead worker] {node.gateway.id}: {how_it_ended(code)}; {memory_left()}"]
    lines += [f"[dead worker] the system says: {line}" for line in what_the_system_says()]
    print("\n" + "\n".join(lines), file=sys.stderr, flush=True)
