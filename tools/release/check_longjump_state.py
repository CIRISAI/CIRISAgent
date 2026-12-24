#!/usr/bin/env python3
"""After a long upgrade: is what the old database held still there?

A healthy start does not show it. An agent that opened a new store beside the old one, or lost the owner's account on the
way, answers every health check like a new installation (2.7.9 to 2.9.14 did exactly that). So the job counts before the
start and after it: the accounts of people, by name and switched on, and the rows a person would miss. A start may add
rows; it may not lose one.

    check_longjump_state.py --home DIR --emit-baseline FILE     before the start
    check_longjump_state.py --home DIR --baseline FILE          after it

Exit 0 when everything is there. The keys of a captured agent are never part of what is kept on GitHub, so whether the
device is still the same one is not tested here; the Android update test does that.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Dict, List, TypedDict

#: The accounts, by the names the table has had.
ACCOUNTS = ("cirislens_wa_cert", "wa_cert")
#: Accounts the agent makes for itself at every start show nothing.
MINTED_SUFFIX = "_observer"
MINTED_NAMES = {"CIRIS System Authority"}
#: What a person would miss: the agent's memory, what it was asked, what it thought, every signed statement, every key.
KEPT = ("cirisgraph_nodes", "cirislens_tasks", "cirislens_thoughts", "ceg_statements", "federation_keys")


class Held(TypedDict):
    people: List[str]
    rows: Dict[str, int]


def held(home: Path) -> Held:
    """What the agent's database under `home` holds."""
    found = [p for p in home.rglob("ciris_engine.db") if p.is_file()]
    if len(found) != 1:
        raise SystemExit(
            f"::error::one ciris_engine.db was expected under {home}, found {len(found)}: nothing was tested"
        )
    with sqlite3.connect(f"{found[0].resolve().as_uri()}?mode=ro", uri=True) as db:
        tables = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        names = {
            str(name)
            for table in ACCOUNTS
            if table in tables
            for (name,) in db.execute(f"SELECT name FROM {table} WHERE active")  # nosec B608 - names from above
        }
        rows = {
            t: int(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in KEPT if t in tables
        }  # nosec B608
    return {"people": sorted(n for n in names if not n.endswith(MINTED_SUFFIX) and n not in MINTED_NAMES), "rows": rows}


def lost(before: Held, after: Held) -> List[str]:
    """What is missing after the start, in words."""
    said = [
        f"the account of {name!r} is gone or switched off" for name in before["people"] if name not in after["people"]
    ]
    return said + [
        f"{table}: {count} rows before, {after['rows'].get(table, 0)} after"
        for table, count in before["rows"].items()
        if after["rows"].get(table, 0) < count
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", type=Path, required=True, help="the folder with the agent's database")
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--emit-baseline", type=Path, metavar="FILE")
    what.add_argument("--baseline", type=Path, metavar="FILE")
    args = ap.parse_args()

    now = held(args.home)
    print(json.dumps(now))
    if args.emit_baseline:
        if not now["people"] or not any(now["rows"].values()):
            print(
                "::error::the old database has no account of a person, or no rows: it cannot show that anything survives"
            )
            return 1
        args.emit_baseline.write_text(json.dumps(now), encoding="utf-8")
        return 0
    missing = lost(json.loads(args.baseline.read_text(encoding="utf-8")), now)
    for line in missing:
        print(f"::error::{line}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
