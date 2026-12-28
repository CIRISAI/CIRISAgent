"""Tasks persistence — routed through ciris-persist substrate APIs.

Part of 2.9.0 T-lane migration (CIRISAgent#763 / CIRISPersist#58):
removes the second libsqlite writer on `ciris_engine.db` to stop the
B-tree corruption from shared WAL pages. Public function signatures
are preserved verbatim so callers across the codebase need no changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional, Tuple, cast

from ciris_engine.protocols.services.graph.audit import AuditServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.audit.core import EventPayload
from ciris_engine.schemas.runtime.enums import HandlerActionType, TaskOrigin, TaskStatus, ThoughtStatus
from ciris_engine.logic.persistence.utils import decode_task_origin, decode_verified_sender, decode_wa_authorization
from ciris_engine.schemas.runtime.models import ImageContent, Task, TaskContext, TaskOutcome, VerifiedSender
from ciris_engine.schemas.runtime.task_envelope import TaskEnvelope
from ciris_engine.schemas.runtime.veto_record import VetoRecordEntry
from ciris_engine.schemas.services.graph.audit import AuditEventData

if TYPE_CHECKING:
    from ciris_engine.protocols.services.infrastructure.authentication import AuthenticationServiceProtocol

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Persist engine accessor + payload conversion helpers.
# ---------------------------------------------------------------------------


def _get_engine() -> Any:
    """Return the wired persist engine; raise if not yet bootstrapped."""
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    if engine is None:
        raise RuntimeError("persist engine not initialized — call initialize_database() " "before any tasks operation")
    return engine


def _task_to_persist_payload(task: Task) -> Dict[str, Any]:
    """Convert a Task into the dict shape `engine.task_upsert` accepts.

    Persist accepts `context`/`outcome` as nested dicts and json.dumps them
    internally. Images are not represented in persist; we carry them in
    `context.images` round-trip but the agent layer holds the canonical
    list — see add_task() for the storage strategy.
    """
    task_dict = task.model_dump(mode="json")
    payload: Dict[str, Any] = {
        "task_id": task.task_id,
        "channel_id": task.channel_id,
        "agent_occurrence_id": task.agent_occurrence_id,
        "description": task.description,
        "status": task.status.value if isinstance(task.status, TaskStatus) else task.status,
        "priority": task.priority,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "parent_task_id": task.parent_task_id,
        "signed_by": task.signed_by,
        "signature": task.signature,
        "signed_at": task.signed_at,
        "updated_info_available": task.updated_info_available,
    }
    if task.updated_info_content is not None:
        payload["updated_info_content"] = task.updated_info_content

    # Context: merge agent's TaskContext + private images carry-through.
    # Task is the record of truth for preferred_language; mirror it into
    # context so load-time round-trips correctly (legacy parity).
    ctx = task_dict.get("context")
    images = task_dict.get("images") or []
    veto_record = task_dict.get("veto_record") or []
    if ctx is None and (
        images
        or task.preferred_language is not None
        or veto_record
        or task.updated_info_sender is not None
    ):
        ctx = {}
    if ctx is not None:
        ctx = dict(ctx)
        if task.preferred_language is not None and not ctx.get("preferred_language"):
            ctx["preferred_language"] = task.preferred_language
        if images:
            ctx["__agent_images__"] = images
        # The task's conscience veto record (#1366 item 8) rides the same way.
        if veto_record:
            ctx[VETO_RECORD_CONTEXT_KEY] = veto_record
        # Persist's task row has no column for the coalesced message's sender
        # (#1366 item 5); it rides beside updated_info_content here.
        if task.updated_info_sender is not None:
            ctx["__agent_updated_info_sender__"] = task.updated_info_sender.model_dump(mode="json")
        payload["context"] = ctx

    outcome = task_dict.get("outcome")
    if outcome is not None:
        payload["outcome"] = outcome
    return payload


#: Private context namespace that carries ``Task.veto_record`` (#1366 item 8).
VETO_RECORD_CONTEXT_KEY = "__agent_veto_record__"


def _decode_veto_record(ctx_data: Any, task_id: Any) -> List[VetoRecordEntry]:
    """The typed veto record a persisted context carries; entries that do not validate are dropped, loudly."""
    raw = ctx_data.get(VETO_RECORD_CONTEXT_KEY) if isinstance(ctx_data, dict) else None
    entries: List[VetoRecordEntry] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            entries.append(VetoRecordEntry.model_validate(item))
        except Exception as e:  # noqa: BLE001 - one bad entry must not lose the rest
            logger.warning("Dropping an unreadable veto record entry on task %s: %s", task_id, e)
    return entries


def _decode_envelope(raw: Any, task_id: Any) -> Optional[TaskEnvelope]:
    """Decode the task-scoped authorization envelope from a persisted context.

    A decode failure resolves to ``None``, which is the fail-closed direction:
    absence of an envelope is a denial to a future tool gate (CIRISAgent#938),
    never "unconstrained". The failure is logged loudly because a task silently
    losing its envelope would look identical to a task that never had one.
    """
    if raw is None:
        return None
    try:
        return TaskEnvelope.model_validate(raw)
    except Exception as exc:
        logger.warning(
            "Failed to decode task envelope for task %s; treating as no envelope (deny): %s",
            task_id,
            exc,
        )
        return None


def _persist_row_to_task(row: Dict[str, Any]) -> Task:
    """Materialize a persist task row into a Task model."""
    agent_occurrence_id = str(row.get("agent_occurrence_id", "default"))

    try:
        status = TaskStatus(row.get("status", TaskStatus.PENDING.value))
    except Exception:
        logger.warning(
            "Invalid status value '%s' for task %s. Defaulting to PENDING.",
            row.get("status"),
            row.get("task_id"),
        )
        status = TaskStatus.PENDING

    # Context.
    context: Optional[TaskContext]
    ctx_data = row.get("context")
    if isinstance(ctx_data, str):
        try:
            ctx_data = json.loads(ctx_data)
        except json.JSONDecodeError:
            ctx_data = None
    if isinstance(ctx_data, dict):
        try:
            context = TaskContext(
                channel_id=ctx_data.get("channel_id"),
                user_id=ctx_data.get("user_id"),
                correlation_id=ctx_data.get("correlation_id", str(uuid.uuid4())),
                parent_task_id=ctx_data.get("parent_task_id"),
                agent_occurrence_id=ctx_data.get("agent_occurrence_id", agent_occurrence_id),
                preferred_language=ctx_data.get("preferred_language"),
                envelope=_decode_envelope(ctx_data.get("envelope"), row.get("task_id")),
                wa_authorization=decode_wa_authorization(ctx_data.get("wa_authorization"), row.get("task_id")),
                # The verified sender (#1366 item 5). Dropped here, every task
                # read back from the store lost it, and no prompt rendered it.
                verified_sender=decode_verified_sender(ctx_data.get("verified_sender"), row.get("task_id")),
                # Who created the task (#1366). Dropped here, every engine task read back looked like a user's.
                origin=decode_task_origin(ctx_data.get("origin"), row.get("task_id")),
            )
        except Exception as e:
            logger.warning(f"Failed to decode context for task {row.get('task_id')}: {e}")
            context = TaskContext(
                channel_id=None,
                user_id=None,
                correlation_id=str(uuid.uuid4()),
                parent_task_id=None,
                agent_occurrence_id=agent_occurrence_id,
            )
    else:
        context = TaskContext(
            channel_id=None,
            user_id=None,
            correlation_id=str(uuid.uuid4()),
            parent_task_id=None,
            agent_occurrence_id=agent_occurrence_id,
        )

    preferred_language: Optional[str] = context.preferred_language if context is not None else None

    # Outcome.
    outcome: Optional[TaskOutcome] = None
    outcome_data = row.get("outcome")
    if isinstance(outcome_data, str):
        try:
            outcome_data = json.loads(outcome_data)
        except json.JSONDecodeError:
            outcome_data = None
    if isinstance(outcome_data, dict) and outcome_data:
        try:
            outcome = TaskOutcome.model_validate(outcome_data)
        except Exception:
            logger.warning(f"Failed to decode outcome for task {row.get('task_id')}")
            outcome = None

    # Images: carried in context's __agent_images__ private namespace.
    images: List[ImageContent] = []
    if isinstance(ctx_data, dict):
        raw_images = ctx_data.get("__agent_images__") or []
        if isinstance(raw_images, list):
            for img in raw_images:
                try:
                    if isinstance(img, dict):
                        images.append(ImageContent.model_validate(img))
                except Exception as e:
                    logger.warning(f"Failed to decode image for task {row.get('task_id')}: {e}")

    updated_info_available = bool(row.get("updated_info_available", False))

    return Task(
        task_id=str(row["task_id"]),
        channel_id=str(row.get("channel_id", "")),
        agent_occurrence_id=agent_occurrence_id,
        description=str(row.get("description", "")),
        status=status,
        priority=int(row.get("priority", 0)),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        parent_task_id=row.get("parent_task_id"),
        context=context,
        preferred_language=preferred_language,
        outcome=outcome,
        signed_by=row.get("signed_by"),
        signature=row.get("signature"),
        signed_at=row.get("signed_at"),
        updated_info_available=updated_info_available,
        updated_info_content=row.get("updated_info_content"),
        updated_info_sender=(
            decode_verified_sender(ctx_data.get("__agent_updated_info_sender__"), row.get("task_id"))
            if isinstance(ctx_data, dict)
            else None
        ),
        images=images,
        veto_record=_decode_veto_record(ctx_data, row.get("task_id")),
    )


def _list_with_filter(
    filter_dict: Dict[str, Any],
    *,
    limit: Optional[int] = None,
) -> List[Task]:
    """Paginate `task_list`. Returns Task objects DESC by created_at."""
    engine = _get_engine()
    last_ts = "9999-12-31T23:59:59Z"
    last_id = ""
    page_size = 200 if limit is None else min(200, max(limit, 1))
    collected: List[Task] = []

    while True:
        cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
        raw = engine.task_list(json.dumps(filter_dict), cursor_json, page_size)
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
                collected.append(_persist_row_to_task(row))
            except Exception as e:
                logger.warning(
                    "Failed to materialize persist task row %s: %s",
                    row.get("task_id"),
                    e,
                )
            last_ts = str(row.get("created_at", last_ts))
            last_id = str(row.get("task_id", ""))
            if limit is not None and len(collected) >= limit:
                return collected
        if len(items) < page_size:
            break
    return collected


# ---------------------------------------------------------------------------
# Public API — signatures preserved verbatim from the legacy raw-sqlite3 impl.
# ---------------------------------------------------------------------------


def get_task_raw_context(task_id: str) -> Dict[str, Any]:
    """The task's PERSISTED context dict, before materialization drops most of it.

    ``_persist_row_to_task`` builds a ``TaskContext`` out of seven named fields
    (channel_id, user_id, correlation_id, parent_task_id, agent_occurrence_id,
    preferred_language, envelope). Everything else the row carries is silently
    discarded — including the signed deferral resolution that
    ``WiseAuthorityService.resolve_deferral`` writes to
    ``context["deferral"]["resolution"]``.

    So a caller that needs to know whether a wise authority has ANSWERED cannot
    learn it from a ``Task``: the marker is real in the database and absent
    from the object. Reading the row is the only way to see it, and this
    function exists so that fact is stated once instead of being rediscovered
    as a guard that silently never fires.

    Returns an empty dict when the task is missing or the context is
    unreadable — callers treat "no marker" as "not answered", which is the
    conservative direction for every current caller.
    """
    try:
        # _get_engine() RAISES when persistence is not bootstrapped, so it has to
        # be inside the guard, not above it. Before this helper existed the
        # caller read an attribute off an already-loaded Task and touched no
        # database at all; leaving the lookup unguarded turned a path that never
        # needed persistence into one that hard-fails without it — which is a
        # regression in reach, not just in tests. "No engine" means "no marker
        # visible", and the caller then falls back to the status check exactly
        # as it did before.
        engine = _get_engine()
        raw = engine.task_get(task_id)
    except Exception as e:
        logger.debug(f"Raw context unavailable for task {task_id}: {e}")
        return {}
    if raw is None:
        return {}
    row = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(row, dict):
        return {}
    ctx = row.get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except (ValueError, TypeError):
            return {}
    return ctx if isinstance(ctx, dict) else {}


def get_task_by_id_any_occurrence(task_id: str) -> Optional[Task]:
    """Get a task by ID without filtering by occurrence_id."""
    engine = _get_engine()
    try:
        raw = engine.task_get(task_id)
    except Exception as e:
        logger.exception(f"Failed to get task {task_id} (any occurrence): {e}")
        return None
    if raw is None:
        logger.warning(f"Task {task_id} not found (any occurrence)")
        return None
    row = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(row, dict):
        return None
    return _persist_row_to_task(row)


def get_task_occurrence_id_for_update(task_id: str) -> Optional[str]:
    """Get the correct occurrence_id for updating a task's status.

    See the docstring on the legacy impl for the 6-scenario matrix; this
    function just reads the persisted row's agent_occurrence_id since
    persist holds the authoritative value.
    """
    engine = _get_engine()
    try:
        raw = engine.task_get(task_id)
    except Exception as e:
        logger.exception(f"Failed to get occurrence_id for task {task_id}: {e}")
        return None
    if raw is None:
        logger.warning(f"Task {task_id} not found when looking up occurrence_id for update")
        return None
    row = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(row, dict):
        return None
    return str(row.get("agent_occurrence_id", "default"))


def get_tasks_by_status(status: TaskStatus, occurrence_id: str = "default") -> List[Task]:
    """Returns all tasks with the given status and occurrence as Task objects, ASC by created_at."""
    if not isinstance(status, TaskStatus):
        raise TypeError(f"Expected TaskStatus enum, got {type(status)}: {status}")

    try:
        tasks = _list_with_filter({"status": status.value, "agent_occurrence_id": occurrence_id})
    except Exception as e:
        logger.exception(f"Failed to get tasks with status {status.value} for occurrence {occurrence_id}: {e}")
        return []
    tasks.sort(key=lambda t: t.created_at)
    return tasks


def get_all_tasks(occurrence_id: str = "default") -> List[Task]:
    """Returns all tasks for the occurrence, ASC by created_at."""
    try:
        tasks = _list_with_filter({"agent_occurrence_id": occurrence_id})
    except Exception as e:
        logger.exception(f"Failed to get all tasks for occurrence {occurrence_id}: {e}")
        return []
    tasks.sort(key=lambda t: t.created_at)
    return tasks


def _is_correlation_id_constraint_violation(error_msg: str) -> bool:
    """Check if error message indicates a unique constraint violation on correlation_id."""
    return "unique constraint" in error_msg and ("correlation" in error_msg or "json_extract" in error_msg)


def _get_correlation_id_from_task(task: Task) -> Optional[str]:
    """Extract correlation_id from task context if available."""
    if not task.context:
        return None
    return getattr(task.context, "correlation_id", None)


def _handle_duplicate_task(task: Task) -> str:
    """Handle duplicate task detection by returning existing task_id."""
    correlation_id = _get_correlation_id_from_task(task)
    logger.info(
        f"Task with correlation_id={correlation_id} already exists for occurrence {task.agent_occurrence_id}, "
        "skipping duplicate (race condition prevented)"
    )
    if not correlation_id:
        return task.task_id
    existing_task = get_task_by_correlation_id(correlation_id, task.agent_occurrence_id)
    if existing_task:
        return existing_task.task_id
    return task.task_id


def add_task(task: Task) -> str:
    """Insert a task. Returns the task_id. On correlation_id conflict, returns the existing id.

    Legacy DB had a UNIQUE INDEX on tasks.context_json.correlation_id (migration
    006). Persist's `cirislens_tasks` doesn't carry that constraint, so we
    enforce it client-side here before upsert.
    """
    engine = _get_engine()
    correlation_id = _get_correlation_id_from_task(task)
    if correlation_id:
        existing = get_task_by_correlation_id(correlation_id, task.agent_occurrence_id)
        if existing is not None and existing.task_id != task.task_id:
            return _handle_duplicate_task(task)
    try:
        engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
        if correlation_id:
            # Indexed whatever its created_at says (the incremental refresh
            # only reads rows newer than the newest indexed one).
            index = _correlation_indexes.get((id(engine), task.agent_occurrence_id))
            if index is not None:
                index.by_correlation[correlation_id] = task.task_id
        images_count = len(task.images) if task.images else 0
        if images_count > 0:
            logger.info(
                f"Added task ID {task.task_id} (occurrence: {task.agent_occurrence_id}) with {images_count} images."
            )
        else:
            logger.info(f"Added task ID {task.task_id} (occurrence: {task.agent_occurrence_id}) to database.")
        return task.task_id
    except Exception as e:
        error_msg = str(e).lower()
        if _is_correlation_id_constraint_violation(error_msg):
            return _handle_duplicate_task(task)
        logger.exception(f"Failed to add task {task.task_id}: {e}")
        raise


def get_task_by_id(task_id: str, occurrence_id: str = "default") -> Optional[Task]:
    engine = _get_engine()
    try:
        raw = engine.task_get(task_id)
    except Exception as e:
        logger.exception(f"Failed to get task {task_id} for occurrence {occurrence_id}: {e}")
        return None
    if raw is None:
        return None
    row = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(row, dict):
        return None
    if str(row.get("agent_occurrence_id")) != occurrence_id:
        return None
    return _persist_row_to_task(row)


def update_task_status(
    task_id: str,
    new_status: TaskStatus,
    occurrence_id: str,
) -> bool:
    """Update the status of a task."""
    engine = _get_engine()

    existing = get_task_by_id(task_id, occurrence_id)
    if existing is None:
        logger.warning(f"Task ID {task_id} not found for status update in occurrence {occurrence_id}.")
        return False

    try:
        # persist's task_update_status writes status + updated_at, no outcome.
        engine.task_update_status(task_id, new_status.value, None)
        logger.info(f"Updated status of task ID {task_id} to {new_status.value}.")
        return True
    except Exception as e:
        logger.exception(f"Failed to update task status for {task_id}: {e}")
        return False


def transfer_task_ownership(
    task_id: str,
    from_occurrence_id: str,
    to_occurrence_id: str,
    time_service: TimeServiceProtocol,
    audit_service: AuditServiceProtocol,
) -> bool:
    """Transfer task ownership from one occurrence to another.

    Used when claiming shared tasks (transfer from '__shared__' to the
    claiming occurrence so seed thoughts can be processed).
    """
    success = False
    engine = _get_engine()

    try:
        raw = engine.task_get(task_id)
    except Exception as e:
        logger.exception(f"Failed to load task {task_id} for ownership transfer: {e}")
        raw = None

    if raw is None:
        logger.warning(f"Task {task_id} not found with occurrence {from_occurrence_id} for ownership transfer")
    else:
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            logger.warning(f"Task {task_id} returned non-dict row for ownership transfer")
        elif str(row.get("agent_occurrence_id")) != from_occurrence_id:
            logger.warning(f"Task {task_id} not found with occurrence {from_occurrence_id} for ownership transfer")
        else:
            try:
                row["agent_occurrence_id"] = to_occurrence_id
                row["updated_at"] = time_service.now_iso()
                task = _persist_row_to_task(row)
                engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
                logger.info(f"Transferred ownership of task {task_id} from {from_occurrence_id} to {to_occurrence_id}")
                success = True
            except Exception as e:
                logger.exception(f"Failed to transfer task ownership for {task_id}: {e}")
                success = False

    audit_event = AuditEventData(
        entity_id=task_id,
        actor="system",
        outcome="success" if success else "failed",
        severity="info",
        action="task_ownership_transfer",
        resource="task",
        metadata={
            "task_id": task_id,
            "from_occurrence_id": from_occurrence_id,
            "to_occurrence_id": to_occurrence_id,
            "task_type": "shared_coordination",
        },
    )

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(audit_service.log_event("task_ownership_transfer", cast(EventPayload, audit_event)))
    except RuntimeError:
        logger.debug("No event loop running, audit logging deferred")

    return success


def update_task_context_and_signing(
    task_id: str,
    occurrence_id: str,
    context: TaskContext,
    time_service: TimeServiceProtocol,
    signed_by: Optional[str] = None,
    signature: Optional[str] = None,
    signed_at: Optional[str] = None,
) -> bool:
    """Update the context and signing metadata for an existing task."""
    engine = _get_engine()

    existing = get_task_by_id(task_id, occurrence_id)
    if existing is None:
        logger.warning(
            "Task %s not found when updating context/signature for occurrence %s",
            task_id,
            occurrence_id,
        )
        return False

    existing.context = context
    existing.preferred_language = context.preferred_language
    existing.signed_by = signed_by
    existing.signature = signature
    existing.signed_at = signed_at
    existing.updated_at = time_service.now_iso()

    try:
        engine.task_upsert(json.dumps(_task_to_persist_payload(existing)))
        logger.info(
            "Updated context and signing metadata for task %s (occurrence: %s)",
            task_id,
            occurrence_id,
        )
        return True
    except Exception as e:
        logger.exception(
            "Failed to update context/signature for task %s (occurrence: %s): %s",
            task_id,
            occurrence_id,
            e,
        )
        return False


def append_task_vetoes(task_id: str, entries: List[VetoRecordEntry]) -> bool:
    """Add conscience vetoes to a task's record (any occurrence; #1366 item 8).

    Entries already recorded (same ``veto_id``) are replaced, so a later
    discharge updates the entry in place. Raw context keys this layer does not
    model (the deferral resolution, ...) are kept: the context is merged, not
    rebuilt from the materialized ``TaskContext``. Never raises: a record that
    cannot be written still holds for the current thought, which carries it in
    its conscience feedback.
    """
    if not entries:
        return True
    try:
        engine = _get_engine()
        raw = engine.task_get(task_id)
        if raw is None:
            return False
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            return False
        raw_ctx = row.get("context")
        if isinstance(raw_ctx, str):
            raw_ctx = json.loads(raw_ctx)
        task = _persist_row_to_task(row)
        by_id = {e.veto_id: e for e in task.veto_record}
        for entry in entries:
            by_id[entry.veto_id] = entry
        task.veto_record = list(by_id.values())
        payload = _task_to_persist_payload(task)
        payload["context"] = {**(raw_ctx if isinstance(raw_ctx, dict) else {}), **(payload.get("context") or {})}
        engine.task_upsert(json.dumps(payload))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not record conscience vetoes on task %s: %s", task_id, e)
        return False


def clear_task_images(
    task_id: str,
    occurrence_id: str,
    time_service: TimeServiceProtocol,
) -> bool:
    """Clear images from a task (for privacy/storage cleanup on completion)."""
    engine = _get_engine()

    existing = get_task_by_id(task_id, occurrence_id)
    if existing is None:
        logger.debug(f"Task {task_id} not found or no images to clear (occurrence: {occurrence_id})")
        return False

    existing.images = []
    existing.updated_at = time_service.now_iso()
    try:
        engine.task_upsert(json.dumps(_task_to_persist_payload(existing)))
        logger.info(f"Cleared images from task {task_id} (occurrence: {occurrence_id})")
        return True
    except Exception as e:
        logger.exception(f"Failed to clear images for task {task_id}: {e}")
        return False


def task_exists(task_id: str) -> bool:
    return get_task_by_id(task_id) is not None


async def add_system_task(
    task: Task,
    auth_service: Optional["AuthenticationServiceProtocol"] = None,
) -> str:
    """Add a system task, signed by the agent: tasks are the agent's work.

    The task carries a deployment envelope (CIRISAgent#1366 item 19): the tool
    gate denies a task with none. Issued before signing, so the signature covers
    the bound task as stored.

    Only engine code adds a system task, so one with no recorded origin is marked ``ENGINE_SYSTEM`` here (#1366):
    the origin comes from this call path, never from the task lacking a sender. A set origin is kept.
    """
    if task.context is not None and task.context.origin is None:
        task.context = task.context.model_copy(update={"origin": TaskOrigin.ENGINE_SYSTEM})
    if task.context is None or task.context.envelope is None:
        from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_task_envelope_best_effort

        issue_task_envelope_best_effort(task)
    if auth_service:
        try:
            task.signed_by, task.signature, task.signed_at = await auth_service.sign_system_task(task)
            logger.info(f"Signed system task {task.task_id} as the agent ({task.signed_by})")
        except Exception as e:
            logger.error(f"Failed to sign system task: {e}")
    return add_task(task)


#: Newest completed tasks (by creation) searched for the most recently updated.
RECENT_COMPLETED_WINDOW = 50

#: One answer serves every thought of a round that asks within this many seconds.
RECENT_COMPLETED_TTL_SECONDS = 2.0

_recent_completed_cache: Dict[Tuple[int, str, int], Tuple[float, List[Task]]] = {}


def get_recent_completed_tasks(
    occurrence_id: str = "default",
    limit: int = 10,
) -> List[Task]:
    """The ``limit`` most recently updated COMPLETED tasks.

    Runs on every thought's context build. It used to materialize every task
    the occurrence had ever had and filter in Python; now it asks for
    COMPLETED rows and looks only at the newest RECENT_COMPLETED_WINDOW by
    creation (at least 5x ``limit``), and one answer serves every caller
    within RECENT_COMPLETED_TTL_SECONDS (a round's whole batch). A task
    created before that window and completed just now is not listed -- the
    context it feeds is a recent-activity summary, not an audit.
    """
    now = time.monotonic()
    window = max(RECENT_COMPLETED_WINDOW, limit * 5)
    rows: List[Dict[str, Any]] = []
    try:
        # Keyed on the engine too: a new engine (tests, a re-initialized store)
        # never sees another's answer.
        key = (id(_get_engine()), occurrence_id, limit)
        cached = _recent_completed_cache.get(key)
        if cached is not None and now - cached[0] < RECENT_COMPLETED_TTL_SECONDS:
            return list(cached[1])
        for page in _task_pages(
            {"status": TaskStatus.COMPLETED.value, "agent_occurrence_id": occurrence_id}, page_size=min(200, window)
        ):
            rows.extend(page)
            if len(rows) >= window:
                break
        # Sort the raw rows and build models only for the ones returned.
        rows.sort(key=lambda r: str(r.get("updated_at", "")), reverse=True)
        recent = [_persist_row_to_task(row) for row in rows[:limit]]
        _recent_completed_cache[key] = (now, recent)
        return list(recent)
    except Exception as e:
        logger.exception(f"Failed to get recent completed tasks for occurrence {occurrence_id}: {e}")
        return []


def get_top_tasks(
    occurrence_id: str = "default",
    limit: int = 10,
) -> List[Task]:
    """Get top pending tasks for occurrence ordered by priority (highest first) then by creation date.

    Asks the substrate for PENDING rows only (was: every task, filtered in Python).
    """
    pending = get_tasks_by_status(TaskStatus.PENDING, occurrence_id)
    sorted_tasks = sorted(pending, key=lambda t: (-getattr(t, "priority", 0), getattr(t, "created_at", "")))
    return sorted_tasks[:limit]


def get_pending_tasks_for_activation(
    occurrence_id: str = "default",
    limit: int = 10,
) -> List[Task]:
    """Get pending tasks for occurrence ordered by priority (highest first) then by creation date."""
    pending_tasks = get_tasks_by_status(TaskStatus.PENDING, occurrence_id)
    sorted_tasks = sorted(pending_tasks, key=lambda t: (-getattr(t, "priority", 0), getattr(t, "created_at", "")))
    return sorted_tasks[:limit]


def _task_pages(filter_dict: Dict[str, Any], page_size: int = 200) -> Iterator[List[Dict[str, Any]]]:
    """Yield `task_list` pages as raw row dicts, newest first (DESC by created_at).

    For callers that count, look for one row, or want only the newest few:
    they stop early and never build a Task model for rows they discard.
    """
    engine = _get_engine()
    last_ts = "9999-12-31T23:59:59Z"
    last_id = ""
    while True:
        cursor_json = json.dumps({"version": "v1", "last_ts": last_ts, "last_id": last_id})
        raw = engine.task_list(json.dumps(filter_dict), cursor_json, page_size)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            return
        items = (parsed.get("items") if isinstance(parsed, dict) else None) or []
        rows = [row for row in items if isinstance(row, dict)]
        if not rows:
            return
        yield rows
        last_ts = str(rows[-1].get("created_at", last_ts))
        last_id = str(rows[-1].get("task_id", ""))
        if len(items) < page_size:
            return


def _count_with_filter(filter_dict: Dict[str, Any]) -> int:
    """Count `task_list` rows without materializing Task models (see count_tasks)."""
    return sum(len(page) for page in _task_pages(filter_dict))


def _row_correlation_id(row: Dict[str, Any], expected: Optional[str] = None) -> Optional[str]:
    """The row's context correlation_id. With ``expected``, a row whose raw
    context text does not even contain it is rejected without parsing."""
    ctx = row.get("context")
    if isinstance(ctx, str):
        if expected is not None and expected not in ctx:
            return None
        try:
            ctx = json.loads(ctx)
        except json.JSONDecodeError:
            return None
    if isinstance(ctx, dict):
        value = ctx.get("correlation_id")
        return str(value) if value is not None else None
    return None


def count_tasks(status: Optional[TaskStatus] = None, occurrence_id: str = "default") -> int:
    """Count tasks matching the criteria.

    Counts substrate rows without building a Task model for each: this runs on
    every thought's context build, and materializing the whole task history to
    take its length grew with every task the agent had ever run.
    """
    try:
        if status:
            return _count_with_filter({"status": status.value, "agent_occurrence_id": occurrence_id})
        return _count_with_filter({"agent_occurrence_id": occurrence_id})
    except Exception as e:
        logger.exception(f"Failed to count tasks for occurrence {occurrence_id}: {e}")
        return 0


def walk_tasks(created_before: Optional[datetime] = None, created_after: Optional[datetime] = None) -> Iterator[Task]:
    """Every task of every occurrence, newest first: a child is made after its parent, so it comes before it here."""
    filter_dict: Dict[str, Any] = {}
    if created_before is not None:
        filter_dict["created_before"] = created_before.isoformat()
    if created_after is not None:
        filter_dict["created_after"] = created_after.isoformat()
    for page in _task_pages(filter_dict):
        for row in page:
            try:
                yield _persist_row_to_task(row)
            except Exception as e:
                logger.warning("Failed to materialize persist task row %s: %s", row.get("task_id"), e)


def delete_task(task_id: str) -> bool:
    """Delete one task with its thoughts. False when another row still refers to it, a child above all.

    An already deleted one is as good as deleted.
    """
    try:
        _get_engine().task_delete(task_id)
    except Exception as e:
        logger.debug("Task %s stays for now: %s", task_id, type(e).__name__)
        return False
    return True


def delete_tasks_by_ids(task_ids: List[str]) -> int:
    """Deletes tasks (and cascades thoughts + feedback_mappings) with the given IDs.

    Persist's `task_delete` cascades to thoughts via FK. The legacy
    `feedback_mappings` cascade is handled by persist's row-deletion
    cascade on `cirislens_thoughts` (and is otherwise unused at the
    agent layer, see CIRISAgent#763 inventory).
    """
    if not task_ids:
        logger.warning("No task IDs provided for deletion.")
        return 0

    logger.warning(f"DELETE_OPERATION: delete_tasks_by_ids called with {len(task_ids)} tasks: {task_ids}")
    import traceback

    logger.warning(f"DELETE_OPERATION: Called from: {''.join(traceback.format_stack()[-3:-1])}")

    engine = _get_engine()
    deleted_count = 0
    failed_ids: List[str] = []
    for tid in task_ids:
        try:
            ok = engine.task_delete(tid)
        except Exception as e:
            # persist's `task_delete` cascades the task's child thoughts via
            # migration V035, so the old "FK-blocked by child thoughts"
            # soft-cancel fallback no longer applies. A Conflict here means
            # some *other* row still references the task — log it honestly
            # rather than masking a stale row as a successful cancel.
            logger.exception(f"Failed to delete task {tid}: {e}")
            failed_ids.append(tid)
            continue
        if ok:
            deleted_count += 1

    if deleted_count > 0:
        logger.info(f"Successfully deleted {deleted_count} task(s) with IDs: {task_ids}.")

    # A FAILURE IS NOT AN ABSENCE (CIRISAgent#1070).
    #
    # Every exception above was swallowed into `continue`, so a delete that
    # ERRORED fell through to the "or they were already deleted" line — telling
    # an operator the row was gone when it was still there and had refused to go:
    #
    #   ERROR   Failed to delete task WAKEUP_SHARED_...: FOREIGN KEY constraint failed
    #   WARNING No tasks found with IDs: [...] (or they were already deleted).
    #
    # Two lines apart, flatly contradicting each other. Say which happened.
    if failed_ids:
        logger.error(
            "%d task(s) could NOT be deleted and are still present: %s " "(see the exception(s) above for why)",
            len(failed_ids),
            failed_ids,
        )
    elif deleted_count == 0:
        logger.warning(f"No tasks found with IDs: {task_ids} for deletion (or they were already deleted).")

    # Returns a COUNT, not a bool. It was typed `bool` while two callers already
    # named the result a count — `orphaned_tasks_deleted_count` and
    # `deleted_tasks` — and one of them logged it straight into a message,
    # producing "Deleted False stale active wakeup tasks".
    return deleted_count


def get_tasks_older_than(older_than_timestamp: str, occurrence_id: str = "default") -> List[Task]:
    """Get all tasks for occurrence with created_at older than the given ISO timestamp."""
    try:
        all_tasks = _list_with_filter({"agent_occurrence_id": occurrence_id})
    except Exception as e:
        logger.exception(f"Failed to get tasks older than {older_than_timestamp} for occurrence {occurrence_id}: {e}")
        return []
    return [t for t in all_tasks if t.created_at < older_than_timestamp]


def get_active_task_for_channel(channel_id: str, occurrence_id: str = "default") -> Optional[Task]:
    """Get the active task for a specific channel and occurrence, if one exists."""
    try:
        active_tasks = _list_with_filter(
            {
                "status": TaskStatus.ACTIVE.value,
                "agent_occurrence_id": occurrence_id,
                "channel_id": channel_id,
            }
        )
    except Exception as e:
        logger.exception(f"Failed to get active task for channel {channel_id} occurrence {occurrence_id}: {e}")
        return None
    # Persist returns DESC by created_at; pick the newest matching.
    for task in active_tasks:
        if task.channel_id == channel_id:
            logger.info(
                f"[GET_ACTIVE_TASK] Found active task for channel {channel_id}: task_id={task.task_id}, "
                f"description={task.description[:100] if task.description else 'N/A'}"
            )
            return task
    logger.info(f"[GET_ACTIVE_TASK] No active task found for channel {channel_id}")
    return None


def _is_committed_action(action_type: str) -> bool:
    """Check if an action type represents a committed (non-PONDER) action."""
    return action_type != "PONDER" and action_type != HandlerActionType.PONDER.value


def _task_has_committed_action(task_id: str, occurrence_id: str) -> bool:
    """Check if task has any completed thoughts with non-PONDER action."""
    from ciris_engine.logic.persistence.models.thoughts import get_thoughts_by_task_id

    thoughts = get_thoughts_by_task_id(task_id, occurrence_id)
    for thought in thoughts:
        if thought.status != ThoughtStatus.COMPLETED:
            continue
        if thought.final_action and _is_committed_action(thought.final_action.action_type):
            logger.info(
                f"Task {task_id} already committed to action {thought.final_action.action_type}, "
                "cannot set updated_info_available flag"
            )
            return True
    return False


def _serialize_image(img: Any) -> Any:
    """Serialize an image to dict format."""
    if hasattr(img, "model_dump"):
        return img.model_dump()
    return img if isinstance(img, dict) else {}


def _prepare_images(task: Task, images: List[Any]) -> tuple[List[ImageContent], int]:
    """Prepare combined image list from existing and new images.

    Returns:
        Tuple of (combined_images, new_images_count)
    """
    existing_images = task.images if task else []
    new_images_data = [_serialize_image(img) for img in images]
    combined_raw = [_serialize_image(img) for img in existing_images] + new_images_data
    combined: List[ImageContent] = []
    for img in combined_raw:
        try:
            if isinstance(img, ImageContent):
                combined.append(img)
            elif isinstance(img, dict):
                combined.append(ImageContent.model_validate(img))
        except Exception as e:
            logger.warning(f"Skipping invalid image while preparing task {task.task_id}: {e}")
    return combined, len(new_images_data)


def clear_task_updated_info_flag(task_id: str) -> bool:
    """Clear updated_info_available on a task (any occurrence). Returns True on a write."""
    engine = _get_engine()
    try:
        raw = engine.task_get(task_id)
        if raw is None:
            return False
        row = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(row, dict):
            return False
        task = _persist_row_to_task(row)
        task.updated_info_available = False
        engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
        return True
    except Exception as e:
        logger.exception(f"Failed to clear updated_info_available flag for task {task_id}: {e}")
        return False


def set_task_updated_info_flag(
    task_id: str,
    updated_content: str,
    occurrence_id: str,
    time_service: TimeServiceProtocol,
    db_path: Optional[str] = None,
    images: Optional[List[Any]] = None,
    sender: Optional[VerifiedSender] = None,
) -> bool:
    """Set the updated_info_available flag on a task with new observation content.

    ``sender`` is the coalesced message's own verified sender (#1366 item 5).
    It replaces any earlier update's sender together with the content, so the
    pair never mixes two messages; None records "not verified", never the task
    creator.

    Returns False if task already committed to non-PONDER action or doesn't belong to occurrence.
    """
    task = get_task_by_id(task_id, occurrence_id)
    if not task or task.agent_occurrence_id != occurrence_id:
        logger.warning(
            f"Task {task_id} does not belong to occurrence {occurrence_id}, cannot set updated_info_available flag"
        )
        return False

    if _task_has_committed_action(task_id, occurrence_id):
        return False

    task.updated_info_available = True
    task.updated_info_content = updated_content
    task.updated_info_sender = sender
    task.updated_at = time_service.now_iso()
    if images:
        combined, new_count = _prepare_images(task, images)
        task.images = combined
        logger.info(f"[VISION] Appending {new_count} images to task {task_id}")

    engine = _get_engine()
    try:
        engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
        logger.info(f"Set updated_info_available flag for task {task_id}")
        return True
    except Exception as e:
        logger.exception(f"Failed to set updated_info_available flag for task {task_id}: {e}")
        return False


# ==================== Multi-Occurrence Shared Task Functions ====================


class SharedTaskClaimNotPersisted(RuntimeError):
    """A shared-task claim reported success but the row is not in the store.

    Raised rather than returned so the caller cannot accidentally continue as if
    it held the task — the failure mode in #1057 was precisely an agent
    proceeding on a claim it did not have.
    """


#: Claim verifications that failed this process. Surfaced by /v1/system/health
#: so CIRISManager can see it without shelling into the container — the whole
#: reason #1057 took a fleet-wide inspection to find.
_SHARED_CLAIM_FAILURES: List[Dict[str, str]] = []


def record_shared_claim_failure(task_id: str, outcome: str) -> None:
    """Remember a claim that did not persist (bounded; newest kept)."""
    _SHARED_CLAIM_FAILURES.append(
        {"task_id": task_id, "outcome": outcome, "at": datetime.now(timezone.utc).isoformat()}
    )
    del _SHARED_CLAIM_FAILURES[:-20]


def get_shared_claim_failures() -> List[Dict[str, str]]:
    """Claim verifications that failed in this process, for health reporting."""
    return list(_SHARED_CLAIM_FAILURES)


#: The origin of each shared coordination task, by ``try_claim_shared_task``'s task_type.
_SHARED_TASK_ORIGINS: Dict[str, TaskOrigin] = {
    "wakeup": TaskOrigin.ENGINE_WAKEUP,
    "shutdown": TaskOrigin.ENGINE_SHUTDOWN,
}


def _shared_task_context(
    task_id: str, channel_id: str, time_service: TimeServiceProtocol, task_type: str = ""
) -> TaskContext:
    """The context a shared coordination task is created with: its deployment envelope and origin.

    Whichever occurrence claims a shared WAKEUP/SHUTDOWN task would otherwise
    inherit an envelope-less task, which the tool gate denies (FSD/TASK_ENVELOPE.md
    §8). No envelope on an issuance failure: the task is still created, and denied.
    The origin is the engine's (#1366): ``ENGINE_SYSTEM`` for a task type not listed.
    """
    origin = _SHARED_TASK_ORIGINS.get(task_type.lower(), TaskOrigin.ENGINE_SYSTEM)
    envelope = None
    try:
        from ciris_engine.logic.infrastructure.authorization.envelope_issuer import (
            issue_deployment_envelope_from_cache,
        )

        envelope = issue_deployment_envelope_from_cache(
            task_id=task_id, agent_occurrence_id="__shared__", time_service=time_service
        )
    except Exception as exc:
        logger.warning("Shared task %s: no envelope issued (%s); the tool gate will deny it", task_id, exc)
    return TaskContext(
        channel_id=channel_id,
        user_id=None,
        correlation_id=f"shared_{uuid.uuid4().hex[:8]}",
        parent_task_id=None,
        agent_occurrence_id="__shared__",
        envelope=envelope,
        origin=origin,
    )


def try_claim_shared_task(
    task_type: str,
    channel_id: str,
    description: str,
    priority: int,
    time_service: TimeServiceProtocol,
) -> tuple[Task, bool]:
    """Atomically create or retrieve a shared agent-level task.

    Uses persist's `task_try_claim_shared`, which performs the atomic
    "create if not exists, return existing otherwise" semantics that the
    legacy INSERT-OR-IGNORE provided. Stale-task handling preserved from
    legacy implementation.
    """
    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    task_id = f"{task_type.upper()}_SHARED_{date_str}"

    # Stale-task pre-check: if an existing shared task is in terminal status
    # or too old, delete it before claiming so the new agent gets a fresh task.
    existing = get_task_by_id(task_id, "__shared__")
    if existing:
        try:
            created_at = datetime.fromisoformat(existing.created_at.replace("Z", "+00:00"))
        except Exception:
            created_at = time_service.now()
        task_age = time_service.now() - created_at
        is_fresh = task_age < timedelta(minutes=10)
        is_reusable_status = existing.status in [TaskStatus.PENDING, TaskStatus.ACTIVE]

        if not is_reusable_status:
            logger.warning(
                f"Shared task {task_id} exists but has terminal status {existing.status.value}. "
                "This stale task should have been cleaned up. Creating new task instead."
            )
            delete_tasks_by_ids([task_id])
        elif not is_fresh:
            logger.warning(
                f"Shared task {task_id} exists but is stale (age: {task_age}). "
                "This old active task should have been cleaned up. Creating new task instead."
            )
            delete_tasks_by_ids([task_id])
        else:
            logger.info(
                f"Shared task {task_id} already exists (status={existing.status.value}, age={task_age}), "
                "returning existing task"
            )
            return (existing, False)

    now = time_service.now_iso()
    payload: Dict[str, Any] = {
        "task_id": task_id,
        "channel_id": channel_id,
        "agent_occurrence_id": "__shared__",
        "description": description,
        "status": TaskStatus.PENDING.value,
        "priority": priority,
        "created_at": now,
        "updated_at": now,
    }
    payload["context"] = _shared_task_context(task_id, channel_id, time_service, task_type).model_dump(mode="json")

    engine = _get_engine()
    try:
        raw = engine.task_try_claim_shared(json.dumps(payload))
    except Exception as e:
        logger.exception(f"Failed to claim shared task {task_id}: {e}")
        raise

    parsed = json.loads(raw) if isinstance(raw, str) else raw
    outcome = parsed.get("outcome") if isinstance(parsed, dict) else None
    task_row = parsed.get("task") if isinstance(parsed, dict) else None
    if not isinstance(task_row, dict):
        raise RuntimeError(f"Shared task {task_id} claim returned no task row")

    task = _persist_row_to_task(task_row)

    # READ BACK BEFORE DECLARING SUCCESS (CIRISAgent#1057).
    #
    # This used to return on the substrate's word alone. datum logged
    # "This occurrence claimed shared ..." on every boot while its store held NO
    # wakeup task for that day — and no row of any kind for 17 days. The agent
    # then found 0 PENDING thoughts and span in WAKEUP to round 66, reporting
    # healthy the whole time, because nothing ever checked that the row it
    # believed it had written was actually there.
    #
    # A claim whose row cannot be read back is not a claim. We cannot fix the
    # write from here — we do not know yet why it fails — but an agent must not
    # proceed believing it holds a task it does not hold.
    readback = get_task_by_id(task_id, "__shared__")
    if readback is None:
        record_shared_claim_failure(task_id, outcome or "unknown")
        logger.critical(
            "SHARED TASK CLAIM DID NOT PERSIST: %s reported outcome=%r but the row cannot be read back "
            "from the store. The agent has NOT claimed this task and will find no work. "
            "This is CIRISAgent#1057 — check that the process is reading the same database it wrote to.",
            task_id,
            outcome,
        )
        raise SharedTaskClaimNotPersisted(
            f"Shared task {task_id} reported outcome={outcome!r} but is absent from the store"
        )

    if outcome == "stored":
        logger.info(f"Successfully claimed shared task {task_id} (verified present in store)")
        return (task, True)
    logger.info(f"Another occurrence claimed shared task {task_id} during race")
    return (task, False)


def get_shared_task_status(
    task_type: str,
    within_hours: int = 24,
) -> Optional[TaskStatus]:
    """Get the status of the most recent shared task of a given type."""
    latest = get_latest_shared_task(task_type, within_hours)
    if latest is None:
        return None
    return latest.status


def is_shared_task_completed(
    task_type: str,
    within_hours: int = 24,
) -> bool:
    """Check if a shared task of the given type has been completed recently."""
    status = get_shared_task_status(task_type, within_hours)
    return status == TaskStatus.COMPLETED if status else False


def get_latest_shared_task(task_type: str, within_hours: int = 24) -> Optional[Task]:
    """Get the most recent shared task of a given type."""
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=within_hours)
    cutoff_iso = cutoff_time.isoformat()
    pattern_prefix = f"{task_type.upper()}_SHARED_"

    try:
        shared_tasks = _list_with_filter({"agent_occurrence_id": "__shared__"})
    except Exception as e:
        logger.exception(f"Failed to get latest shared task for {task_type}: {e}")
        return None

    candidates = [t for t in shared_tasks if t.task_id.startswith(pattern_prefix) and t.created_at > cutoff_iso]
    if not candidates:
        return None
    candidates.sort(key=lambda t: t.created_at, reverse=True)
    return candidates[0]


class _CorrelationIndex:
    """correlation_id -> newest task_id for one occurrence, kept current incrementally.

    get_task_by_correlation_id runs on every add_task, and for a new message it
    is a miss: answered by a scan, that paged and decoded the occurrence's
    entire task history per inbound message. The substrate's TaskFilter has no
    correlation field, so the index lives here. Rows arrive newest first; each
    lookup reads only rows created after the newest one already indexed (one
    small page in steady state), whoever wrote them. A hit is confirmed with a
    point read, and if that task is gone the full scan answers instead, so a
    deleted task never shadows an older one.
    """

    REFRESH_PAGE = 20

    def __init__(self) -> None:
        self.by_correlation: Dict[str, str] = {}
        self.high_water: Optional[str] = None  # created_at of the newest indexed row

    def refresh(self, occurrence_id: str) -> None:
        newest: Optional[str] = None
        seen: set[str] = set()
        page_size = self.REFRESH_PAGE
        for page in _task_pages({"agent_occurrence_id": occurrence_id}, page_size=page_size):
            reached_indexed = False
            for row in page:
                created = str(row.get("created_at", ""))
                if self.high_water is not None and created < self.high_water:
                    reached_indexed = True
                    break
                if newest is None or created > newest:
                    newest = created
                correlation_id = _row_correlation_id(row)
                if correlation_id and correlation_id not in seen:
                    seen.add(correlation_id)  # newest first: the first row is the newest
                    self.by_correlation[correlation_id] = str(row.get("task_id", ""))
            if reached_indexed:
                break
        if newest is not None and (self.high_water is None or newest > self.high_water):
            self.high_water = newest


_correlation_indexes: Dict[Tuple[int, str], _CorrelationIndex] = {}


def _scan_for_correlation_id(correlation_id: str, occurrence_id: str) -> Optional[Task]:
    """The full newest-first scan (index fallback)."""
    for page in _task_pages({"agent_occurrence_id": occurrence_id}):
        for row in page:
            if _row_correlation_id(row, expected=correlation_id) == correlation_id:
                return _persist_row_to_task(row)
    return None


def get_task_by_correlation_id(correlation_id: str, occurrence_id: str = "default") -> Optional[Task]:
    """Query for a task by correlation_id (e.g., Reddit post/comment ID); the newest match.

    Served from _CorrelationIndex: rows created since the last lookup are read,
    the rest is already indexed. Only the matching row is materialized.
    """
    try:
        engine = _get_engine()
        key = (id(engine), occurrence_id)
        index = _correlation_indexes.get(key)
        if index is None:
            index = _correlation_indexes[key] = _CorrelationIndex()
        index.refresh(occurrence_id)
        task_id = index.by_correlation.get(correlation_id)
        if task_id is None:
            return None
        raw = engine.task_get(task_id)
        row = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(row, dict) and _row_correlation_id(row) == correlation_id:
            return _persist_row_to_task(row)
        # Deleted (or rewritten) since indexed: a scan answers, and re-indexes
        # what it finds (an older task with the same correlation id).
        index.by_correlation.pop(correlation_id, None)
        older = _scan_for_correlation_id(correlation_id, occurrence_id)
        if older is not None:
            index.by_correlation[correlation_id] = older.task_id
        return older
    except Exception as e:
        logger.exception(f"Failed to get task by correlation_id {correlation_id}: {e}")
    return None
