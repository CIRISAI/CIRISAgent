"""What is holding this agent, read at the moment it is asked.

Four separate latches, each with its own record and its own way out:

- the owner's emergency stop (`emergency_stop.py`; cleared by a signed RESUME),
- the owner's pause (`owner_pause.py`; cleared by the pause's resume),
- an accord halt (`halt_latch.py`; ended only by the node's latch),
- an unclaimed node (`node_ownership.py`; ended by a claim).

`current_conditions()` reports them as one typed list. It merges nothing and
decides nothing: every gate still reads its own latch. The two records the
agent writes itself are files, so the list is right from the first answer
after a restart, before the processor has run.

THE REVISION only grows, across restarts too: it is kept in
`<CIRIS_HOME>/agent_conditions.json` beside a digest of the list last seen,
and goes up by one whenever a read finds the list changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field

from ciris_engine.schemas.runtime.agent_conditions import AgentCondition, AgentConditionKind, AgentConditions

logger = logging.getLogger(__name__)

REVISION_FILENAME = "agent_conditions.json"

#: One fixed sentence per kind, for a refusal body. Nothing of the request is added.
REFUSAL_MESSAGES = {
    AgentConditionKind.STOPPED_BY_OWNER: "This agent was stopped by its owner and stays stopped until the owner resumes it",
    AgentConditionKind.PAUSED: "This agent is paused by its owner",
    AgentConditionKind.HALTED: "An accord halt is in effect",
    AgentConditionKind.SETUP_INCOMPLETE: "This node has no owner yet",
}

_lock = threading.Lock()
#: When this process first saw a condition that has no time of its own (an unclaimed node, a halt the node gave no time for).
_first_seen: dict[AgentConditionKind, datetime] = {}


class _RevisionState(BaseModel):
    revision: int = Field(0, ge=0)
    digest: str = ""


def _revision_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_ciris_home

    return get_ciris_home() / REVISION_FILENAME


def _seen_since(kind: AgentConditionKind) -> datetime:
    return _first_seen.setdefault(kind, datetime.now(timezone.utc))


def _parse_time(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def stopped_condition() -> Optional[AgentCondition]:
    """The owner's emergency stop, from its record. One file read; right from the first call after a restart."""
    from ciris_engine.logic.utils import emergency_stop

    record = emergency_stop.read_emergency_stop()
    if record is None:
        return None
    return AgentCondition(
        kind=AgentConditionKind.STOPPED_BY_OWNER,
        since=record.stopped_at,
        by=record.stopped_by or "owner",
        reason=record.reason,
    )


def paused_condition() -> Optional[AgentCondition]:
    from ciris_engine.logic.utils.owner_pause import read_owner_pause

    record = read_owner_pause()
    if record is None:
        return None
    return AgentCondition(kind=AgentConditionKind.PAUSED, since=record.paused_at, by=record.paused_by, reason=record.reason)


async def _halted_condition() -> Optional[AgentCondition]:
    from ciris_engine.logic.utils.halt_latch import read_halt_latch

    halt = await read_halt_latch()
    if not halt.halted:
        _first_seen.pop(AgentConditionKind.HALTED, None)
        return None
    return AgentCondition(
        kind=AgentConditionKind.HALTED,
        since=_parse_time(halt.received_at) or _seen_since(AgentConditionKind.HALTED),
        by="accord",
        reason=halt.refusal_reason(),
    )


async def _setup_condition() -> Optional[AgentCondition]:
    from ciris_engine.logic.utils.node_ownership import node_owned

    ownership = await node_owned()
    if not ownership.unclaimed:
        _first_seen.pop(AgentConditionKind.SETUP_INCOMPLETE, None)
        return None
    return AgentCondition(
        kind=AgentConditionKind.SETUP_INCOMPLETE,
        since=_seen_since(AgentConditionKind.SETUP_INCOMPLETE),
        by="node",
        reason=ownership.reading.value,
    )


def _next_revision(conditions: List[AgentCondition]) -> int:
    digest = hashlib.sha256(
        json.dumps([c.model_dump(mode="json") for c in conditions], sort_keys=True).encode("utf-8")
    ).hexdigest()
    path = _revision_path()
    with _lock:
        try:
            state = _RevisionState.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = _RevisionState()
        except (OSError, ValueError) as e:
            # Unreadable: never go backwards. Seconds since the epoch is above any count kept so far.
            logger.error("[CONDITIONS] revision file %s unreadable (%s); restarting the count from the clock", path, e)
            state = _RevisionState(revision=int(datetime.now(timezone.utc).timestamp()))
        if state.digest == digest:
            return state.revision
        state = _RevisionState(revision=state.revision + 1, digest=digest)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(state.model_dump_json(), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.error("[CONDITIONS] revision file %s could not be written (%s)", path, e)
        return state.revision


async def current_conditions() -> AgentConditions:
    """Every condition in force, strongest first, with the revision."""
    found = [stopped_condition(), paused_condition(), await _halted_condition(), await _setup_condition()]
    conditions = [c for c in found if c is not None]
    return AgentConditions(revision=_next_revision(conditions), agent=_agent_key_reference(), conditions=conditions)


#: The owner's own acts. Who did them and why is told to the owner alone (CC 7.5.5: any signed-in party may be
#: told the agent is stopped by its owner; the way to clear it, and the owner's reason, are the owner's).
_OWNER_ACTS = frozenset({AgentConditionKind.STOPPED_BY_OWNER, AgentConditionKind.PAUSED})


def for_non_owner(conditions: AgentConditions) -> AgentConditions:
    """The same answer with ``by`` and ``reason`` withheld on the owner's stop and pause."""
    shown = [
        c.model_copy(update={"by": None, "reason": None}) if c.kind in _OWNER_ACTS else c
        for c in conditions.conditions
    ]
    return conditions.model_copy(update={"conditions": shown})


def _agent_key_reference() -> Optional[str]:
    """``str(engine.local_derived_key_id())``: the same call the node's compose reads, so the strings are equal."""
    try:
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        return str(engine.local_derived_key_id()) if engine is not None else None
    except Exception as exc:  # noqa: BLE001 - a status read never fails on it
        logger.debug("conditions: agent key reference unreadable: %s", exc)
        return None
