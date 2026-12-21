"""Thoughts persistence — routed through ciris-persist substrate APIs.

Part of 2.9.0 T-lane migration (CIRISAgent#763 / CIRISPersist#58):
removes the second libsqlite writer on `ciris_engine.db` to stop the
B-tree corruption from shared WAL pages. Public function signatures
are preserved verbatim so callers across the codebase need no changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, cast

from ciris_engine.protocols.services.graph.audit import AuditServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.audit.core import EventPayload
from ciris_engine.schemas.persistence.core import ThoughtSummary
from ciris_engine.schemas.runtime.enums import ThoughtStatus, ThoughtType
from ciris_engine.logic.persistence.utils import decode_verified_sender
from ciris_engine.schemas.runtime.models import FinalAction, Thought, ThoughtContext, VerifiedSender
from ciris_engine.schemas.services.graph.audit import AuditEventData

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Persist engine accessor + payload conversion helpers.
# ---------------------------------------------------------------------------


class StoreNotOpen(RuntimeError):
    """The persist engine is not wired yet (initialize_database() has not run)."""


def _get_engine() -> Any:
    """Return the wired persist engine; raise if not yet bootstrapped."""
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    if engine is None:
        raise StoreNotOpen(
            "persist engine not initialized — call initialize_database() "
            "before any thoughts operation"
        )
    return engine


def _thought_to_persist_payload(thought: Thought) -> Dict[str, Any]:
    """Convert a Thought into the dict shape `engine.thought_upsert` accepts."""
    thought_dict = thought.model_dump(mode="json")
    payload: Dict[str, Any] = {
        "thought_id": thought.thought_id,
        "source_task_id": thought.source_task_id,
        "agent_occurrence_id": thought.agent_occurrence_id,
        "channel_id": thought.channel_id,
        "thought_type": (
            thought.thought_type.value
            if isinstance(thought.thought_type, ThoughtType)
            else thought.thought_type
        ),
        "status": (
            thought.status.value
            if isinstance(thought.status, ThoughtStatus)
            else thought.status
        ),
        "created_at": thought.created_at,
        "updated_at": thought.updated_at,
        "round_number": thought.round_number,
        "content": thought.content,
        "thought_depth": thought.thought_depth,
        "parent_thought_id": thought.parent_thought_id,
    }
    # Mirror preferred_language into context so load-time round-trips
    # correctly (Task is the record of truth, Thought inherits).
    ctx = thought_dict.get("context")
    if ctx is None and thought.preferred_language is not None:
        ctx = {}
    if ctx is not None:
        ctx = dict(ctx)
        if thought.preferred_language is not None and not ctx.get("preferred_language"):
            ctx["preferred_language"] = thought.preferred_language
        payload["context"] = ctx
    pn = thought_dict.get("ponder_notes")
    if pn is not None:
        payload["ponder_notes"] = pn
    fa = thought_dict.get("final_action")
    if fa is not None:
        payload["final_action"] = fa
    return payload


def _persist_row_to_thought(row: Dict[str, Any]) -> Thought:
    """Materialize a persist thought row into a Thought."""
    agent_occurrence_id = str(row.get("agent_occurrence_id", "default"))

    try:
        status: ThoughtStatus = ThoughtStatus(row.get("status", ThoughtStatus.PENDING.value))
    except ValueError:
        status = ThoughtStatus.PENDING

    try:
        thought_type: ThoughtType = ThoughtType(
            row.get("thought_type", ThoughtType.STANDARD.value)
        )
    except ValueError:
        thought_type = ThoughtType.STANDARD

    context: Optional[ThoughtContext] = None
    ctx_data = row.get("context")
    if isinstance(ctx_data, str):
        try:
            ctx_data = json.loads(ctx_data)
        except json.JSONDecodeError:
            ctx_data = None
    if isinstance(ctx_data, dict) and ctx_data:
        task_id = ctx_data.get("task_id")
        correlation_id = ctx_data.get("correlation_id")
        if task_id and correlation_id:
            try:
                context = ThoughtContext(
                    task_id=task_id,
                    channel_id=ctx_data.get("channel_id"),
                    round_number=ctx_data.get("round_number", 0),
                    depth=ctx_data.get("depth", 0),
                    parent_thought_id=ctx_data.get("parent_thought_id"),
                    correlation_id=correlation_id,
                    agent_occurrence_id=ctx_data.get(
                        "agent_occurrence_id", agent_occurrence_id
                    ),
                    preferred_language=ctx_data.get("preferred_language"),
                    # The sender of the message this thought answers (#1366 item 5).
                    verified_sender=decode_verified_sender(ctx_data.get("verified_sender"), row.get("thought_id")),
                )
            except Exception:  # nosec B110 - corrupt rows tolerate context loss
                context = None

    ponder_notes: Optional[List[str]] = None
    p = row.get("ponder_notes")
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except json.JSONDecodeError:
            p = None
    if isinstance(p, list):
        ponder_notes = [str(x) for x in p]

    final_action: Optional[FinalAction] = None
    f = row.get("final_action")
    if isinstance(f, str):
        try:
            f = json.loads(f)
        except json.JSONDecodeError:
            f = None
    if isinstance(f, dict) and "action_type" in f:
        action_type = f.get("action_type", "")
        if hasattr(action_type, "value"):
            action_type = action_type.value
        action_params = f.get("action_params", {})
        if hasattr(action_params, "model_dump"):
            action_params = action_params.model_dump()
        reasoning = f.get("reasoning", "")
        try:
            outcome_raw = f.get("outcome")
            final_action = FinalAction(
                action_type=str(action_type),
                action_params=action_params if isinstance(action_params, dict) else {},
                reasoning=str(reasoning),
                outcome=str(outcome_raw) if outcome_raw else None,
                failure_class=f.get("failure_class"),
                ticket_ids=f.get("ticket_ids") or [],
                # What a TOOL call returned, read back for the judges' tool_output (phone run 4, 2026-12-14: it
                # was written here and dropped on the read, so every judge saw "it returned no data").
                tool_result=f.get("tool_result") if isinstance(f.get("tool_result"), str) else None,
            )
        except Exception:
            final_action = None

    preferred_language: Optional[str] = (
        context.preferred_language if context is not None else None
    )

    return Thought(
        thought_id=str(row["thought_id"]),
        source_task_id=str(row["source_task_id"]),
        agent_occurrence_id=agent_occurrence_id,
        channel_id=row.get("channel_id"),
        thought_type=thought_type,
        status=status,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        round_number=int(row.get("round_number", 0)),
        content=str(row["content"]),
        context=context,
        thought_depth=int(row.get("thought_depth", 0)),
        ponder_notes=ponder_notes,
        parent_thought_id=row.get("parent_thought_id"),
        final_action=final_action,
        preferred_language=preferred_language,
    )


def _list_with_filter(
    filter_dict: Dict[str, Any],
    *,
    limit: Optional[int] = None,
) -> List[Thought]:
    """Paginate `thought_list`. Returns Thought objects DESC by created_at.

    Persist returns DESC by recorded_at. Caller is responsible for any
    re-sort needed.
    """
    engine = _get_engine()
    last_ts = "9999-12-31T23:59:59Z"
    last_id = ""
    page_size = 200 if limit is None else min(200, max(limit, 1))
    collected: List[Thought] = []

    while True:
        cursor_json = json.dumps(
            {"version": "v1", "last_ts": last_ts, "last_id": last_id}
        )
        raw = engine.thought_list(json.dumps(filter_dict), cursor_json, page_size)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            break
        items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
        if not items:
            break
        for row in items:
            if not isinstance(row, dict):
                continue
            try:
                collected.append(_persist_row_to_thought(row))
            except Exception as e:
                logger.warning(
                    "Failed to materialize persist thought row %s: %s",
                    row.get("thought_id"),
                    e,
                )
            last_ts = str(row.get("created_at", last_ts))
            last_id = str(row.get("thought_id", ""))
            if limit is not None and len(collected) >= limit:
                return collected
        if len(items) < page_size:
            break
    return collected


def _count_with_filter(filter_dict: Dict[str, Any]) -> int:
    """Count `thought_list` rows without materializing them.

    The substrate has no thought count; paging is unavoidable, but building a
    Thought model per row (pydantic + context JSON) just to take len() of the
    list was the bulk of the cost, and the counts run on every thought's
    context build and every resource-monitor tick.
    """
    engine = _get_engine()
    last_ts = "9999-12-31T23:59:59Z"
    last_id = ""
    page_size = 200
    count = 0
    while True:
        cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
        raw = engine.thought_list(json.dumps(filter_dict), cursor_json, page_size)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            break
        items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
        if not items:
            break
        rows = [row for row in items if isinstance(row, dict)]
        count += len(rows)
        if rows:
            last_ts = str(rows[-1].get("created_at", last_ts))
            last_id = str(rows[-1].get("thought_id", ""))
        if len(items) < page_size:
            break
    return count


def count_thoughts_by_status(status: ThoughtStatus, occurrence_id: str = "default") -> int:
    """How many of the occurrence's thoughts have ``status`` (no rows materialized)."""
    if not isinstance(status, ThoughtStatus):
        raise TypeError(f"Expected ThoughtStatus enum, got {type(status)}: {status}")
    try:
        return _count_with_filter({"status": status.value, "agent_occurrence_id": occurrence_id})
    except StoreNotOpen:
        # Asked before the store is open (a monitor tick during start): there are no
        # thoughts yet, and that is not an incident. On Android this logged an ERROR
        # with a traceback as the first line of a healthy start.
        logger.debug("count_thoughts_by_status(%s) before the store is open: 0", status.value)
        return 0
    except Exception as e:
        logger.exception(f"Failed to count thoughts with status {status.value} for occurrence {occurrence_id}: {e}")
        return 0


