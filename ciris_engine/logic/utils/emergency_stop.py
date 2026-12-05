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

THE STOPPED RECORD. A host that still has its process would start the runtime
again on the next foreground, and the emergency stop would last seconds. So an
embedded stop writes `<CIRIS_HOME>/emergency_stop.json`, and
`CIRISRuntime.initialize()` refuses to start while it is there. The record is
removed only by `clear_emergency_stop()`: a deliberate act of the host on its
owner's instruction, never something the runtime does for itself. A record that
exists but cannot be read still means stopped.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ciris_engine.schemas.services.shutdown import EmergencyStopRecord

logger = logging.getLogger(__name__)

EMERGENCY_STOP_FILENAME = "emergency_stop.json"
UNREADABLE_RECORD_REASON = "emergency stop record present but unreadable"

_process_owned = False


class EmergencyStopped(RuntimeError):
    """The runtime may not start: an emergency command stopped this agent."""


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


def emergency_stop_path() -> Path:
    from ciris_engine.logic.utils.path_resolution import get_ciris_home

    return get_ciris_home() / EMERGENCY_STOP_FILENAME


def record_emergency_stop(reason: str) -> EmergencyStopRecord:
    """Write the stopped record (replace in one step, so a reader never sees half of it)."""
    record = EmergencyStopRecord(stopped_at=datetime.now(timezone.utc), reason=reason)
    path = emergency_stop_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(record.model_dump_json(), encoding="utf-8")
    os.replace(tmp, path)
    logger.critical("[EMERGENCY] stopped record written: %s", path)
    return record


def read_emergency_stop() -> Optional[EmergencyStopRecord]:
    """The record, or None when the agent was not stopped by an emergency command."""
    path = emergency_stop_path()
    if not path.exists():
        return None
    try:
        return EmergencyStopRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("[EMERGENCY] stopped record at %s could not be read (%s); treating the agent as stopped", path, e)
        return EmergencyStopRecord(
            stopped_at=datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc), reason=UNREADABLE_RECORD_REASON
        )


def clear_emergency_stop() -> bool:
    """Remove the record so the runtime may start again. The host calls this for its owner; the runtime never does."""
    path = emergency_stop_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    logger.critical("[EMERGENCY] stopped record removed: %s", path)
    return True


def refuse_start_if_emergency_stopped() -> None:
    """Raise `EmergencyStopped` while the record is in place."""
    record = read_emergency_stop()
    if record is None:
        return
    raise EmergencyStopped(
        f"This agent was stopped by an emergency command at {record.stopped_at.isoformat()} and stays stopped "
        f"until its owner clears {emergency_stop_path()} (clear_emergency_stop())."
    )
