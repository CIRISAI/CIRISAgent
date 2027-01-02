"""The audit trail as it is read, from the signed chain in the agent's store.

Every entry is a row of that chain: persist says where it goes, hashes it, signs it and checks it. What was done is in
the row's payload, which `GraphAuditService` writes.
"""

import hashlib
import json
import logging
from itertools import islice
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

from ciris_engine.logic.audit import resolve_tenant_id
from ciris_engine.logic.audit.row_integrity import check_rows
from ciris_engine.logic.persistence.db.paging import rows_of
from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.utils.jsondict_helpers import get_int
from ciris_engine.schemas.api.audit import AuditContext, AuditEntryResponse
from ciris_engine.schemas.audit.core import chain_kind
from ciris_engine.schemas.services.graph.audit import AuditQuery
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

#: How far back a question with a filter goes; the chain itself is asked by time only.
_LOOKED_THROUGH = 5000

_GRAVE = {
    "defer": "high",
    "reject": "high",
    "forget": "high",
    "tool": "medium",
    "memorize": "medium",
    "task_complete": "medium",
}


class Page(NamedTuple):
    """Some entries of the trail, newest first."""

    entries: List[AuditEntryResponse]
    total: int
    #: What the store holds in the rows they were read from, by the rows' numbers in the chain.
    rows: Dict[int, JSONDict]


def read(query: AuditQuery) -> Page:
    """The entries `query` asks for.

    `total` is exact for the whole trail. Of a part of the trail it says how much was found so far, which is more than
    was asked for as long as there is more.
    """
    until = query.offset + (query.limit or _LOOKED_THROUGH)
    found = list(islice(walk(query), until + 1))
    page = found[query.offset : until]
    part = _filtered(query) or query.start_time or query.end_time
    return Page(
        entries=[entry for _, entry in page],
        total=len(found) if part else max(len(found), _length()),
        rows={get_int(row, "sequence_number"): row for row, _ in page},
    )


def _length() -> int:
    """How many entries the chain has: persist numbers them from 1, and says which number comes next."""
    engine = graph.get_persist_engine()
    if engine is None:
        return 0
    return int(json.loads(engine.audit_next_chain_position(resolve_tenant_id()))["next_sequence_number"]) - 1


class Walked(NamedTuple):
    """What persist found on its way through the whole chain."""

    entries: int
    broken: Optional[str]


def walk_through(newest: Optional[int] = None) -> Walked:
    """Has persist check every entry, or only the `newest`: the hash, the signature and the link to the one before.

    Raises when it can't. It takes about a millisecond for each entry on a laptop, so a whole trail of many thousands
    is for somebody who asked for it.
    """
    engine = graph.get_persist_engine()
    if engine is None:
        raise RuntimeError("the store is not open")
    last = _length()  # the store's own count of the chain, not the newest entry a list shows
    if last < 1:
        return Walked(0, None)
    first = max(1, last - newest + 1) if newest else 1
    said = json.loads(engine.audit_verify_chain(resolve_tenant_id(), first, last))
    outcome, walked = said["outcome"], int(said["entries_walked"])
    if outcome["outcome"] != "ok":
        where = (
            f"chain break at sequence {outcome.get('at_sequence')}: {outcome.get('reason')} ({outcome.get('detail')})"
        )
        return Walked(walked, where)
    if walked < last - first + 1:
        # A walk may pass an entry it cannot read and end without a complaint (Persist, 2027-01-01, of the chain's
        # last entry on the store of 64.0.0). Fewer entries than the store counts is a break, whatever the walk said.
        return Walked(walked, f"sequence_gap: {walked} of the entries {first} to {last} were found")
    return Walked(walked, None)


def walk(query: AuditQuery) -> Iterator[Tuple[JSONDict, AuditEntryResponse]]:
    """Every entry that passes `query`'s times and filters, newest first, with the row it is read from."""
    rows = _newest_first(query)
    for row in islice(rows, _LOOKED_THROUGH) if _filtered(query) else rows:
        entry = _entry_of(row)
        if _matches(entry, query):
            yield row, entry


