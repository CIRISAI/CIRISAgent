#!/usr/bin/env python3
"""A fresh install of a registered version: does it find its files unchanged, and one that was changed, changed?

    pip install ciris-agent==3.1.5                      into a Python of its own
    python registered_install.py --out <new folder>     with that Python, from any folder but a checkout

The installed agent is started as people start it, twice, each time in a new home, and its own file check is read from
its log: once as installed, once with a comment added to one file. Exit 0 only if the first finds every file as it was
registered and the second names exactly one.

Up to 3.1.2 the check looked in the wrong folder, and up to 3.1.4 it compared the hashes in two forms, so every file was
reported changed on a machine where nothing was wrong (CIRISAgent#1290, #1473). No test of ours could see it: what is
compared is what people install and what stands on the registry's nodes.

The agent's node dials no one (`two_places_agent.py`, which lies beside this file or in tools/qa_runner). The registry's
nodes are asked for the public entry and nothing else. On GitHub: .github/workflows/registered-install.yml.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional

HERE = Path(__file__).resolve().parent
CHANGED = "ciris_engine/logic/utils/location_utils.py"
#: How the agent logs what its file check found (attestation/verifier_runner.py).
FOUND = re.compile(
    r"\[attestation\] file_integrity=.*?'files_checked': (?P<checked>\d+).*?'files_passed': (?P<passed>\d+)"
    r".*?'files_failed': (?P<failed>\d+)"
)


class Files(NamedTuple):
    checked: int
    passed: int
    failed: int


def files_in(log: str) -> Optional[Files]:
    """What the newest file check in this log found; None while there is none with numbers."""
    found = None
    for found in FOUND.finditer(log):
        pass
    return Files(*(int(found[name]) for name in Files._fields)) if found else None


def log_of(home: Path) -> str:
    return "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in sorted((home / "logs").glob("*.log")))


def start_and_read(main_py: Path, out: Path, seconds: float) -> Optional[Files]:
    """Start the installed agent in a new home and wait for its file check."""
    home, empty = out / "home", out / "started-in"
    home.mkdir(parents=True)
    empty.mkdir()
    starter = next(f for f in (HERE, HERE.parent / "qa_runner") if (f / "two_places_agent.py").is_file())
    environment: Dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith(("CIRIS_", "PYTHONPATH"))}
    environment.update(
        CIRIS_HOME=str(home),
        CIRIS_TRACE_RUN_KIND="qa",
        PLACE_LISTEN="127.0.0.1:4242",
        PLACE_DIALS="",
        PYTHONUTF8="1",
    )
    command = [sys.executable, str(starter / "two_places_agent.py"), str(main_py), "--adapter", "api", "--port", "8080"]
    with open(out / "agent.txt", "wb") as said:
        agent = subprocess.Popen(command, env=environment, cwd=empty, stdout=said, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                found = files_in(log_of(home))
                if found or agent.poll() is not None:
                    return found
                time.sleep(2)
            return None
        finally:
            agent.terminate()
            try:
                agent.wait(60)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait(30)


def as_expected(whole: Optional[Files], one_changed: Optional[Files]) -> List[str]:
    """What is wrong with the two answers; empty when a fresh install is recognised and a changed one is not."""
    wrong: List[str] = []
    if whole is None:
        wrong.append("as installed: no file check with numbers; is this version registered?")
    elif whole.failed or not whole.checked or whole.passed != whole.checked:
        wrong.append(f"as installed: {whole.passed} of {whole.checked} files are as registered, {whole.failed} are not")
    if one_changed is None:
        wrong.append("with one file changed: no file check with numbers")
    elif one_changed.failed != 1:
        wrong.append(f"with one file changed: {one_changed.failed} files are reported, not 1")
    return wrong


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Does a fresh install of a registered version recognise its files?")
    parser.add_argument("--out", required=True, type=Path, help="a new folder for the two homes and what was said")
    parser.add_argument("--seconds", type=float, default=420.0, help="how long one file check may take")
    args = parser.parse_args(argv)

    spec = importlib.util.find_spec("ciris_engine")
    if spec is None or spec.origin is None:
        raise SystemExit("ciris-agent is not installed in this Python")
    root = Path(spec.origin).resolve().parents[1]
    version = importlib.metadata.version("ciris-agent")
    print(f"ciris-agent {version} in {root}, ciris-server {importlib.metadata.version('ciris-server')}", flush=True)
    if not (root / f"ciris_agent-{version}.dist-info").is_dir():
        raise SystemExit("that is a checkout, not an install: start this from another folder")

    args.out.mkdir(parents=True)
    whole = start_and_read(root / "main.py", args.out / "as-installed", args.seconds)
    print(f"as installed: {whole}", flush=True)
    changed = root / CHANGED
    before = changed.read_bytes()
    changed.write_bytes(before + b"\n# changed after it was installed\n")
    try:
        one_changed = start_and_read(root / "main.py", args.out / "one-changed", args.seconds)
    finally:
        changed.write_bytes(before)
    print(f"with {CHANGED} changed: {one_changed}", flush=True)

    wrong = as_expected(whole, one_changed)
    answer = {"version": version, "as_installed": whole, "one_changed": one_changed, "wrong": wrong}
    (args.out / "registered-install.json").write_text(json.dumps(answer, indent=2), encoding="utf-8")
    print(
        "\n".join(f"NOT AS IT SHOULD BE: {w}" for w in wrong)
        or "A fresh install is recognised, and a changed file is named."
    )
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
