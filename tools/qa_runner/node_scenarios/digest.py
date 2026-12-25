#!/usr/bin/env python3
"""What a run of the node scenarios found, in one line per step: `digest.py <log>`. Exit 1 when something is red.

Red before `roll:` is what the OLD version does, and is why the scenario exists; only what comes after the update counts
when both versions are given."""

import json
import sys
from pathlib import Path

SHOWN = (
    "room",
    "came",
    "late",
    "taps",
    "rows",
    "seen",
    "missing",
    "want",
    "got",
    "slowest_ms",
    "before_ms",
    "during_ms",
    "secs",
    "machine_load",
    "n",
    "error",
    "answers",
)


def main() -> int:
    steps = []
    for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith('{"t"'):
            try:
                steps.append(json.loads(line))
            except ValueError:
                continue
    rolled = max((i for i, s in enumerate(steps) if str(s.get("step", "")).startswith("roll:")), default=-1)
    red = 0
    for i, step in enumerate(steps):
        bad = step.get("verdict") in ("FAIL", "BROKEN")
        counts = bad and i > rolled
        red += counts
        if bad or str(step.get("step", "")).split(":")[0] in (
            "tap",
            "pages",
            "everywhere",
            "end_read",
            "mute_relay",
            "roll",
            "burst",
            "restart",
            "at_rest",
            "known",
        ):
            word = "RED " if counts else "old " if bad else "late" if step.get("late") else "ok  "
            print(
                word, step.get("t"), step.get("step"), step.get("means", ""), {k: step[k] for k in SHOWN if k in step}
            )
    if not steps or not any(
        s.get("step") in ("end_read", "end_read_NOT", "mute_relay", "burst", "burst_NOT", "restart", "restart_NOT")
        for s in steps
    ):
        print("RED  the scenario did not get to its end")
        red += 1
    print(f"{red} red")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