# ---------------------------------------------------------------------------
# Public API — signatures preserved verbatim from the legacy raw-sqlite3 impl.
# ---------------------------------------------------------------------------


def transfer_thought_ownership(
    thought_id: str,
    from_occurrence_id: str,
    to_occurrence_id: str,
    time_service: TimeServiceProtocol,
    audit_service: AuditServiceProtocol

) -> bool:
    """Transfer thought ownership from one occurrence to another."""
    success = False
    try:
        engine = _get_engine()
        raw = engine.thought_get(thought_id)
    except Exception as e:
        logger.exception(f"Failed to access thought {thought_id} for ownership transfer: {e}")
        raw = None
    if raw is None:
        logger.warning(
            f"Thought {thought_id} not found with occurrence {from_occurrence_id} for ownership transfer"
        )
    else:
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            logger.warning(f"Thought {thought_id} returned non-dict row")
        elif str(row.get("agent_occurrence_id")) != from_occurrence_id:
            logger.warning(
                f"Thought {thought_id} not found with occurrence {from_occurrence_id} for ownership transfer"
            )
        else:
            try:
                row["agent_occurrence_id"] = to_occurrence_id
                row["updated_at"] = time_service.now_iso()
                thought = _persist_row_to_thought(row)
                engine.thought_upsert(json.dumps(_thought_to_persist_payload(thought)))
                logger.info(
                    f"Transferred ownership of thought {thought_id} from {from_occurrence_id} to {to_occurrence_id}"
                )
                success = True
            except Exception as e:
                logger.exception(f"Failed to transfer thought ownership for {thought_id}: {e}")
                success = False

    audit_event = AuditEventData(
        entity_id=thought_id,
        actor="system",
        outcome="success" if success else "failed",
        severity="info",
        action="thought_ownership_transfer",
        resource="thought",
        metadata={
            "thought_id": thought_id,
            "from_occurrence_id": from_occurrence_id,
            "to_occurrence_id": to_occurrence_id,
            "resource_type": "seed_thought",
        },
    )

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            audit_service.log_event("thought_ownership_transfer", cast(EventPayload, audit_event))
        )
    except RuntimeError:
        logger.debug("No event loop running, audit logging deferred")

    return success


