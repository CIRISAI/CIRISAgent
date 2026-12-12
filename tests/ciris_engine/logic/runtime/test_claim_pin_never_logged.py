"""THE CLAIM PIN IS A FILE ON DISK, NEVER THE LOG (user ruling).

The node mints its one-time claim PIN, writes it to `<CIRIS_HOME>/claim_pin`
and names the file itself (server 0.6). The agent neither asks the substrate
for the PIN nor opens the file: it has no PIN to log.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]


def test_nothing_in_the_agent_reads_the_pin() -> None:
    """No agent code asks for the PIN value or opens the PIN file."""
    callers = []
    readers = []
    for path in (REPO / "ciris_engine").rglob("*.py"):
        src = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"[\"']first_run_claim_pin[\"']|\.first_run_claim_pin\(", src):
            callers.append(path.relative_to(REPO).as_posix())
        if re.search(r"claim_pin[\"')]*\)?\.(read_text|read_bytes|open)\(|open\([^)]*claim_pin", src):
            readers.append(path.relative_to(REPO).as_posix())
    assert callers == [], f"agent code asks the substrate for the claim PIN: {callers}"
    assert readers == [], f"agent code reads the claim PIN file: {readers}"
