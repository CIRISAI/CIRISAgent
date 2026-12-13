"""Mirror one file from the Android app's private storage onto the runner, every few seconds (CIRISHarness legs).

The log gate reads `{incidents_log}` on the runner, and the app's incidents log lives in its private files dir, which
only `run-as <package>` reads on a debuggable build. AndroidHost (tools/qa_runner/harness_adapters.py) starts this at
`node` and stops it at teardown, after one last copy. Standard library only: it runs on the harness's Python.

    python3 tools/qa_runner/harness_android_mirror.py --adb ADB --serial S --package P \
        --remote files/ciris/logs/incidents_latest.log --out HOST_FILE [--interval 3] [--once]
"""

from __future__ import annotations

import argparse
import subprocess
import time
from pathlib import Path
from typing import List, Optional


def pull(adb: str, serial: str, package: str, remote: str, out: Path) -> bool:
    """One copy. The host file is replaced only by a successful, non-empty read (a failed read keeps the last)."""
    try:
        r = subprocess.run([adb, "-s", serial, "exec-out", "run-as", package, "cat", remote],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0 or not r.stdout:
        return False
    tmp = out.with_name(out.name + ".part")
    tmp.write_bytes(r.stdout)
    tmp.replace(out)
    return True


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adb", required=True)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--package", required=True)
    ap.add_argument("--remote", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.once:
        return 0 if pull(args.adb, args.serial, args.package, args.remote, args.out) else 1
    while True:
        pull(args.adb, args.serial, args.package, args.remote, args.out)
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