def get_thoughts_by_status(
    status: ThoughtStatus,
    occurrence_id: str = "default"
,
    limit: Optional[int] = None
) -> List[Thought]:
    """Returns all thoughts with the given status, ASC by created_at."""
    if not isinstance(status, ThoughtStatus):
        raise TypeError(f"Expected ThoughtStatus enum, got {type(status)}: {status}")

    try:
        thoughts = _list_with_filter(
            {"status": status.value, "agent_occurrence_id": occurrence_id},
            limit=limit,
        )
    except Exception as e:
        logger.exception(
            f"Failed to get thoughts with status {status.value} for occurrence {occurrence_id}: {e}"
        )
        return []

    # Legacy callers expect ASC by created_at; persist gives DESC, so reverse.
    thoughts.sort(key=lambda t: t.created_at)
    if limit is not None and len(thoughts) > limit:
        thoughts = thoughts[:limit]
    return thoughts


def add_thought(thought: Thought) -> str:
    engine = _get_engine()
    try:
        engine.thought_upsert(json.dumps(_thought_to_persist_payload(thought)))
        logger.info(
            f"Added thought ID {thought.thought_id} (occurrence: {thought.agent_occurrence_id}) to database."
        )
        return thought.thought_id
    except Exception as e:
        logger.exception(f"Failed to add thought {thought.thought_id}: {e}")
        raise


