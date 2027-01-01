"""What goes wrong in this run: each warning and error in a log of its own, and the errors in memory as incidents.

The incidents are what the telemetry page counts and the incident service looks for patterns in. They were rows of the
store until 3.1.6, one for each error, and nobody could read them (#1511). The log has everything, of earlier runs too.
"""

import logging
import traceback
import uuid
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Deque, List, Optional

from ciris_engine.protocols.services import TimeServiceProtocol
from ciris_engine.schemas.services.graph.incident import IncidentNode, IncidentSeverity, IncidentStatus
from ciris_engine.schemas.services.graph_core import GraphScope, NodeType


def _cleanup_old_incident_logs(log_path: Path, prefix: str, keep_count: int = 3) -> None:
    """Remove old incident log files, keeping only the most recent ones."""
    try:
        log_files = list(log_path.glob(f"{prefix}*.log*"))
        if len(log_files) <= keep_count:
            return
        log_files.sort(key=lambda f: f.stat().st_mtime)
        for log_file in log_files[:-keep_count]:
            try:
                log_file.unlink()
            except Exception:
                pass
    except Exception:
        pass


#: How many incidents are kept, and how much of the text of one. A fault in a loop must not fill the memory.
MOST_INCIDENTS = 500
_MOST_TEXT = 4000

#: The handler of this process, for whoever asks what went wrong.
_current: Optional["IncidentCaptureHandler"] = None


def recent_incidents(since: datetime) -> List[IncidentNode]:
    """The errors of this run from ``since`` on, the newest first. None where nothing captures them (a tool, a test)."""
    return _current.incidents(since) if _current is not None else []


def incidents_so_far() -> int:
    """How many errors this run has had, those no longer kept among them."""
    return _current.captured if _current is not None else 0


