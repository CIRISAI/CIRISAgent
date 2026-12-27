import itertools
import logging
import sys
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import List, Optional

from ciris_engine.protocols.services import TimeServiceProtocol

logger = logging.getLogger(__name__)


class KeysHiddenFormatter(logging.Formatter):
    """A log line without the keys in it, tracebacks included. People send us these files."""

    def format(self, record: logging.LogRecord) -> str:
        from ciris_engine.logic.secrets.in_chat import hide_keys, holds_key

        line = super().format(record)
        return hide_keys(line) if holds_key(line) else line


DEFAULT_LOG_FORMAT = "%(asctime)s.%(msecs)03d - %(name)s - %(levelname)s - %(message)s"
DEFAULT_LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _cleanup_old_logs(log_path: Path, prefix: str, keep_count: int = 5) -> None:
    """Remove old log files, keeping only the most recent ones.

    Args:
        log_path: Directory containing log files
        prefix: Filename prefix to match (e.g., 'ciris_agent_')
        keep_count: Number of recent log sessions to keep
    """
    try:
        # Find all log files with the prefix (including rotation backups)
        log_files = list(log_path.glob(f"{prefix}*.log*"))
        if len(log_files) <= keep_count:
            return

        # Sort by modification time (oldest first)
        log_files.sort(key=lambda f: f.stat().st_mtime)

        # Remove oldest files, keeping keep_count
        files_to_remove = log_files[:-keep_count]
        for log_file in files_to_remove:
            try:
                log_file.unlink()
            except Exception:
                pass  # Ignore errors deleting individual files
    except Exception:
        pass  # Cleanup is best-effort


#: A log file is kept this long at most. What people write to the agent can stand in its log.
LOG_TERM = timedelta(days=14)


def _begins(path: Path) -> Optional[datetime]:
    """When the oldest line of a log file was written, by the time that stands in front of it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as lines:
            for line in itertools.islice(lines, 50):
                try:
                    return datetime.strptime(line[:19], DEFAULT_LOG_DATE_FORMAT).astimezone(timezone.utc)
                except ValueError:
                    continue
    except OSError:
        return None
    return None


def let_old_logs_go(now: datetime) -> int:
    """Delete closed log files whose last line is older than ``LOG_TERM``, and begin a new file where the running one
    goes back further than that. Returns how many files are gone. Only files this process's own handlers write.
    """
    gone = 0
    for handler in _own_log_files():
        running = Path(handler.baseFilename)
        begins = _begins(running)
        if begins is not None and now - begins > LOG_TERM:
            handler.acquire()
            try:
                handler.doRollover()
            except OSError as e:  # Windows, while somebody else reads the file; the next hour tries again
                logger.warning("The running log file could not be closed yet: %s", type(e).__name__)
            finally:
                handler.release()
        prefix = "incidents_" if running.name.startswith("incidents_") else "ciris_agent_"
        for path in running.parent.glob(f"{prefix}*.log*"):
            try:
                if path.is_symlink() or path == running:
                    continue
                if now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) > LOG_TERM:
                    path.unlink()
                    gone += 1
            except OSError as e:
                logger.debug("A log file stays: %s", type(e).__name__)
    if gone:
        logger.info("%d log file(s) older than %d days deleted", gone, LOG_TERM.days)
    return gone


def _own_log_files() -> List[RotatingFileHandler]:
    """The rotating files behind the root logger: the agent's log, and the one of its incidents."""
    found: List[RotatingFileHandler] = []
    for handler in logging.getLogger().handlers:
        inner = handler if isinstance(handler, RotatingFileHandler) else getattr(handler, "_rotating_handler", None)
        if isinstance(inner, RotatingFileHandler):
            found.append(inner)
    return found


from ciris_engine.logic.utils.log_dedup import RepeatCollapsingFilter


def _log_install_line() -> None:
    """One line saying which install this is, so a shared log answers "which Python?".

    2026-11-27: a user's log showed agent 2.23.1 on Python 3.14 only through an
    attestation path, after he had upgraded a different Python's copy.
    """
    try:
        import platform
        from importlib import metadata

        from ciris_engine.constants import CIRIS_VERSION
        from ciris_engine.upgrade import console_python, upgrade_command

        def _dist(name: str) -> str:
            try:
                return metadata.version(name)
            # Unknown, not fatal.
            except Exception:  # noqa: BLE001
                return "?"

        logging.info(
            "[INSTALL] ciris-agent %s, ciris-server %s, ciris-client %s on Python %s at %s. Upgrade with: %s",
            CIRIS_VERSION,
            _dist("ciris-server"),
            _dist("ciris-client"),
            platform.python_version(),
            console_python(),
            upgrade_command(),
        )
    # Logging setup must never fail over this.
    except Exception:  # noqa: BLE001
        pass