def get_thought_by_id(
    thought_id: str,
    occurrence_id: str = "default"

) -> Optional[Thought]:
    engine = _get_engine()
    try:
        raw = engine.thought_get(thought_id)
    except Exception as e:
        logger.exception(f"Failed to get thought {thought_id} for occurrence {occurrence_id}: {e}")
        return None
    if raw is None:
        return None
    row = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(row, dict):
        return None
    if str(row.get("agent_occurrence_id")) != occurrence_id:
        return None
    return _persist_row_to_thought(row)


def set_thought_verified_sender(thought_id: str, sender: VerifiedSender) -> bool:
    """Record that a thought now answers a message from ``sender`` (#1366 item 5).

    Written when a thought consumes a message coalesced onto its task: from
    then on the thought, and every follow-up that copies its context, answers
    that message, so it must render that message's verified sender and not the
    task creator's. Returns True on a write.
    """
    engine = _get_engine()
    try:
        raw = engine.thought_get(thought_id)
        if raw is None:
            return False
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            return False
        thought = _persist_row_to_thought(row)
        if thought.context is None:
            return False
        thought.context.verified_sender = sender
        engine.thought_upsert(json.dumps(_thought_to_persist_payload(thought)))
        return True
    except Exception as e:
        logger.exception(f"Failed to record the verified sender on thought {thought_id}: {e}")
        return False


async def async_get_thought_by_id(
    thought_id: str,
    occurrence_id: str = "default",
) -> Optional[Thought]:
    """Asynchronous wrapper for get_thought_by_id using asyncio.to_thread."""
    return await asyncio.to_thread(get_thought_by_id, thought_id, occurrence_id)


def get_thoughts_by_ids(
    thought_ids: List[str],
    occurrence_id: str = "default"

) -> Dict[str, Thought]:
    """Fetch multiple thoughts by their IDs. Returns dict thought_id -> Thought."""
    if not thought_ids:
        return {}

    result: Dict[str, Thought] = {}
    engine = _get_engine()
    for tid in thought_ids:
        try:
            raw = engine.thought_get(tid)
        except Exception as e:
            logger.warning(f"Failed to fetch thought {tid}: {e}")
            continue
        if raw is None:
            continue
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            continue
        if str(row.get("agent_occurrence_id")) != occurrence_id:
            continue
        try:
            thought = _persist_row_to_thought(row)
        except Exception as e:
            logger.warning(f"Failed to materialize thought {tid}: {e}")
            continue
        result[thought.thought_id] = thought
    return result


async def async_get_thoughts_by_ids(
    thought_ids: List[str],
    occurrence_id: str = "default",
) -> Dict[str, Thought]:
    """Asynchronous wrapper for get_thoughts_by_ids."""
    return await asyncio.to_thread(get_thoughts_by_ids, thought_ids, occurrence_id)


async def async_get_thought_status(
    thought_id: str,
    occurrence_id: str = "default",
) -> Optional[ThoughtStatus]:
    """Retrieve just the status of a thought asynchronously."""

    def _query() -> Optional[ThoughtStatus]:
        thought = get_thought_by_id(thought_id, occurrence_id)
        return thought.status if thought else None

    return await asyncio.to_thread(_query)


def get_thoughts_by_task_id(
    task_id: str,
    occurrence_id: str = "default"

) -> List[Thought]:
    """Return all thoughts for a given source_task_id as Thought objects, ASC by created_at."""
    try:
        thoughts = _list_with_filter(
            {"source_task_id": task_id, "agent_occurrence_id": occurrence_id}
        )
    except Exception as e:
        logger.exception(f"Failed to get thoughts for task {task_id} in occurrence {occurrence_id}: {e}")
        return []
    thoughts.sort(key=lambda t: t.created_at)
    return thoughts


