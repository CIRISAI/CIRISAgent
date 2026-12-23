"""What the audit chain can say about the rows a read is about to show.

`/v1/audit/entries` used to call every row intact: nothing wrote the warnings it judged by, so a row altered in the
store, and one whose neighbour was deleted, read `integrity_valid: true`. Persist's `audit_verify_chain` recomputes a
row's hash and signature and its link to the row before it, over a range of the chain; this asks it about the rows
of one page.

Three answers for a row: intact, not intact (with the reason), or not checked (None). Not checked is no fault: only
the chain can vouch for a row, so one that only the graph or the log file holds is never checked, and neither is one
the check could not reach. Never read None as intact.
"""

import json
import logging
from collections import OrderedDict
from threading import Lock
from typing import Dict, Iterable, List, Mapping, Optional, Protocol

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

#: Rows checked in one read, newest first; about 2 ms each on a laptop. The rest are "not checked" until read again.
MAX_CHECKED_PER_READ = 200
#: Breaks followed in one run of rows before the rest of it is left unchecked.
MAX_BREAKS = 20
_REMEMBERED = 5000


class ChainEngine(Protocol):
    def audit_verify_chain(self, tenant_id: str, from_sequence: int, to_sequence: int) -> str: ...


class RowVerdict(BaseModel):
    """Whether one chain row is intact; None when it was not checked."""

    intact: Optional[bool] = Field(None)
    reason: Optional[str] = Field(None, description="Why it is not intact")


# Rows found intact, by the digest of everything the store holds in them: any change to a row is another digest.
_intact: "OrderedDict[str, None]" = OrderedDict()
_lock = Lock()


def _remembered(digest: str) -> bool:
    with _lock:
        if digest not in _intact:
            return False
        _intact.move_to_end(digest)
        return True


def _remember(digest: str) -> None:
    with _lock:
        _intact[digest] = None
        while len(_intact) > _REMEMBERED:
            _intact.popitem(last=False)


def _runs(sequences: Iterable[int]) -> List[List[int]]:
    runs: List[List[int]] = []
    for seq in sorted(sequences):
        if runs and seq == runs[-1][-1] + 1:
            runs[-1].append(seq)
        else:
            runs.append([seq])
    return runs


def _check_run(engine: ChainEngine, tenant_id: str, run: List[int]) -> Dict[int, RowVerdict]:
    first, last = run[0], run[-1]
    out: Dict[int, RowVerdict] = {}
    start = first - 1 if first > 1 else first  # with the row before it, so that the first link is checked too
    for _ in range(MAX_BREAKS):
        said = json.loads(engine.audit_verify_chain(tenant_id, start, last))
        outcome = said["outcome"]
        if outcome["outcome"] == "ok":
            if start < first and said["entries_walked"] < last - start + 1:
                out[first] = RowVerdict(intact=False, reason="sequence_gap: the entry before this one is missing")
            for seq in range(max(start, first), last + 1):
                out.setdefault(seq, RowVerdict(intact=True))
            break
        at = int(outcome["at_sequence"])
        for seq in range(max(start, first), min(at, last + 1)):
            out.setdefault(seq, RowVerdict(intact=True))
        if at >= first:
            out[at] = RowVerdict(intact=False, reason=f"{outcome.get('reason', 'break')}: {outcome.get('detail', '')}")
        if at < start or at >= last:
            break
        start = at + 1
    return out


def check_rows(
    engine: ChainEngine, tenant_id: str, wanted: Mapping[int, str], held: Iterable[int]
) -> Dict[int, RowVerdict]:
    """The verdict on each row of `wanted` (sequence number -> digest of the row as the store holds it).

    `held` is every sequence number the read saw: a row whose predecessor should be among them and is not is checked
    again, whatever was found before."""
    seen = set(held)
    lowest = min(seen, default=0)
    verdicts: Dict[int, RowVerdict] = {seq: RowVerdict() for seq in wanted}
    ask = []
    for seq, digest in wanted.items():
        gap = seq > lowest and seq - 1 not in seen
        if not gap and _remembered(digest):
            verdicts[seq] = RowVerdict(intact=True)
        else:
            ask.append(seq)
    for run in _runs(sorted(ask, reverse=True)[:MAX_CHECKED_PER_READ]):
        try:
            found = _check_run(engine, tenant_id, run)
        except Exception as e:  # the rows are still shown, as not checked
            logger.warning("audit rows %s..%s not checked: %s: %s", run[0], run[-1], type(e).__name__, e)
            continue
        for seq in run:
            verdict = found.get(seq)
            if verdict is None:
                continue
            verdicts[seq] = verdict
            if verdict.intact:
                _remember(wanted[seq])
    return verdicts
