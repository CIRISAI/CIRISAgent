"""The owner's pause: a brake that only the owner's resume releases.

`POST /v1/system/runtime/pause` is how a person stops their own agent from the
Interact screen (CSD-010). The stop takes no confirmation because it is
reversible, and it must be reversed by the person, not by the agent: a pause
that a crash, an update or a relaunch lifts is the agent resuming on its own
motion. So the pause is a record in the agent's data directory, written before
the processor is paused, read at start before the processor dispatches anything,
and removed only by a resume.

The shape mirrors the accord halt one level down (CC 4.2.1.1: a latch the store
records, not a flag in memory), and the two stay independent. A pause never
touches the halt latch; a resume under a standing halt is refused before this
record is cleared, so the owner's pause still stands after the halt ends.

Each pause and resume (and each start that comes up paused) is an entry in the
agent's own audit log: who, when, the reason, and the step it stopped at. It is
a local act of the owner on their own agent: no signed row, no trace event.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

OWNER_PAUSE_FILENAME = "owner_pause.json"

#: Audit event types, one per act. The family is the runtime's own audit log.
AUDIT_PAUSE = "runtime_paused_by_owner"
AUDIT_RESUME = "runtime_resumed_by_owner"
AUDIT_HELD_ACROSS_START = "runtime_pause_held_across_start"


class OwnerPauseRecord(BaseModel):
    """What the record on disk says about a standing pause."""

    model_config = ConfigDict(frozen=True)

    paused_by: str = Field(..., description="The authenticated caller who paused (user id), or 'system'")
    paused_at: datetime = Field(..., description="When the pause was made (UTC)")
    reason: Optional[str] = Field(None, description="The reason given with the pause, if any")
    step: Optional[str] = Field(None, description="The pipeline step the processor stopped at, if known")
    unreadable: bool = Field(
        False,
        description="True when a record exists but could not be parsed: it still holds the agent paused",
    )


def owner_pause_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_data_dir

    return get_data_dir() / OWNER_PAUSE_FILENAME


def read_owner_pause(path: Optional[Path] = None) -> Optional[OwnerPauseRecord]:
    """The standing pause, or None when there is none.

    Fails closed: a record that exists but cannot be read or parsed is still a
    pause (someone pressed stop; a damaged file must not release the brake).
    """
    target = path or owner_pause_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.error(f"[OWNER_PAUSE] pause record {target} exists but cannot be read ({exc}); holding paused")
        return _unreadable_record()
    try:
        return OwnerPauseRecord.model_validate(json.loads(raw))
    except (ValueError, TypeError) as exc:
        logger.error(f"[OWNER_PAUSE] pause record {target} is damaged ({exc}); holding paused")
        return _unreadable_record()


def _unreadable_record() -> OwnerPauseRecord:
    return OwnerPauseRecord(paused_by="unknown", paused_at=datetime.now(timezone.utc), unreadable=True)


def write_owner_pause(record: OwnerPauseRecord, path: Optional[Path] = None) -> bool:
    """Write the record atomically (temp file, fsync, rename). False if it could not be written."""
    target = path or owner_pause_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".owner_pause.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(record.model_dump_json())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError as exc:
        logger.error(f"[OWNER_PAUSE] could not record the pause at {target} ({exc}): it will not survive a restart")
        return False


def clear_owner_pause(path: Optional[Path] = None) -> bool:
    """Remove the record. True when no record remains."""
    target = path or owner_pause_path()
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.error(f"[OWNER_PAUSE] could not clear the pause record {target} ({exc})")
        return False
    return True


async def audit_owner_pause(
    audit_service: Any,
    event_type: str,
    *,
    actor: str,
    reason: Optional[str] = None,
    step: Optional[str] = None,
    paused_at: Optional[datetime] = None,
) -> None:
    """One entry in the agent's own audit log. Never raises: the brake does not depend on the log."""
    if audit_service is None or not hasattr(audit_service, "log_event"):
        logger.warning(f"[OWNER_PAUSE] no audit service: {event_type} by {actor} not written to the audit log")
        return
    from ciris_engine.schemas.services.graph.audit import AuditEventData

    metadata: dict[str, str | int | float | bool] = {}
    if step:
        metadata["step"] = step
    if paused_at is not None:
        metadata["paused_at"] = paused_at.isoformat()
    event = AuditEventData(
        entity_id="runtime",
        actor=actor,
        outcome="success",
        severity="info",
        action=event_type,
        resource="processor",
        reason=reason,
        metadata=metadata,
    )
    try:
        await audit_service.log_event(event_type, event)
    except Exception as exc:  # noqa: BLE001 — logging the act must never undo the act
        logger.error(f"[OWNER_PAUSE] audit write failed for {event_type} by {actor}: {exc}")
