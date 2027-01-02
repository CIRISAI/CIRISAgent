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
responsible for making the resume accessible easily"). The stop writes its
record before anything else (into the store, or into a file when the store does
not take it: persistence/standing.py), and the agent then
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
stop would undo a later resume. A second record holds the
`issued_at`, id and type of the last command the agent ACCEPTED, of either
type; the routes accept a command only when it was issued after that one, or
at the same second with an id not accepted at that second (`command_is_fresh`). The record outlives the stop record's removal and a
restart. A record that exists but cannot be read refuses every command: a stop
that stands then goes on standing, which is the safe side.

The gates read `stop_standing()` at the moment they act: the processor (held
the way the owner's pause holds it), the action dispatcher (no act of a thought
already in flight), the task scheduler, and the API's allowlist.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, List, Optional

from ciris_engine.logic.persistence.standing import StandingRecord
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

#: When this process first found a record it could not read, for one that has no time of its own.
_first_unreadable: Optional[datetime] = None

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


def emergency_command_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_ciris_home

    return get_ciris_home() / EMERGENCY_COMMAND_FILENAME


_STOP = StandingRecord("emergency_stop", lambda: emergency_stop_path())
_COMMAND = StandingRecord("emergency_command", lambda: emergency_command_path())


def record_emergency_stop(
    reason: str, stopped_by: Optional[str] = None, stopped_at: Optional[datetime] = None
) -> EmergencyStopRecord:
    """Write the stopped record (in one step, so a reader never sees half of it).

    A record already in place is kept: the first stop's time and signer stand until the owner resumes.
    """
    standing = read_emergency_stop()
    if standing is not None:
        return standing
    record = EmergencyStopRecord(stopped_at=stopped_at or datetime.now(timezone.utc), reason=reason, stopped_by=stopped_by)
    global _unrecorded_stop
    try:
        _STOP.write(record.model_dump_json())
    except OSError as e:
        _unrecorded_stop = record
        logger.critical("[EMERGENCY] stopped record could NOT be written (%s): held in this process only", e)
        return record
    logger.critical("[EMERGENCY] stopped record written")
    return record


def read_emergency_stop() -> Optional[EmergencyStopRecord]:
    """The record, or None when the agent was not stopped by an emergency command."""
    try:
        text = _STOP.read()
        return _unrecorded_stop if text is None else EmergencyStopRecord.model_validate_json(text)
    except Exception as e:  # noqa: BLE001 - whatever it is, a stop may stand
        logger.error("[EMERGENCY] stopped record could not be read (%s); treating the agent as stopped", e)
        return EmergencyStopRecord(stopped_at=_unreadable_since(), reason=UNREADABLE_RECORD_REASON)


def _unreadable_since() -> datetime:
    """One moment for as long as it lasts: the file's own, or when this process first saw it."""
    global _first_unreadable
    try:
        return datetime.fromtimestamp(emergency_stop_path().stat().st_mtime, tz=timezone.utc)
    except OSError:
        _first_unreadable = _first_unreadable or datetime.now(timezone.utc)
        return _first_unreadable


def stop_standing() -> bool:
    """True while the record is in place. Asked at the moment of each gated act."""
    if _unrecorded_stop is not None:
        return True
    try:
        return _STOP.read() is not None
    except Exception:  # noqa: BLE001 - whatever it is, a stop may stand
        return True


def clear_emergency_stop() -> bool:
    """Remove the record. Called by the verified RESUME command and by nothing else. Raises when it still stands."""
    global _unrecorded_stop
    there = _STOP.clear()
    held_in_memory, _unrecorded_stop = _unrecorded_stop is not None, None
    if there:
        logger.critical("[EMERGENCY] stopped record removed")
    return there or held_in_memory


class CommandRecordUnreadable(Exception):
    """The last-accepted-command record exists and cannot be read: no command can be ordered against it."""


def _utc(instant: datetime) -> datetime:
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def last_accepted_command() -> Optional[EmergencyCommandRecord]:
    """The last accepted emergency command, or None when none was ever accepted. Raises when unreadable."""
    try:
        text = _COMMAND.read()
        if text is None:
            return _unrecorded_command
        recorded = EmergencyCommandRecord.model_validate_json(text)
    except Exception as e:
        logger.error("[EMERGENCY] last-command record could not be read (%s); refusing commands", e)
        raise CommandRecordUnreadable(str(e)) from e
    held = _unrecorded_command
    return held if held is not None and _utc(held.issued_at) > _utc(recorded.issued_at) else recorded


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
    try:
        _COMMAND.write(record.model_dump_json())
    except OSError as e:
        _unrecorded_command = record
        logger.critical("[EMERGENCY] last-command record could NOT be written (%s): held in this process only", e)
        return
    _unrecorded_command = None
