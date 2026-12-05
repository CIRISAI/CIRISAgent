"""What an emergency stop may do to the process, and the record it leaves.

TWO facts live here and nowhere else.

WHO OWNS THE PROCESS. On Android and iOS the interpreter runs inside the app's
process: ending it ends the app, and the host cannot start another interpreter.
Nothing in the repository told the two cases apart before this module, so the
answer is an explicit marker: `mark_process_owned()` is called by our own entry
point (`main.py`, which is what `ciris-agent` runs) and by nothing else. Absent
the marker the process is treated as the host's, and so is any Android or iOS
process whatever the marker says. A process that is not owned is never exited
and never signalled.

THE STOPPED RECORD. An owner's emergency stop holds until the owner resumes
it, in every layout (Eric, 2026-12-04: "It persists and the client is
responsible for making the resume accessible easily"). The stop writes
`<CIRIS_HOME>/emergency_stop.json` before anything else, and the agent then
stays up HELD: its API and auth keep answering, so a resume always has a
listener, and nothing acts or speaks. A restart of the process, of the
container or of an embedded runtime reads the record before the processor
dispatches anything and comes back held. A record that exists but cannot be
read still means stopped.

The record is removed by `clear_emergency_stop()`, and the one caller of that
is the verified RESUME command (`POST /v1/emergency/resume`): never the agent,
a timer, a restart, or anyone who is not the node's owner.

The gates read `stop_standing()` at the moment they act: the processor (held
the way the owner's pause holds it), the action dispatcher (no act of a thought
already in flight), the task scheduler, and the API's allowlist. It is one
`stat` of one file; nothing is cached, so nothing can go stale.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, List, Optional

from ciris_engine.schemas.services.shutdown import EmergencyStopRecord

logger = logging.getLogger(__name__)

EMERGENCY_STOP_FILENAME = "emergency_stop.json"
UNREADABLE_RECORD_REASON = "emergency stop record present but unreadable"

#: Audit event types, one per act, in the agent's own audit log (beside the owner's pause entries).
AUDIT_STOP = "agent_stopped_by_owner"
AUDIT_RESUME = "agent_resumed_by_owner"
AUDIT_STOP_HELD_ACROSS_START = "agent_stop_held_across_start"

_process_owned = False

#: A stop whose record could not be written still holds this process (fail closed); a restart would lose it.
_unrecorded_stop: Optional[EmergencyStopRecord] = None

#: What holds the running agent when the owner's stop lands (the processor binds one at start).
_hold_hooks: List[Callable[[], Awaitable[None]]] = []


def mark_process_owned() -> None:
    """Our own entry point declares that this process exists to run the agent."""
    global _process_owned
    _process_owned = True


def process_is_owned() -> bool:
    """True only when our entry point said so and this is not a phone app's process."""
    if not _process_owned:
        return False
    from ciris_engine.logic.utils.path_resolution import is_android, is_ios

    return not (is_android() or is_ios())


def bind_hold_hook(hook: Callable[[], Awaitable[None]]) -> None:
    """Register a step run when the owner's stop lands. One per bound method: a restarted runtime replaces its own."""
    name = getattr(hook, "__qualname__", repr(hook))
    _hold_hooks[:] = [h for h in _hold_hooks if getattr(h, "__qualname__", repr(h)) != name]
    _hold_hooks.append(hook)


def hold_hooks() -> List[Callable[[], Awaitable[None]]]:
    return list(_hold_hooks)


def emergency_stop_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_ciris_home

    return get_ciris_home() / EMERGENCY_STOP_FILENAME


def record_emergency_stop(
    reason: str, stopped_by: Optional[str] = None, stopped_at: Optional[datetime] = None
) -> EmergencyStopRecord:
    """Write the stopped record (replace in one step, so a reader never sees half of it).

    A record already in place is kept: the first stop's time and signer stand until the owner resumes.
    """
    standing = read_emergency_stop()
    if standing is not None:
        return standing
    record = EmergencyStopRecord(stopped_at=stopped_at or datetime.now(timezone.utc), reason=reason, stopped_by=stopped_by)
    global _unrecorded_stop
    path = emergency_stop_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(record.model_dump_json(), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        _unrecorded_stop = record
        logger.critical("[EMERGENCY] stopped record could NOT be written at %s (%s): held in this process only", path, e)
        return record
    logger.critical("[EMERGENCY] stopped record written: %s", path)
    return record


def read_emergency_stop() -> Optional[EmergencyStopRecord]:
    """The record, or None when the agent was not stopped by an emergency command."""
    path = emergency_stop_path()
    if not path.exists():
        return _unrecorded_stop
    try:
        return EmergencyStopRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("[EMERGENCY] stopped record at %s could not be read (%s); treating the agent as stopped", path, e)
        return EmergencyStopRecord(
            stopped_at=datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc), reason=UNREADABLE_RECORD_REASON
        )


def stop_standing() -> bool:
    """True while the record is in place. Read at the moment of each gated act; never cached."""
    if _unrecorded_stop is not None:
        return True
    try:
        return emergency_stop_path().exists()
    except OSError:
        return True


def clear_emergency_stop() -> bool:
    """Remove the record. Called by the verified RESUME command and by nothing else."""
    global _unrecorded_stop
    held_in_memory, _unrecorded_stop = _unrecorded_stop is not None, None
    path = emergency_stop_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return held_in_memory
    logger.critical("[EMERGENCY] stopped record removed: %s", path)
    return True
