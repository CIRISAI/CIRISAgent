"""What a test said the first time, when it passed on its second try.

The test groups run with --reruns=2. A test that failed once and passed then left one word in the log, RERUN: the text
of its first failure was gone. One test did so in both whole runs of the suite on the 3.2 candidate (PR #1570), at the
same place, and nobody could read why.
"""

from __future__ import annotations

import os
import sys
from typing import Any, List

#: How many lines of a failure are kept and how long one may be: an assertion and the values it compared.
_LINES = 8
_WIDTH = 300


def what_it_said(text: str) -> List[str]:
    """The failure's own lines (pytest marks them "E "), or its last three when it has none of those."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    own = [line for line in lines if line.startswith("E ")]
    return [line[:_WIDTH] for line in (own or lines[-3:])[:_LINES]]


def pytest_runtest_logreport(report: Any) -> None:
    if getattr(report, "outcome", None) != "rerun":
        return
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return  # the run's own process hears of it too and says it once
    said = what_it_said(getattr(report, "longreprtext", "") or "") or ["(it left no text)"]
    lines = [f"[first try] {report.nodeid} ({report.when}) failed and is run again:"]
    lines += [f"[first try]   {line}" for line in said]
    print("\n" + "\n".join(lines), file=sys.stderr, flush=True)
