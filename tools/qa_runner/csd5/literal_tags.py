"""The ratchet on literal UI tags in the QA runner's client-driving modules (CSD/5).

Under CIRISClient's CSD/5 standard (FSD/CSD5.md) a test tag is written by nobody: it is derived from a card's
`csd:view` / `csd:acts`, and the five-platform flows are the tie between the card and the Kotlin. A scenario that
names a tag as a string literal is an assumption about the client that nothing checks. This counts those literals,
per file, in the modules that drive the client; the count may only fall as scenarios move to card-instance names
resolved against the client's exported tag table.

    python3 -m tools.qa_runner.csd5.literal_tags            # check against the baseline
    python3 -m tools.qa_runner.csd5.literal_tags --write    # re-record (only to lower it)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parents[3]
BASELINE = Path(__file__).with_name("literal_tags_baseline.json")

#: The modules that drive the client UI. Backend test modules use some of the same words (`step_`, `state_`) as
#: event or field names, which are not tags.
SCOPE = ("tools/qa_runner/modules/web_ui", "tools/qa_runner/modules/mobile")
SCOPE_FILES = ("tools/qa_runner/cross_platform_chat.py", "tools/qa_runner/modules/desktop_viz.py")

#: The registry's tag prefixes (CIRISClient packaging/csd5/ui_primitives.json), the shell's four, and `menu`, which
#: the legacy screens still use.
PREFIXES = (
    "card txt row scope chip btn mi receipt state stat sheet opt pick input step ceremony chain code qr scan msg note "
    "conscience lens canvas doc media circle tab nav screen menu"
).split()
TAG = re.compile(r"[\"']((?:%s)_[a-z0-9_]+(?:\.[A-Za-z0-9_-]+)?)[\"']" % "|".join(PREFIXES))


def files() -> list[Path]:
    out = [p for d in SCOPE for p in sorted((ROOT / d).rglob("*.py"))] + [ROOT / f for f in SCOPE_FILES]
    return [p for p in out if p.exists() and not p.name.startswith("test_")]


def count() -> Dict[str, int]:
    found = {}
    for p in files():
        n = len(TAG.findall(p.read_text(encoding="utf-8")))
        if n:
            found[str(p.relative_to(ROOT))] = n
    return found


def check(baseline: Dict[str, int], now: Dict[str, int]) -> list[str]:
    """Each file at or under its baseline; a file not in the baseline has none."""
    return [
        f"{f}: {n} literal tag(s), baseline {baseline.get(f, 0)}"
        for f, n in sorted(now.items())
        if n > baseline.get(f, 0)
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="re-record the baseline; refuses to raise any file")
    args = ap.parse_args(argv)
    now = count()
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    if args.write:
        grew = check(baseline, now) if baseline else []
        if grew:
            print("refusing to raise the baseline:\n  " + "\n  ".join(grew))
            return 1
        BASELINE.write_text(json.dumps(now, indent=1, sort_keys=True) + "\n")
        print(f"baseline: {sum(now.values())} literal tag(s) in {len(now)} file(s)")
        return 0
    grew = check(baseline, now)
    print(f"{sum(now.values())} literal tag(s) in {len(now)} file(s); baseline {sum(baseline.values())}")
    if grew:
        print("more literal tags than the baseline (name a CSD/5 card instance instead):\n  " + "\n  ".join(grew))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