def _newest_first(query: AuditQuery) -> Iterator[JSONDict]:
    """The chain's rows of that time and kind, as persist gives them. When they can't be read, the log says so and they
    end."""
    asked: JSONDict = {"tenant_id": resolve_tenant_id()}  # by the writer's own rule, or nothing is found
    if query.start_time:
        asked["recorded_after"] = query.start_time.isoformat()
    if query.end_time:
        asked["recorded_before"] = query.end_time.isoformat()
    if query.event_type:
        asked["action_type"] = chain_kind(query.event_type)
    try:
        engine = graph.get_persist_engine()
        if engine is not None:
            yield from rows_of(engine.audit_list_entries, asked)
    except Exception as e:
        logger.warning("the audit chain could not be read: %s: %s", type(e).__name__, e)


def say_what_is_intact(page: Page) -> None:
    """Asks the chain about the entries of `page`, and writes its answer into them. Not asked is not intact."""
    wanted = {
        n: hashlib.sha256(json.dumps(r, sort_keys=True, default=str).encode()).hexdigest() for n, r in page.rows.items()
    }
    try:
        engine = graph.get_persist_engine() if wanted else None
        if engine is None:
            return
        verdicts = check_rows(engine, resolve_tenant_id(), wanted, wanted)
    except Exception as e:
        logger.warning("audit entries not checked: %s: %s", type(e).__name__, e)
        return
    for entry, number in zip(page.entries, page.rows):
        verdict = verdicts[number]
        entry.integrity_valid = verdict.intact
        entry.integrity_warnings = [verdict.reason] if verdict.reason else []


def _entry_of(row: JSONDict) -> AuditEntryResponse:
    said = _as_dict(row.get("payload"))
    details = _as_dict(said.get("details"))
    action = str(said.get("event_type") or row["action_type"])
    reason = details.pop("reason", None)
    outcome = said.get("outcome") or ("failure" if "fail" in action.lower() or "error" in action.lower() else "success")
    for shown_by_itself in ("action", "action_type", "actor", "entity_id", "outcome"):
        details.pop(shown_by_itself, None)
    # Of an event its metadata, of an action what its handler did; each is a JSON text among the details.
    more = {**_as_dict(details.pop("metadata", None)), **_as_dict(details.pop("parameters", None))}
    details.setdefault("severity", severity_of(action))
    return AuditEntryResponse(
        id=row["entry_id"],
        action=action,
        # The row's own actor_id is the engine that sealed it, so the agent on every one.
        actor=str(said.get("actor") or row.get("actor_id") or ""),
        timestamp=row["recorded_at"],
        context=AuditContext(
            entity_id=row.get("subject_id") or None,
            description=reason if isinstance(reason, str) and reason != "event_logged" else None,
            outcome=str(outcome),
            metadata={k: v for k, v in {**details, **more}.items() if v not in (None, "")},
        ),
        signature=row.get("signature") or None,
        hash_chain=row.get("prev_hash") or None,
        storage_sources=["chain"],
    )


def severity_of(action: str) -> str:
    """How grave an action of the agent is; an event says it by itself."""
    return _GRAVE.get(action, "low")


def _as_dict(text: Any) -> JSONDict:
    """What a JSON text holds, if that is a dict."""
    try:
        held = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return {}
    return held if isinstance(held, dict) else {}


def _matches(entry: AuditEntryResponse, query: AuditQuery) -> bool:
    """Whether an entry passes the filters. It is found by its own name ("speak", "agent_stopped_by_owner") and by the
    kind the chain files it under ("handler_action_speak", "system_event"). The signature is not searched."""
    context = entry.context
    if query.event_type and query.event_type not in (entry.action, chain_kind(entry.action)):
        return False
    if query.actor and entry.actor != query.actor:
        return False
    if query.entity_id and context.entity_id != query.entity_id:
        return False
    if query.outcome and context.outcome != query.outcome:
        return False
    if query.severity and (context.metadata or {}).get("severity") != query.severity:
        return False
    if query.search_text:
        text = f"{entry.action} {entry.actor} {context.model_dump_json(exclude_none=True)}".lower()
        return query.search_text.lower() in text
    return True


def _filtered(query: AuditQuery) -> bool:
    return any((query.event_type, query.actor, query.entity_id, query.outcome, query.severity, query.search_text))
