"""The owner's pause: a brake that only the owner's resume releases.

`POST /v1/system/runtime/pause` is how a person stops their own agent from the
Interact screen (CSD-010). The stop takes no confirmation because it is
reversible, and it must be reversed by the person, not by the agent: a pause
that a crash, an update or a relaunch lifts is the agent resuming on its own
motion. So the pause is a record in the agent's store (persistence/standing.py), written before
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

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.logic.persistence.standing import StandingRecord, StandingUnreadable

logger = logging.getLogger(__name__)

OWNER_PAUSE_FILENAME = "owner_pause.json"

#: Audit event types, one per act. The family is the runtime's own audit log.
AUDIT_PAUSE = "runtime_paused_by_owner"
AUDIT_RESUME = "runtime_resumed_by_owner"
AUDIT_HELD_ACROSS_START = "runtime_pause_held_across_start"


class OwnerPauseRecord(BaseModel):
    """What the record says about a standing pause."""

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


_RECORD = StandingRecord("owner_pause", lambda: owner_pause_path())


def read_owner_pause() -> Optional[OwnerPauseRecord]:
    """The standing pause, or None when there is none.

    Fails closed: a record that exists but cannot be read or parsed is still a
    pause (someone pressed stop; a damaged record must not release the brake).
    """
    try:
        text = _RECORD.read()
        return None if text is None else OwnerPauseRecord.model_validate_json(text)
    except (StandingUnreadable, ValueError) as exc:
        logger.error(f"[OWNER_PAUSE] the pause record cannot be read ({type(exc).__name__}); holding paused")
        return OwnerPauseRecord(paused_by="unknown", paused_at=datetime.now(timezone.utc), unreadable=True)


def write_owner_pause(record: OwnerPauseRecord) -> bool:
    """Write the record. False if it could not be written."""
    try:
        _RECORD.write(record.model_dump_json())
        return True
    except OSError as exc:
        logger.error(f"[OWNER_PAUSE] could not record the pause ({exc}): it will not survive a restart")
        return False


def clear_owner_pause() -> bool:
    """Remove the record. True when no record remains."""
    try:
        _RECORD.clear()
        return True
    except Exception as exc:  # noqa: BLE001 - whatever it is, the pause still stands at the next start
        logger.error(f"[OWNER_PAUSE] could not clear the pause record ({exc})")
        return False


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
