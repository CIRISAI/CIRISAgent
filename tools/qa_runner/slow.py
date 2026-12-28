"""So much processor for one device, and how much it has used (Linux, cgroup v2, root)."""

import re
import subprocess
import time
from pathlib import Path

from tools.qa_runner.two_places import Failed

CGROUP = Path("/sys/fs/cgroup")


class Slow:
    """So much processor for one device, and how much it has used."""

    @staticmethod
    def prepare() -> None:
        subprocess.run(["mount", "-o", "remount,rw", str(CGROUP)], check=True)
        (CGROUP / "rest").mkdir(exist_ok=True)
        for _ in range(50):  # none may be left in the root, and one can be born while the others move
            for pid in (CGROUP / "cgroup.procs").read_text().split():
                try:
                    (CGROUP / "rest" / "cgroup.procs").write_text(pid)
                except OSError:
                    pass
            try:
                (CGROUP / "cgroup.subtree_control").write_text("+cpu")
                return
            except OSError:
                time.sleep(0.2)
        raise Failed("the processor of a device cannot be limited here")

    def __init__(self, name: str) -> None:
        self.dir = CGROUP / name
        self.dir.mkdir(exist_ok=True)

    def cores(self, n: float) -> None:
        (self.dir / "cpu.max").write_text(f"{int(n * 100000)} 100000" if n else "max 100000")

    def holds(self, pid: int) -> None:
        (self.dir / "cgroup.procs").write_text(str(pid))

    def used(self) -> float:
        """Processor seconds since the start."""
        return int(re.search(r"usage_usec (\d+)", (self.dir / "cpu.stat").read_text()).group(1)) / 1e6  # type: ignore[union-attr]