def get_thought_ids_of_task(task_id: str) -> Optional[List[str]]:
    """The ids of every thought of a task, whichever occurrence ran it, ASC by created_at; None when unreadable.

    None is "not known", never "none": the caller (the task digest of a trace, RATCHET crc-v1e section 8.2) must
    not take an unread store for a task with no other thought.
    """
    try:
        thoughts = _list_with_filter({"source_task_id": task_id})
    except Exception as e:  # noqa: BLE001 - unknown is the answer
        logger.warning(f"Could not list the thoughts of task {task_id}: {e}")
        return None
    thoughts.sort(key=lambda t: t.created_at)
    return [t.thought_id for t in thoughts]


def delete_thoughts_by_ids(
    thought_ids: List[str],
    occurrence_id: str = "default",
) -> int:
    """Delete thoughts by a list of IDs. Returns the number deleted.

    Routed through persist's `thought_delete` (available since persist
    v1.5.20; CIRISPersist#60). persist enforces a self-FK on
    `parent_thought_id`, so a thought that still has children can't be
    deleted directly — persist rejects it with a Conflict. For each
    requested id we therefore enumerate its subtree via
    `thought_get_descendants` (persist returns root + descendants ordered
    `thought_depth ASC`) and delete in reverse-depth order — leaves first,
    root last — which satisfies the FK. `thought_delete` is idempotent, so
    overlapping subtrees or repeated ids are harmless.

    `occurrence_id` is accepted for signature compatibility only. persist
    keys thoughts globally by id and `thought_delete` takes only a
    thought_id, so the caller-supplied ids are deleted directly — callers
    (archival, stale-wakeup, solitude, invalid-context cleanup) pass ids
    they have already scoped to the right occurrence, and those ids
    routinely belong to the `__shared__` occurrence rather than the
    parameter default.
    """
    if not thought_ids:
        return 0

    engine = _get_engine()
    deleted = 0
    for root_id in thought_ids:
        # Enumerate the subtree (root + transitive descendants) so we can
        # delete leaves-first and never trip the parent_thought_id self-FK.
        try:
            desc_raw = engine.thought_get_descendants(root_id)
            descendants = json.loads(desc_raw) if isinstance(desc_raw, str) else desc_raw
        except Exception as e:
            logger.warning("thought_get_descendants(%s) failed: %s", root_id, e)
            descendants = None
        if not isinstance(descendants, list) or not descendants:
            # Missing/already-deleted root — fall back to the id itself;
            # thought_delete is idempotent so this is safe.
            descendants = [{"thought_id": root_id, "thought_depth": 0}]

        # Leaves-first: delete deepest thoughts before their parents so the
        # `parent_thought_id` self-FK never rejects the delete.
        for row in sorted(
            (r for r in descendants if isinstance(r, dict)),
            key=lambda r: r.get("thought_depth", 0),
            reverse=True,
        ):
            tid = str(row.get("thought_id", ""))
            if not tid:
                continue
            try:
                if engine.thought_delete(tid):
                    deleted += 1
            except Exception as e:
                logger.warning("thought_delete(%s) failed: %s", tid, e)

    if deleted:
        logger.info("Deleted %d thought(s) for occurrence %s", deleted, occurrence_id)
    return deleted


def count_thoughts(occurrence_id: str = "default") -> int:
    """Return the count of thoughts that are PENDING or PROCESSING."""
    try:
        # Persist doesn't have OR filter support in `thought_list`; do two queries.
        pending = _count_with_filter({"status": ThoughtStatus.PENDING.value, "agent_occurrence_id": occurrence_id})
        processing = _count_with_filter(
            {"status": ThoughtStatus.PROCESSING.value, "agent_occurrence_id": occurrence_id}
        )
        return pending + processing
    except Exception as e:
        logger.exception(f"Failed to count PENDING or PROCESSING thoughts for occurrence {occurrence_id}: {e}")
        return 0


