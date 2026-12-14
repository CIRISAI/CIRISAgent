"""
KMP iOS entrypoint for CIRIS.

This module starts the CIRIS runtime without Toga (which requires main thread signal handling).
For use with Kotlin Multiplatform where the UI is Compose-based.

Supports restart signaling:
- Swift writes .restart_signal file when app resumes and server is dead
- This module detects the signal and restarts the runtime
- Allows recovery from iOS background suspension without app restart

Entry point: python -m ciris_ios.kmp_main
"""

import os
import sys
import time
from pathlib import Path
from typing import Optional

# =============================================================================
# CONSTANTS
# =============================================================================

_MSG_IMPORTING_RUNTIME = "Importing runtime components"

# =============================================================================
# PHASE 1: EARLY INIT - Before any complex imports
# =============================================================================


def _early_log(msg: str):
    """Early logging before logging system is initialized."""
    timestamp = time.strftime("%H:%M:%S")
    print(f"[{timestamp}] [EARLY] {msg}", flush=True)


def _get_ciris_dir() -> Path:
    """Get the ciris directory, creating if needed."""
    ciris_dir = Path.home() / "Documents" / "ciris"
    ciris_dir.mkdir(parents=True, exist_ok=True)
    return ciris_dir


def _write_early_status(phase: str, status: str, error: Optional[str] = None):
    """Write early status for Swift to read."""
    import json

    status_file = _get_ciris_dir() / "runtime_status.json"
    data = {"phase": phase, "status": status, "timestamp": time.time(), "error": error}
    try:
        with open(status_file, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


_early_log("=== KMP MAIN STARTING ===")
_write_early_status("EARLY_INIT", "starting")

# =============================================================================
# PHASE 2: COMPATIBILITY SHIMS
# =============================================================================

_early_log("Phase 2: Loading compatibility shims...")
try:
    import ciris_ios.crypto_compat  # noqa: F401

    _early_log("  [OK] crypto_compat loaded")
except Exception as e:
    _early_log(f"  [FAIL] crypto_compat: {e}")
    _write_early_status("COMPAT_SHIMS", "failed", str(e))
    raise

# =============================================================================
# PHASE 3: IOS ENVIRONMENT SETUP
# =============================================================================

_early_log("Phase 3: Setting up iOS environment...")
try:
    from ciris_ios.ios_main import run_startup_checks, setup_ios_environment

    _early_log("  [OK] ios_main imports loaded")
except Exception as e:
    _early_log(f"  [FAIL] ios_main imports: {e}")
    _write_early_status("IOS_MAIN_IMPORT", "failed", str(e))
    raise

# =============================================================================
# PHASE 4: LOGGING SYSTEM
# =============================================================================

_early_log("Phase 4: Initializing logging system...")
try:
    from ciris_ios.ios_logger import get_log_dir, init_logging, log_phase, log_step, write_status_file

    _log = init_logging("kmp.main")
    _early_log("  [OK] Logging system initialized")
except Exception as e:
    _early_log(f"  [FAIL] Logging system: {e}")
    # Fall back to simple logging
    import logging

    def init_logging(name: str) -> logging.Logger:
        """Fallback init_logging when ios_logger fails to import."""
        fallback_logger = logging.getLogger(name)
        fallback_logger.setLevel(logging.DEBUG)
        if not fallback_logger.handlers:
            fallback_logger.addHandler(logging.StreamHandler(sys.stdout))
        return fallback_logger

    _log = init_logging("ciris.kmp.main")

    def log_phase(logger, phase, status="START", details=""):
        logger.info(f"PHASE: {phase} [{status}] {details}")

    def log_step(logger, step, status="...", details=""):
        logger.info(f"  [{status}] {step}: {details}")

    def write_status_file(status):
        _write_early_status(status.get("phase", "unknown"), status.get("status", "unknown"))

    def get_log_dir():
        return _get_ciris_dir() / "logs"


# =============================================================================
# SIGNAL FILE UTILITIES
# =============================================================================


def get_restart_signal_path() -> Path:
    """Get path to the restart signal file."""
    return _get_ciris_dir() / ".restart_signal"


def check_restart_signal() -> bool:
    """Check if restart signal file exists."""
    return get_restart_signal_path().exists()


def clear_restart_signal():
    """Clear the restart signal file."""
    signal_path = get_restart_signal_path()
    try:
        if signal_path.exists():
            signal_path.unlink()
            _log.info("Cleared restart signal file")
    except Exception as e:
        _log.warning(f"Could not clear restart signal: {e}")


def write_ready_signal():
    """Write a ready signal file to indicate server is up."""
    ready_path = _get_ciris_dir() / ".server_ready"
    try:
        ready_path.write_text(str(time.time()))
        _log.info(f"Wrote server ready signal: {ready_path}")
    except Exception as e:
        _log.warning(f"Could not write ready signal: {e}")


def clear_ready_signal():
    """Clear the ready signal file."""
    ready_path = _get_ciris_dir() / ".server_ready"
    try:
        if ready_path.exists():
            ready_path.unlink()
    except Exception:
        pass


# =============================================================================
# WATCHDOG THREAD
# =============================================================================

# Global state for watchdog coordination
_restart_requested = False
_event_loop = None
_runtime_ref = None  # Reference to CIRISRuntime for graceful shutdown
_watchdog_log = None


def watchdog_thread_func():
    """
    Background thread that monitors for restart signal file.

    This runs OUTSIDE of asyncio so it can detect the signal even when
    the event loop is frozen/stuck after iOS suspension.
    """
    global _restart_requested, _event_loop, _watchdog_log

    if _watchdog_log is None:
        _watchdog_log = init_logging("kmp.watchdog")

    _watchdog_log.info("Watchdog thread started")
    _watchdog_log.info(f"  Signal file: {get_restart_signal_path()}")

    check_count = 0
    while True:
        time.sleep(1.0)
        check_count += 1

        # Log heartbeat every 30 seconds
        if check_count % 30 == 0:
            _watchdog_log.debug(f"Watchdog heartbeat (checks: {check_count})")

        if check_restart_signal():
            _watchdog_log.warning("!!! RESTART SIGNAL DETECTED !!!")
            clear_restart_signal()
            _restart_requested = True

            # Graceful shutdown: shut down the runtime (releases port) THEN stop the loop
            if _event_loop is not None:
                try:
                    _watchdog_log.info("Scheduling graceful runtime shutdown...")

                    async def _graceful_shutdown():
                        """Shut down the server and release the port, then stop the loop."""
                        global _runtime_ref
                        try:
                            if _runtime_ref is not None:
                                _watchdog_log.info("Shutting down runtime (releasing port 8080)...")
                                await _runtime_ref.shutdown()
                                _runtime_ref = None
                                _watchdog_log.info("Runtime shutdown complete, port released")
                        except Exception as ex:
                            _watchdog_log.error(f"Runtime shutdown error: {ex}")
                        finally:
                            _event_loop.stop()
                            _watchdog_log.info("Event loop stopped")

                    import asyncio

                    asyncio.run_coroutine_threadsafe(_graceful_shutdown(), _event_loop)
                    _watchdog_log.info("Graceful shutdown scheduled on event loop")
                except Exception as e:
                    _watchdog_log.error(f"Could not schedule shutdown: {e}, forcing loop.stop()")
                    try:
                        _event_loop.call_soon_threadsafe(_event_loop.stop)
                    except Exception:
                        pass

            # Exit watchdog - will be restarted with new runtime
            break

    _watchdog_log.info("Watchdog thread exiting")


# ---------------------------------------------------------------------------
# Memory pressure: iOS asked for memory back
# ---------------------------------------------------------------------------
#
# Swift has no direct call into Python here (PythonInit.runModule only), so it
# speaks the same way the restart path does: a signal file, watched by a plain
# thread. The release runs on that thread on purpose -- an iOS memory warning
# is exactly when the event loop may be suspended -- and the running resource
# monitor is told afterwards. Started before the run-without-AI branch so a
# node-only install answers the OS too.


def get_memory_pressure_signal_path() -> Path:
    return _get_ciris_dir() / ".memory_pressure"


def _memory_pressure_thread_func():
    from ciris_engine.logic.utils.memory_release import release_memory

    log = init_logging("kmp.memory")
    path = get_memory_pressure_signal_path()
    log.info(f"Memory pressure watcher started (signal: {path})")
    while True:
        time.sleep(1.0)
        if not path.exists():
            continue
        try:
            path.unlink()
        except OSError:
            pass
        try:
            result = release_memory(trigger="host:ios_memory_warning")
            log.warning(
                f"iOS memory warning: rss {result.rss_before_mb} -> {result.rss_after_mb} MB, "
                f"reclaimed {result.reclaimed_mb} MB via {result.platform_call} in {result.duration_ms} ms"
            )
            loop, runtime = _event_loop, _runtime_ref
            if loop is not None and runtime is not None and not loop.is_closed():
                monitor = getattr(runtime, "resource_monitor_service", None) or getattr(
                    getattr(runtime, "service_initializer", None), "resource_monitor_service", None
                )
                if monitor is not None:
                    loop.call_soon_threadsafe(monitor.record_release, result)
        except Exception as e:
            log.error(f"Memory release failed: {e}")


def start_memory_pressure_thread():
    import threading

    thread = threading.Thread(target=_memory_pressure_thread_func, name="ciris-mem-pressure", daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# Sleep and wake: the app has been in the background past the callback grace
# ---------------------------------------------------------------------------
#
# The Swift shell (NodeLifecycle.swift) puts the node to sleep 30 s after the
# app goes to the background and wakes it when the app is in use again. It
# speaks the way the memory-pressure signal does, with files, because both
# calls block and neither may run on the event loop: one request file per
# call, handled in order by one plain thread and answered. All of it is
# ciris_engine.logic.utils.node_lifecycle; this only starts the thread.
# Started before the run-without-AI branch: a node-only install sleeps too.


def start_node_lifecycle_thread():
    try:
        from ciris_engine.logic.utils.node_lifecycle import start_host_request_thread
    except ImportError as e:
        # A bundle whose engine predates the module: the shell's requests go unanswered and it carries on.
        _log.warning(f"Node sleep/wake unavailable ({type(e).__name__}: {e}); the node stays awake in the background")
        return None
    return start_host_request_thread(_get_ciris_dir(), "host:ios")


def start_watchdog_thread():
    """Start the watchdog thread as a daemon."""
    import threading

    thread = threading.Thread(target=watchdog_thread_func, daemon=True, name="KMPWatchdog")
    thread.start()
    _log.info(f"Started watchdog thread: {thread.name}")
    return thread


# =============================================================================
# RUNTIME MANAGEMENT
# =============================================================================


async def start_mobile_runtime_with_watchdog():
    """
    Start runtime with a watchdog that checks for restart signals.

    This wraps the normal runtime with periodic checks for the restart signal file.
    When detected, raises RestartRequested to trigger a clean restart.
    """
    import asyncio

    runtime_log = init_logging("kmp.runtime")
    log_phase(runtime_log, "RUNTIME_INIT", "START")

    write_status_file({"phase": "RUNTIME_INIT", "status": "importing"})

    # Import runtime components
    log_step(runtime_log, _MSG_IMPORTING_RUNTIME, "...")
    try:
        from ciris_engine.logic.adapters.api.config import APIAdapterConfig
        from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
        from ciris_engine.logic.utils.path_resolution import get_ciris_home, get_data_dir
        from ciris_engine.schemas.config.essential import DatabaseConfig, EssentialConfig, SecurityConfig
        from ciris_engine.schemas.runtime.adapter_management import AdapterConfig

        log_step(runtime_log, _MSG_IMPORTING_RUNTIME, "OK")
    except Exception as e:
        log_step(runtime_log, _MSG_IMPORTING_RUNTIME, "FAIL", str(e))
        write_status_file({"phase": "RUNTIME_INIT", "status": "failed", "error": str(e)})
        raise

    # Clear any pending restart signal from previous run
    clear_restart_signal()

    # Get paths
    log_step(runtime_log, "Resolving paths", "...")
    ciris_home = get_ciris_home()
    data_dir = get_data_dir()
    runtime_log.info(f"  CIRIS_HOME: {ciris_home}")
    runtime_log.info(f"  DATA_DIR: {data_dir}")
    # Ensure all required directories exist (fresh install has empty container)
    for d in [data_dir, ciris_home / ".ciris_keys", ciris_home / "logs"]:
        d.mkdir(parents=True, exist_ok=True)
    log_step(runtime_log, "Resolving paths", "OK")

    # Create configs
    log_step(runtime_log, "Creating configuration", "...")
    security_config = SecurityConfig(
        secrets_key_path=ciris_home / ".ciris_keys",
    )
    db_config = DatabaseConfig(
        main_db=data_dir / "ciris_engine.db",
        secrets_db=data_dir / "secrets.db",
        audit_db=data_dir / "ciris_audit.db",
    )
    app_config = EssentialConfig(
        security=security_config,
        database=db_config,
        template_directory=ciris_home / "ciris_templates",
    )

    # The API adapter listens on loopback unless CIRIS_API_HOST (environment or the home's .env) says
    # otherwise, as on Android. Its identity stays `api_127.0.0.1_8080` wherever it listens: stored rows name
    # that string (APIAdapterConfig.identity_host).
    from ciris_engine.logic.adapters.api.config import IOS_API_IDENTITY_HOST, phone_api_config

    api_config = phone_api_config(IOS_API_IDENTITY_HOST, port=8080)

    adapter_configs = {"api": AdapterConfig(adapter_type="api", enabled=True, settings=api_config.model_dump())}
    startup_channel_id = api_config.get_home_channel_id()
    log_step(runtime_log, "Creating configuration", "OK")

    # Create runtime
    log_step(runtime_log, "Creating CIRISRuntime", "...")
    runtime = CIRISRuntime(
        adapter_types=["api"],
        essential_config=app_config,
        startup_channel_id=startup_channel_id,
        adapter_configs=adapter_configs,
        interactive=False,
        host=api_config.host,
        port=8080,
    )
    log_step(runtime_log, "Creating CIRISRuntime", "OK")

    # Store references for external watchdog thread
    global _event_loop, _runtime_ref
    _event_loop = asyncio.get_running_loop()
    _runtime_ref = runtime
    runtime_log.info(f"Event loop captured: {_event_loop}")

    # Initialize
    log_phase(runtime_log, "RUNTIME_INIT", "END", "Configuration complete")
    log_phase(runtime_log, "SERVICE_INIT", "START")
    write_status_file({"phase": "SERVICE_INIT", "status": "initializing"})

    try:
        await runtime.initialize()
        log_phase(runtime_log, "SERVICE_INIT", "OK", "All services initialized")
    except Exception as e:
        log_phase(runtime_log, "SERVICE_INIT", "FAIL", str(e))
        write_status_file({"phase": "SERVICE_INIT", "status": "failed", "error": str(e)})
        raise

    # Write ready signal
    write_ready_signal()
    write_status_file({"phase": "RUNNING", "status": "healthy", "port": 8080})

    log_phase(runtime_log, "SERVER", "START", f"API server starting on {api_config.host}:8080")

    try:
        await runtime.run()
    except Exception as e:
        runtime_log.error(f"Runtime error: {e}", exc_info=True)
        write_status_file({"phase": "RUNNING", "status": "error", "error": str(e)})
        raise
    finally:
        log_phase(runtime_log, "SHUTDOWN", "START")
        clear_ready_signal()
        _event_loop = None
        _runtime_ref = None
        try:
            await runtime.shutdown()
        except Exception as e:
            runtime_log.warning(f"Shutdown error (may already be shut down by watchdog): {e}")
        log_phase(runtime_log, "SHUTDOWN", "OK", "Runtime shutdown complete")
        write_status_file({"phase": "STOPPED", "status": "shutdown"})


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================


def _init_environment() -> bool:
    """Initialize iOS environment. Returns True on success."""
    log_phase(_log, "ENVIRONMENT", "START")
    try:
        setup_ios_environment()
        log_phase(_log, "ENVIRONMENT", "OK")
        return True
    except Exception as e:
        log_phase(_log, "ENVIRONMENT", "FAIL", str(e))
        write_status_file({"phase": "ENVIRONMENT", "status": "failed", "error": str(e)})
        return False


def _run_checks() -> bool:
    """Run startup checks. Returns True on success."""
    log_phase(_log, "STARTUP_CHECKS", "START")
    write_status_file({"phase": "STARTUP_CHECKS", "status": "running"})

    if not run_startup_checks():
        log_phase(_log, "STARTUP_CHECKS", "FAIL", "See startup_status.json for details")
        write_status_file({"phase": "STARTUP_CHECKS", "status": "failed"})
        _log.error("Startup checks failed - runtime will not start")
        return False

    log_phase(_log, "STARTUP_CHECKS", "OK")
    return True


def _reset_shutdown_service() -> None:
    """Reset global shutdown service for new event loop."""
    try:
        from ciris_engine.logic.utils.shutdown_manager import reset_global_shutdown_service

        reset_global_shutdown_service()
        _log.info("Reset global shutdown service for new event loop")
    except Exception as e:
        _log.warning(f"Could not reset shutdown service: {e}")


def _run_runtime_iteration(restart_count: int) -> tuple[bool, bool]:
    """Run one runtime iteration. Returns (should_continue, clean_exit)."""
    import asyncio

    global _restart_requested

    _restart_requested = False
    _reset_shutdown_service()

    _log.info(f"Starting runtime iteration {restart_count + 1}")
    start_watchdog_thread()

    write_status_file({"phase": "RUNTIME", "status": "starting", "restart_count": restart_count})
    asyncio.run(start_mobile_runtime_with_watchdog())

    if _restart_requested:
        _log.warning(f"Restart requested by watchdog (count: {restart_count + 1})")
        write_status_file({"phase": "RESTARTING", "status": "watchdog_triggered", "restart_count": restart_count + 1})

        # Clear CIRIS_CONFIGURED so is_first_run() re-checks the .env file.
        # On iOS the process isn't killed (unlike Android), so env vars persist.
        # If .env was deleted (e.g. rerunSetupWizard), first_run must detect that.
        if "CIRIS_CONFIGURED" in os.environ:
            del os.environ["CIRIS_CONFIGURED"]
            _log.info("Cleared CIRIS_CONFIGURED from environ for fresh first-run check")

        time.sleep(1.0)
        return True, False  # continue, not clean exit

    _log.info("Runtime exited normally")
    return False, True  # don't continue, clean exit


def _handle_runtime_error(e: Exception, restart_count: int) -> tuple[bool, int]:
    """Handle runtime exception and determine if restart is needed.

    Returns:
        Tuple of (should_restart, new_restart_count)
    """
    _log.error(f"Server error: {e}", exc_info=True)
    write_status_file({"phase": "ERROR", "status": "exception", "error": str(e)})

    if _restart_requested or check_restart_signal():
        new_count = restart_count + 1
        clear_restart_signal()
        # Clear CIRIS_CONFIGURED for fresh first-run check (iOS doesn't kill process)
        os.environ.pop("CIRIS_CONFIGURED", None)
        _log.warning(f"Restart signal found after error, restarting... (count: {new_count})")
        time.sleep(1.0)
        return True, new_count
    return False, restart_count


def _node_only_chosen_this_session() -> bool:
    """True when the owner chose "run without AI" during this session: stop restarting the runtime.

    The wizard records the choice and stops :8080, and the node serves from the
    next APP LAUNCH (main() checks the flag before this loop). It cannot start
    in this process: the parked runtime's Edge still holds :4242 here
    (CIRISAgent#1152), so restarting the runtime failed every time with
    "Edge transport ports are held" (client five-platform iOS leg, runs
    45832940789 and 46225725643). Stop instead, and say what to do.
    """
    from ciris_engine import node_only

    if node_only.node_only_config() is None:
        return False
    _log.warning(
        "Run without AI was chosen in this session: not restarting the agent runtime. "
        "Close and reopen the app; the node then serves on :4243 (CIRISAgent#1152)."
    )
    write_status_file({"phase": "STOPPED", "status": "node_only_relaunch_required"})
    return True


def _run_main_loop(max_restarts: int) -> int:
    """Run the main restart loop. Returns final restart count."""
    restart_count = 0

    while restart_count < max_restarts:
        if restart_count > 0 and _node_only_chosen_this_session():
            break
        try:
            should_continue, clean_exit = _run_runtime_iteration(restart_count)
            if clean_exit:
                break
            if should_continue:
                restart_count += 1
                continue
        except KeyboardInterrupt:
            _log.info("Server stopped by user (KeyboardInterrupt)")
            break
        except Exception as e:
            should_restart, restart_count = _handle_runtime_error(e, restart_count)
            if should_restart:
                continue
            raise

    return restart_count


def main():
    """Main entrypoint for KMP iOS app - runs checks and starts runtime with restart support."""
    log_phase(_log, "KMP_MAIN", "START", "CIRIS iOS KMP Runtime")
    _log.info("UI: Compose (Kotlin Multiplatform)")
    _log.info("Restart signaling: ENABLED")
    _log.info(f"Log directory: {get_log_dir()}")

    write_status_file({"phase": "STARTUP", "status": "environment_setup"})

    if not _init_environment():
        return

    if not _run_checks():
        return

    # "Run without AI" (CIRISAgent#1149): the owner chose a node with no brain.
    # The node serves in this thread on the wizard's home and key alias; the
    # restart loop, the runtime and the API adapter are never started. The
    # client talks to the node on :4243.
    from ciris_engine import node_only

    start_memory_pressure_thread()
    start_node_lifecycle_thread()

    _node_only = node_only.node_only_config()
    if _node_only is not None:
        _log.info("Run without AI: starting ciris-server node only (no runtime)")
        write_status_file({"phase": "STARTUP", "status": "node_only"})
        node_only.run_headless(_node_only)

    max_restarts = 10
    restart_count = _run_main_loop(max_restarts)

    if restart_count >= max_restarts:
        _log.error(f"Max restarts ({max_restarts}) reached, giving up")
        write_status_file({"phase": "STOPPED", "status": "max_restarts_reached", "restart_count": restart_count})

    log_phase(_log, "KMP_MAIN", "END")


if __name__ == "__main__":
    main()