def setup_basic_logging(
    level: int = logging.INFO,
    log_format: str = DEFAULT_LOG_FORMAT,
    date_format: str = DEFAULT_LOG_DATE_FORMAT,
    logger_instance: Optional[logging.Logger] = None,
    prefix: Optional[str] = None,
    log_to_file: bool = True,
    log_dir: Optional[str] = None,
    console_output: bool = False,
    enable_incident_capture: bool = True,
    time_service: Optional[TimeServiceProtocol] = None,
) -> None:
    """
    Sets up basic logging configuration with file output and optional console output.

    Args:
        level: The logging level (e.g., logging.INFO, logging.DEBUG)
        log_format: The format string for log messages
        date_format: The format string for timestamps in log messages
        logger_instance: An optional specific logger instance to configure
        prefix: An optional prefix to add to log messages
        log_to_file: Whether to also log to a file
        log_dir: Directory for log files
        console_output: Whether to also output to console (default: False for clean log-file-only operation)
        enable_dead_letter: Whether to enable dead letter queue for WARNING/ERROR messages
    """

    from ciris_engine.logic.config.env_utils import get_env_var

    # Use path resolution if no log_dir specified
    if log_dir is None:
        from ciris_engine.logic.utils.path_resolution import get_logs_dir

        log_dir = str(get_logs_dir())

    # Allow log directory override via environment variable (for parallel backend testing)
    env_log_dir = get_env_var("CIRIS_LOG_DIR")
    if env_log_dir:
        log_dir = env_log_dir

    env_level = get_env_var("LOG_LEVEL")
    if env_level:
        level_from_env = logging.getLevelName(env_level.upper())
        if isinstance(level_from_env, int):
            level = level_from_env

    if prefix:
        effective_log_format = f"{prefix} {log_format}"
    else:
        effective_log_format = log_format

    formatter = KeysHiddenFormatter(effective_log_format, datefmt=date_format)

    target_logger = logger_instance or logging.getLogger()

    target_logger.handlers = []

    if console_output:
        # Ensure stdout is UTF-8 before the handler captures a reference to it,
        # so status glyphs (✓, ⚠, …) don't crash a cp1252 Windows console.
        from ciris_engine.logic.utils import win_console

        win_console.setup()
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        # Collapse identical consecutive lines (see log_dedup). The first
        # occurrence always emits and the count is always reported, so this
        # removes repetition without removing information.
        console_handler.addFilter(RepeatCollapsingFilter())
        target_logger.addHandler(console_handler)

    if log_to_file:
        log_path = Path(log_dir)
        log_path.mkdir(parents=True, exist_ok=True)  # parents=True for subdirectories

        if not time_service:
            raise RuntimeError("CRITICAL: TimeService is required for logging setup")

        # Clean up old log files on startup (keep last 5 sessions)
        _cleanup_old_logs(log_path, prefix="ciris_agent_", keep_count=2)

        timestamp = time_service.now().strftime("%Y%m%d_%H%M%S")
        log_filename = log_path / f"ciris_agent_{timestamp}.log"

        # Use RotatingFileHandler: 5MB max, keep 3 backups (20MB total per session)
        file_handler = RotatingFileHandler(
            log_filename,
            maxBytes=5 * 1024 * 1024,  # 5MB
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        # Same collapsing on the file: latest.log is the artefact users send us,
        # and it is the one that most needs to be readable end to end.
        file_handler.addFilter(RepeatCollapsingFilter())
        target_logger.addHandler(file_handler)

        # Symlink where permitted, hardlink or a pointer file where not. On
        # Windows an unprivileged symlink raises WinError 1314, and this used to
        # swallow that -- so Windows users had no latest.log at all.
        from ciris_engine.logic.utils.latest_link import link_latest

        link_latest(log_path / "latest.log", log_filename)

        # Store the actual log filename for the telemetry endpoint
        actual_log_path = log_path / ".current_log"
        try:
            with open(actual_log_path, "w") as f:
                f.write(str(log_filename.absolute()))
        except Exception:
            pass

    target_logger.setLevel(level)
    target_logger.propagate = False

    # Add incident capture handler if enabled
    if enable_incident_capture:
        from ciris_engine.logic.utils.incident_capture_handler import add_incident_capture_handler

        # Note: Graph audit service will be set later if available
        # Cannot use async service lookup in sync function

        _incident_handler = add_incident_capture_handler(
            target_logger,
            log_dir=log_dir,
            time_service=time_service,
            graph_audit_service=None,  # Will be set later by runtime
        )

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)

    # #937 — install the substrate's Rust tracing subscriber at the moment
    # logging becomes real. Without it persist/edge events are discarded at
    # the source, which is why a 15-minute migration-phase block logged
    # nothing. Idempotent, never raises, and adds NO Python logging handler —
    # so substrate output cannot reach incidents_latest.log (#935).
    from ciris_engine.logic.utils.substrate_logging import install_substrate_tracing

    install_substrate_tracing(log_dir=log_dir if log_to_file else None)

    log_msg = f"Logging configured. Level: {logging.getLevelName(level)}"
    if log_to_file:
        log_msg += f", Log file: {log_filename}"
    if enable_incident_capture:
        log_msg += f", Incident capture: {log_dir}/incidents_latest.log"
    logging.info(log_msg)
    _log_install_line()
    # The stall watchdog is armed before this function runs, so its own "armed"
    # line reached no handler. It says it again now that there is a log.
    from ciris_engine.logic.utils.stall_watchdog import announce as announce_stall_watchdog

    announce_stall_watchdog()

    # Print to stdout regardless of console_output setting
    if log_to_file and not console_output:
        print("\n" + "=" * 80)
        print(f" LOGGING INITIALIZED - SEE DETAILED LOGS AT: {log_filename}")
        # Not necessarily a symlink: on Windows an unprivileged symlink is
        # refused, so this may be a hardlink or a pointer file.
        print(f" Latest: {log_path / 'latest.log'}")
        if enable_incident_capture:
            print(
                f"[WARN] Incident capture: {log_dir}/incidents_latest.log (WARNING/ERROR messages captured as incidents)"
            )
        print("=" * 80 + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    setup_basic_logging(level=logging.DEBUG)
    logger = logging.getLogger("logging_config_demo")
    logger.debug("Debug message")
    logger.info("Info message")
    logger = logging.getLogger("logging_config_demo")
    logger.debug("Debug message")
    logger.info("Info message")