def update_thought_status(
    thought_id: str,
    status: ThoughtStatus,
    occurrence_id: str = "default",
    final_action: Optional[Any] = None,
    outcome: Optional[str] = None,
    failure_class: Optional[str] = None,
    ticket_ids: Optional[List[str]] = None,
    tool_result: Optional[str] = None,
) -> bool:
    """Update the status of a thought, and optionally final_action, what it produced, why it failed and the
    tickets it filed."""
    engine = _get_engine()
    status_val = getattr(status, "value", status)

    # Occurrence-id safety: persist's update_status doesn't filter by
    # occurrence; mirror the legacy WHERE clause via a read+verify first.
    existing = get_thought_by_id(thought_id, occurrence_id)
    if existing is None:
        logger.warning(
            f"No thought found with id {thought_id} in occurrence {occurrence_id} to update status."
        )
        return False

    final_action_json: Optional[str] = None
    if final_action is not None:
        if hasattr(final_action, "model_dump"):
            action_data = final_action.model_dump()
        elif isinstance(final_action, dict):
            action_data = final_action
        else:
            action_data = {"raw": final_action}

        # Normalize ActionSelectionDMAResult → FinalAction shape.
        if "selected_action" in action_data and "action_type" not in action_data:
            selected = action_data.get("selected_action", "")
            action_type_str = selected.value if hasattr(selected, "value") else str(selected)
            params = action_data.get("action_parameters", {})
            if hasattr(params, "model_dump"):
                params = params.model_dump()
            normalized: Dict[str, Any] = {
                "action_type": action_type_str,
                "action_params": params,
                "reasoning": action_data.get("rationale", action_data.get("reasoning", "")),
            }
            if outcome:
                normalized["outcome"] = outcome
            if failure_class:
                normalized["failure_class"] = failure_class
            if ticket_ids:
                normalized["ticket_ids"] = list(ticket_ids)
            if tool_result:
                normalized["tool_result"] = tool_result
            final_action_json = json.dumps(normalized)
        else:
            if outcome:
                action_data = {**action_data, "outcome": outcome}
            if failure_class:
                action_data = {**action_data, "failure_class": failure_class}
            if ticket_ids:
                action_data = {**action_data, "ticket_ids": list(ticket_ids)}
            if tool_result:
                action_data = {**action_data, "tool_result": tool_result}
            final_action_json = json.dumps(action_data)

    try:
        engine.thought_update_status(thought_id, status_val, final_action_json)
        logger.info(
            f"Updated thought {thought_id} status to {status_val} in occurrence {occurrence_id}"
        )
        return True
    except Exception as e:
        logger.exception(
            f"Failed to update status for thought {thought_id} in occurrence {occurrence_id}: {e}"
        )
        return False


def get_thoughts_older_than(
    older_than_timestamp: str,
    occurrence_id: str = "default"

) -> List[Thought]:
    """Returns all thoughts with created_at older than the given ISO timestamp, ASC."""
    # Persist's `thought_list` doesn't accept a created_at range filter; we
    # paginate the occurrence's full thought set and apply the date filter
    # in Python. The total volume per-occurrence is bounded by normal
    # cleanup so this is acceptable.
    try:
        all_thoughts = _list_with_filter({"agent_occurrence_id": occurrence_id})
    except Exception as e:
        logger.exception(
            f"Failed to get thoughts older than {older_than_timestamp} for occurrence {occurrence_id}: {e}"
        )
        return []
    filtered = [t for t in all_thoughts if t.created_at < older_than_timestamp]
    filtered.sort(key=lambda t: t.created_at)
    return filtered


def get_recent_thoughts(
    occurrence_id: str = "default",
    limit: int = 10

) -> List[ThoughtSummary]:
    """Get recent thoughts as typed summaries for status reporting."""
    try:
        # Persist returns DESC by created_at — exactly what we want.
        thoughts = _list_with_filter(
            {"agent_occurrence_id": occurrence_id},
            limit=limit,
        )
    except Exception as e:
        logger.exception(f"Failed to get recent thoughts for occurrence {occurrence_id}: {e}")
        return []
    return [
        ThoughtSummary(
            thought_id=t.thought_id,
            thought_type=(
                t.thought_type.value
                if isinstance(t.thought_type, ThoughtType)
                else t.thought_type
            ),
            status=t.status.value if isinstance(t.status, ThoughtStatus) else t.status,
            created_at=t.created_at,
            content=t.content,
            source_task_id=t.source_task_id,
        )
        for t in thoughts
    ]
