import logging
import os
import sys
import time
from datetime import timedelta
from logging.handlers import RotatingFileHandler

import pytest

from ciris_engine.logic.utils.incident_capture_handler import (
    MOST_INCIDENTS,
    IncidentCaptureHandler,
    _cleanup_old_incident_logs,
    add_incident_capture_handler,
)
from ciris_engine.schemas.services.graph.incident import IncidentSeverity, IncidentStatus

# Use centralized fixtures from conftest.py files


class TestIncidentCaptureHandler:
    def test_init_requires_time_service(self):
        with pytest.raises(RuntimeError, match="CRITICAL: TimeService is required"):
            IncidentCaptureHandler(time_service=None)

    def test_init_creates_files_and_symlink(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        timestamp = mock_time_service.now().strftime("%Y%m%d_%H%M%S")
        expected_log_file = log_dir / f"incidents_{timestamp}.log"
        latest_link = log_dir / "incidents_latest.log"

        assert expected_log_file.exists()
        assert latest_link.is_symlink()
        assert os.readlink(latest_link) == expected_log_file.name

        with open(expected_log_file, "r") as f:
            content = f.read()
            assert "Incident Log Started" in content
            assert "This file contains WARNING and ERROR messages" in content

        current_incident_log_path = log_dir / ".current_incident_log"
        assert current_incident_log_path.exists()
        with open(current_incident_log_path, "r") as f:
            assert f.read() == str(expected_log_file.absolute())

    def test_emit_ignores_lower_level_logs(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)
        log_file = handler.log_file

        initial_size = log_file.stat().st_size

        record = logging.LogRecord("test", logging.INFO, "test", 1, "info message", (), None)
        handler.emit(record)

        assert log_file.stat().st_size == initial_size

    def test_emit_captures_warning_and_error(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        warning_record = logging.LogRecord(
            "test.warning", logging.WARNING, "file.py", 10, "This is a warning", (), None
        )
        error_record = logging.LogRecord("test.error", logging.ERROR, "file.py", 20, "This is an error", (), None)

        handler.emit(warning_record)
        handler.emit(error_record)

        with open(handler.log_file, "r", encoding="utf-8") as f:
            content = f.read()
            assert "This is a warning" in content
            assert "This is an error" in content
            assert ("-" * 80) in content  # Separator for error

    def test_emit_captures_exception_traceback(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        try:
            raise ValueError("Test exception")
        except ValueError:
            exc_info = sys.exc_info()
            record = logging.LogRecord(
                "test.exc", logging.ERROR, "file.py", 30, "Error with exception", (), exc_info=exc_info
            )
            handler.emit(record)

        with open(handler.log_file, "r", encoding="utf-8") as f:
            content = f.read()
            assert "Error with exception" in content
            assert "Exception Traceback:" in content
            assert "ValueError: Test exception" in content

    def test_the_errors_of_this_run_are_kept_and_warnings_are_not(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)
        try:
            raise ValueError("no such row")
        except ValueError:
            error = logging.LogRecord(
                "a.part", logging.ERROR, "/x/file.py", 30, "it broke: %s", ("here",), sys.exc_info()
            )
        error.thought_id, error.correlation_id = "th_1", "c_1"
        handler.emit(logging.LogRecord("a.part", logging.WARNING, "/x/file.py", 10, "only a warning", (), None))
        handler.emit(error)
        handler.emit(logging.LogRecord("b.part", logging.CRITICAL, "/x/other.py", 7, "", (), None))

        worst, kept = handler.incidents(since=mock_time_service.now())
        assert (kept.severity, kept.urgency, kept.status) == (IncidentSeverity.HIGH, "HIGH", IncidentStatus.OPEN)
        assert (kept.description, kept.source_component) == ("it broke: here", "a.part"), "without the trace in it"
        assert (kept.exception_type, kept.filename, kept.line_number) == ("ValueError", "file.py", 30)
        assert "ValueError: no such row" in str(kept.stack_trace)
        assert (kept.thought_id, kept.correlation_id, kept.task_id) == ("th_1", "c_1", None)
        assert (worst.severity, worst.urgency) == (IncidentSeverity.CRITICAL, "IMMEDIATE")
        assert worst.description == "CRITICAL: b.part", "one that says nothing is named"
        assert handler.captured == 2
        assert handler.incidents(since=mock_time_service.now() + timedelta(seconds=1)) == []

    def test_a_fault_in_a_loop_fills_no_memory_and_a_key_in_it_is_hidden(self, log_dir, mock_time_service):
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)
        key = "sk-" + "proj-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0"
        for n in range(MOST_INCIDENTS + 20):
            handler.emit(
                logging.LogRecord("loop", logging.ERROR, "f.py", 1, f"{n} refused {key} " + "x" * 9000, (), None)
            )
        kept = handler.incidents(since=mock_time_service.now())
        assert (len(kept), handler.captured) == (MOST_INCIDENTS, MOST_INCIDENTS + 20)
        assert kept[0].description.startswith(f"{MOST_INCIDENTS + 19} refused"), "the newest are kept"
        assert all(key not in incident.description and len(incident.description) <= 4000 for incident in kept)


class TestHelperFunctions:

    @pytest.mark.xdist_group(name="incident_handler_injection")
    def test_add_incident_capture_handler_to_root(self, root_logger, log_dir, mock_time_service):
        num_initial_handlers = len(root_logger.handlers)
        handler = add_incident_capture_handler(log_dir=str(log_dir), time_service=mock_time_service)

        assert isinstance(handler, IncidentCaptureHandler)
        assert len(root_logger.handlers) == num_initial_handlers + 1
        assert handler in root_logger.handlers

    @pytest.mark.xdist_group(name="incident_handler_injection")
    def test_add_incident_capture_handler_to_specific_logger(self, specific_logger, log_dir, mock_time_service):
        # Assert the *delta* (exactly one handler added), not an absolute count.
        # "test_specific_logger" is a process-global logger; under pytest-xdist a
        # prior test on the same worker can leak handlers onto it (the teardown
        # strip in conftest is best-effort), so a brittle ``== 0`` precondition
        # flakes. This mirrors the already-robust sibling test_add..._to_root.
        num_initial_handlers = len(specific_logger.handlers)
        handler = add_incident_capture_handler(
            logger_instance=specific_logger, log_dir=str(log_dir), time_service=mock_time_service
        )

        assert len(specific_logger.handlers) == num_initial_handlers + 1
        assert handler in specific_logger.handlers


class TestCleanupOldIncidentLogs:
    """Tests for the _cleanup_old_incident_logs helper function."""

    def test_cleanup_removes_oldest_files(self, tmp_path):
        """Test that cleanup removes oldest incident log files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Create 5 incident log files with different modification times
        for i in range(5):
            log_file = log_dir / f"incidents_{i:02d}.log"
            log_file.write_text(f"content {i}")
            mtime = time.time() - (5 - i) * 100
            os.utime(log_file, (mtime, mtime))

        # Keep only 2 files
        _cleanup_old_incident_logs(log_dir, prefix="incidents_", keep_count=2)

        remaining = list(log_dir.glob("incidents_*.log*"))
        assert len(remaining) == 2

        # Verify the newest 2 are kept (03, 04)
        remaining_names = sorted(f.name for f in remaining)
        assert remaining_names == ["incidents_03.log", "incidents_04.log"]

    def test_cleanup_does_nothing_when_under_keep_count(self, tmp_path):
        """Test that cleanup does nothing when file count <= keep_count."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Create 2 incident log files
        for i in range(2):
            (log_dir / f"incidents_{i}.log").write_text(f"content {i}")

        _cleanup_old_incident_logs(log_dir, prefix="incidents_", keep_count=3)

        remaining = list(log_dir.glob("incidents_*.log*"))
        assert len(remaining) == 2

    def test_cleanup_handles_empty_directory(self, tmp_path):
        """Test that cleanup handles empty directory gracefully."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Should not raise
        _cleanup_old_incident_logs(log_dir, prefix="incidents_", keep_count=3)

    def test_cleanup_handles_nonexistent_directory(self, tmp_path):
        """Test that cleanup handles nonexistent directory gracefully."""
        log_dir = tmp_path / "nonexistent"

        # Should not raise
        _cleanup_old_incident_logs(log_dir, prefix="incidents_", keep_count=3)

    def test_cleanup_includes_rotation_backups(self, tmp_path):
        """Test that cleanup includes rotation backup files."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Create main incident log files and their backups
        for i in range(4):
            base = log_dir / f"incidents_{i}.log"
            base.write_text(f"content {i}")
            mtime = time.time() - (4 - i) * 100
            os.utime(base, (mtime, mtime))

            # Create backup files
            backup1 = log_dir / f"incidents_{i}.log.1"
            backup1.write_text(f"backup1 {i}")
            os.utime(backup1, (mtime - 1, mtime - 1))

            backup2 = log_dir / f"incidents_{i}.log.2"
            backup2.write_text(f"backup2 {i}")
            os.utime(backup2, (mtime - 2, mtime - 2))

        # Total: 12 files (4 main + 4 backup1 + 4 backup2)
        all_files = list(log_dir.glob("incidents_*.log*"))
        assert len(all_files) == 12

        # Keep only 3
        _cleanup_old_incident_logs(log_dir, prefix="incidents_", keep_count=3)

        remaining = list(log_dir.glob("incidents_*.log*"))
        assert len(remaining) == 3


class TestIncidentCaptureHandlerRotation:
    """Tests for RotatingFileHandler integration in IncidentCaptureHandler."""

    def test_handler_uses_rotating_file_handler(self, log_dir, mock_time_service):
        """Test that IncidentCaptureHandler uses RotatingFileHandler internally."""
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        # Check that internal rotating handler is configured
        assert hasattr(handler, "_rotating_handler")
        assert isinstance(handler._rotating_handler, RotatingFileHandler)

        # Verify rotation settings (2MB max, 20 backups — #935 raised
        # retention so multi-week soaks keep a reviewable incident trail)
        assert handler._rotating_handler.maxBytes == 2 * 1024 * 1024
        assert handler._rotating_handler.backupCount == IncidentCaptureHandler.INCIDENT_BACKUP_COUNT
        assert handler._rotating_handler.backupCount == 20

    def test_emit_uses_rotating_handler(self, log_dir, mock_time_service):
        """Test that emit delegates to the rotating handler."""
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        # Emit a warning record
        record = logging.LogRecord("test.rotation", logging.WARNING, "test.py", 10, "Test rotation message", (), None)
        handler.emit(record)

        # Verify the message was written
        with open(handler.log_file, "r", encoding="utf-8") as f:
            content = f.read()
            assert "Test rotation message" in content

    def test_cleanup_called_on_init(self, tmp_path, mock_time_service):
        """Test that cleanup is called during initialization."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Create more old incident log files than the startup sweep keeps
        # (INCIDENT_BACKUP_COUNT + 5 — must exceed the rotating set so a
        # restart does not delete the rotated trail, #935)
        keep_count = IncidentCaptureHandler.INCIDENT_BACKUP_COUNT + 5
        n_files = keep_count + 5
        for i in range(n_files):
            log_file = log_dir / f"incidents_{i:02d}.log"
            log_file.write_text(f"old content {i}")
            mtime = time.time() - (n_files - i) * 1000
            os.utime(log_file, (mtime, mtime))

        # Create handler - should trigger cleanup
        handler = IncidentCaptureHandler(log_dir=str(log_dir), time_service=mock_time_service)

        # Count incident log files (excluding symlinks and the new handler's file)
        all_incident_logs = list(log_dir.glob("incidents_*.log"))
        old_files = [f for f in all_incident_logs if f != handler.log_file and not f.is_symlink()]

        # Cleanup keeps at most keep_count files; the newest survivors remain
        assert len(old_files) <= keep_count
        assert len(old_files) < n_files