class IncidentCaptureHandler(logging.Handler):
    """Writes each WARNING and worse to a log of its own, and keeps the errors of this run as incidents."""

    # Rotated backups kept per session (see rotation-handler comment in
    # __init__ for the disk-ceiling math).
    INCIDENT_BACKUP_COUNT = 20

    def __init__(
        self,
        log_dir: str = "logs",
        filename_prefix: str = "incidents",
        time_service: Optional[TimeServiceProtocol] = None,
    ) -> None:
        super().__init__()
        if not time_service:
            raise RuntimeError("CRITICAL: TimeService is required for IncidentCaptureHandler")
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)  # parents=True for subdirectories
        self._time_service = time_service

        self._incidents: Deque[IncidentNode] = deque(maxlen=MOST_INCIDENTS)
        self.captured = 0

        # Clean up old incident logs on startup. keep_count must exceed the
        # rotating set (1 active + INCIDENT_BACKUP_COUNT backups) or a restart
        # deletes the trail the rotation just preserved (#935).
        _cleanup_old_incident_logs(self.log_dir, prefix=filename_prefix, keep_count=self.INCIDENT_BACKUP_COUNT + 5)

        # Create incident log file with timestamp
        timestamp = self._time_service.now().strftime("%Y%m%d_%H%M%S")
        self.log_file = self.log_dir / f"{filename_prefix}_{timestamp}.log"

        # Create symlink to latest dead letter log
        self.latest_link = self.log_dir / f"{filename_prefix}_latest.log"
        self._create_symlink()

        # Store the actual incident log filename for the telemetry endpoint
        actual_incident_path = self.log_dir / ".current_incident_log"
        try:
            with open(actual_incident_path, "w") as f:
                f.write(str(self.log_file.absolute()))
        except Exception:
            pass

        # Set level to WARNING so we only capture WARNING and above
        self.setLevel(logging.WARNING)

        # Use a detailed format for dead letter messages
        from ciris_engine.logic.utils.logging_config import KeysHiddenFormatter

        formatter = KeysHiddenFormatter(
            "%(asctime)s.%(msecs)03d - %(levelname)-8s - %(name)s - %(filename)s:%(lineno)d - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self.setFormatter(formatter)

        # Create rotating file handler: 2MB per file, 20 backups.
        # Disk ceiling: (1 active + 20 backups) x 2MB = 42MB per session, and
        # the startup sweep above caps cross-session leftovers at
        # INCIDENT_BACKUP_COUNT + 5 files (~50MB worst case). Sized so a
        # multi-week soak leaves a reviewable incident trail — backupCount=2
        # retained only 2.5-5 HOURS on 7-week production runs (#935).
        self._rotating_handler = RotatingFileHandler(
            self.log_file,
            maxBytes=2 * 1024 * 1024,  # 2MB
            backupCount=self.INCIDENT_BACKUP_COUNT,
            encoding="utf-8",
        )
        self._rotating_handler.setFormatter(formatter)

        # Write header to the file
        with open(self.log_file, "w") as f:
            f.write(f"=== Incident Log Started at {self._time_service.now_iso()} ===\n")
            f.write("=== This file contains WARNING and ERROR messages captured as incidents ===\n\n")

    def _create_symlink(self) -> None:
        """Point incidents_latest.log at the current incident log.

        Symlink where permitted, hardlink or a pointer file where not. This
        previously symlinked unconditionally and swallowed the failure, so on
        Windows -- where an unprivileged symlink raises WinError 1314 -- the file
        our runbook tells everyone to read first did not exist.
        """
        from ciris_engine.logic.utils.latest_link import link_latest

        kind = link_latest(self.latest_link, self.log_file)
        if kind == "failed":
            logging.warning("Could not create incidents_latest.log by any mechanism")

    def emit(self, record: logging.LogRecord) -> None:
        """Write the record to the incidents log, and keep it as an incident when it is an error."""
        try:
            # Only process WARNING and above
            if record.levelno < logging.WARNING:
                return

            # The node's own tracing (ciris_node.*, ciris-server's python_logging
            # sink) belongs in latest.log, never the incidents log (#935): its
            # edge/replication WARNs would flood it.
            if record.name == "ciris_node" or record.name.startswith("ciris_node."):
                return

            said = record.getMessage()
            # Add extra context for errors with exception info
            if record.levelno >= logging.ERROR and record.exc_info:
                # Create a modified message with traceback
                tb = "".join(traceback.format_exception(*record.exc_info))
                record.msg = f"{said}\nException Traceback:\n{tb}"
                record.args = ()

            # Use rotating handler for file output (handles rotation automatically)
            self._rotating_handler.emit(record)

            if record.levelno >= logging.ERROR:
                # A line between errors, without formatting
                try:
                    with open(self.log_file, "a", encoding="utf-8") as f:
                        f.write("-" * 80 + "\n")
                except Exception:
                    pass
                self._incidents.append(self._incident(record, said))
                self.captured += 1

        except Exception:
            # Failsafe - if we can't capture incident, don't crash
            self.handleError(record)

    def _incident(self, record: logging.LogRecord, said: str) -> IncidentNode:
        from ciris_engine.logic.secrets.in_chat import hide_keys

        now = self._time_service.now()
        critical = record.levelno >= logging.CRITICAL
        error = record.exc_info[0] if record.exc_info else None
        trace = hide_keys("".join(traceback.format_exception(*record.exc_info))) if record.exc_info and error else None
        said = hide_keys(said).strip()[:_MOST_TEXT]

        def about(name: str) -> Optional[str]:
            value = getattr(record, name, None)
            return str(value) if value else None

        return IncidentNode(
            id=f"incident_{uuid.uuid4()}",
            type=NodeType.AUDIT_ENTRY,
            scope=GraphScope.LOCAL,
            attributes={},
            incident_type=record.levelname,
            severity=IncidentSeverity.CRITICAL if critical else IncidentSeverity.HIGH,
            status=IncidentStatus.OPEN,
            description=said or f"{record.levelname}: {record.name}",
            source_component=record.name,
            detected_at=now,
            urgency="IMMEDIATE" if critical else "HIGH",
            correlation_id=about("correlation_id"),
            task_id=about("task_id"),
            thought_id=about("thought_id"),
            handler_name=about("handler_name"),
            exception_type=error.__name__ if error else None,
            stack_trace=trace[-_MOST_TEXT:] if trace else None,
            filename=record.filename,
            line_number=record.lineno,
            function_name=record.funcName,
            updated_by="incident_capture_handler",
            updated_at=now,
        )

    def incidents(self, since: datetime) -> List[IncidentNode]:
        self.acquire()  # another thread may be at an error right now
        try:
            kept = list(self._incidents)
        finally:
            self.release()
        return [incident for incident in reversed(kept) if incident.detected_at >= since]


def add_incident_capture_handler(
    logger_instance: Optional[logging.Logger] = None,
    log_dir: str = "logs",
    filename_prefix: str = "incidents",
    time_service: Optional[TimeServiceProtocol] = None,
) -> IncidentCaptureHandler:
    """
    Add an incident capture handler to the specified logger or root logger.

    Args:
        logger_instance: The logger to add the handler to (None for root logger)
        log_dir: Directory for incident log files
        filename_prefix: Prefix for incident log filenames
        time_service: Time service for timestamps

    Returns:
        The created IncidentCaptureHandler instance
    """
    if not time_service:
        raise RuntimeError("CRITICAL: TimeService is required for add_incident_capture_handler")
    handler = IncidentCaptureHandler(
        log_dir=log_dir,
        filename_prefix=filename_prefix,
        time_service=time_service,
    )
    global _current
    _current = handler

    target_logger = logger_instance or logging.getLogger()
    target_logger.addHandler(handler)

    # Log that we've initialized the incident capture
    logger = logging.getLogger(__name__)
    logger.info(f"Incident capture handler initialized: {handler.log_file}")

    return handler
