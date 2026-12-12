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

THE LAST ACCEPTED COMMAND. A signed stop or resume is valid for five minutes, so
without a memory of it a captured RESUME would lift a later stop, and a captured
stop would undo a later resume. `<CIRIS_HOME>/emergency_command.json` holds the
`issued_at`, id and type of the last command the agent ACCEPTED, of either
type; the routes accept a command only when it was issued after that one, or
at the same second with an id not accepted at that second (`command_is_fresh`). The record outlives the stop record's removal and a
restart. A record that exists but cannot be read refuses every command: a stop
that stands then goes on standing, which is the safe side.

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

from ciris_engine.schemas.services.shutdown import EmergencyCommandRecord, EmergencyCommandType, EmergencyStopRecord

logger = logging.getLogger(__name__)

EMERGENCY_STOP_FILENAME = "emergency_stop.json"
EMERGENCY_COMMAND_FILENAME = "emergency_command.json"
UNREADABLE_RECORD_REASON = "emergency stop record present but unreadable"

#: Audit event types, one per act, in the agent's own audit log (beside the owner's pause entries).
AUDIT_STOP = "agent_stopped_by_owner"
AUDIT_RESUME = "agent_resumed_by_owner"
AUDIT_STOP_HELD_ACROSS_START = "agent_stop_held_across_start"

_process_owned = False

#: A stop whose record could not be written still holds this process (fail closed); a restart would lose it.
_unrecorded_stop: Optional[EmergencyStopRecord] = None

#: The last accepted command when its record could not be written: it still orders commands in this process.
_unrecorded_command: Optional[EmergencyCommandRecord] = None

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


class CommandRecordUnreadable(Exception):
    """The last-accepted-command record exists and cannot be read: no command can be ordered against it."""


def emergency_command_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_ciris_home

    return get_ciris_home() / EMERGENCY_COMMAND_FILENAME


def _utc(instant: datetime) -> datetime:
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def last_accepted_command() -> Optional[EmergencyCommandRecord]:
    """The last accepted emergency command, or None when none was ever accepted. Raises when unreadable."""
    path = emergency_command_path()
    try:
        if not path.exists():
            return _unrecorded_command
        on_disk = EmergencyCommandRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("[EMERGENCY] last-command record at %s could not be read (%s); refusing commands", path, e)
        raise CommandRecordUnreadable(str(e)) from e
    held = _unrecorded_command
    return held if held is not None and _utc(held.issued_at) > _utc(on_disk.issued_at) else on_disk


def command_is_fresh(issued_at: datetime, command_id: str) -> bool:
    """Whether a command may be accepted after the last accepted one. Raises when that record is unreadable.

    Issued later: yes. Issued earlier: no. Issued at the same instant (the composer stamps whole seconds, so a
    stop and its resume can share one): only with an id not accepted at that instant.
    """
    last = last_accepted_command()
    if last is None:
        return True
    issued, standing = _utc(issued_at), _utc(last.issued_at)
    if issued == standing:
        return command_id not in last.command_ids
    return issued > standing


def record_accepted_command(issued_at: datetime, command_id: str, command_type: EmergencyCommandType) -> None:
    """Remember the command just accepted (replace in one step). Never raises: unwritten, it holds in this process."""
    global _unrecorded_command
    issued = _utc(issued_at)
    try:
        last = last_accepted_command()
    except CommandRecordUnreadable:
        last = None
    same_instant = list(last.command_ids) if last is not None and _utc(last.issued_at) == issued else []
    if command_id not in same_instant:
        same_instant.append(command_id)
    record = EmergencyCommandRecord(
        issued_at=issued, command_ids=same_instant, last_command_id=command_id, last_command_type=command_type
    )
    path = emergency_command_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(record.model_dump_json(), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        _unrecorded_command = record
        logger.critical("[EMERGENCY] last-command record could NOT be written at %s (%s): held in this process only", path, e)
        return
    _unrecorded_command = None
