"""
Shutdown Service for CIRIS Trinity Architecture.

Manages graceful shutdown coordination across the system.
This replaces the shutdown_manager.py utility with a proper service.
"""

import asyncio
import logging
import threading
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ciris_engine.logic.services.base_infrastructure_service import BaseInfrastructureService
from ciris_engine.protocols.services import ShutdownServiceProtocol
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.core import ServiceCapabilities
from ciris_engine.schemas.services.metadata import ServiceMetadata

logger = logging.getLogger(__name__)

#: How long an armed emergency stop waits for its route to say the answer went
#: out before it starts on its own.
EMERGENCY_RESPONSE_GRACE_SECONDS = 2.0

#: The whole emergency stop is bounded by the runtime's own steps (processor,
#: adapters, services, node and edge release: ~85 s at worst). Past this an
#: OWNED process kills itself; an embedded one is never exited or signalled.
EMERGENCY_STOP_OVERRUN_SECONDS = 90.0


class ShutdownService(BaseInfrastructureService, ShutdownServiceProtocol):
    """Service for coordinating graceful shutdown."""

    def __init__(self) -> None:
        """Initialize the shutdown service."""
        # Initialize base class without time_service (we ARE a critical infrastructure service)
        super().__init__(service_name="ShutdownService", version="1.0.0")

        # Shutdown-specific attributes
        self._shutdown_requested = False
        self._shutdown_reason: Optional[str] = None
        self._shutdown_handlers: List[Callable[[], None]] = []
        self._async_shutdown_handlers: List[Callable[[], Awaitable[None]]] = []
        self._lock = Lock()
        self._shutdown_event: Optional[asyncio.Event] = None
        #: The loop `_shutdown_event` is bound to. An asyncio.Event binds to the loop
        #: that first awaits it; awaiting it from a later loop (an in-process runtime
        #: RESTART -- mobile resume, CIRISAgent#1122) raises `RuntimeError: ... is
        #: bound to a different event loop`, and the restarted runtime never comes
        #: back. So the event is re-created whenever the running loop is not the one
        #: it was made for, carrying the requested-state over.
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._emergency_mode = False
        self._emergency_initiated_at: Optional[datetime] = None
        self._emergency_started = False
        self._emergency_reason: Optional[str] = None
        self._emergency_timeout_seconds = 5
        self._emergency_hold = False
        self._emergency_stopped_by: Optional[str] = None
        self._emergency_overrun_seconds = EMERGENCY_STOP_OVERRUN_SECONDS
        self._emergency_loop: Optional[asyncio.AbstractEventLoop] = None
        self._emergency_timer: Optional[asyncio.TimerHandle] = None
        self._emergency_task: Optional[asyncio.Task[None]] = None
        self._emergency_watchdog: Optional[threading.Timer] = None

        # v1.4.3 metric tracking
        self._shutdown_requests_total = 0
        self._shutdown_graceful_total = 0
        self._shutdown_emergency_total = 0

    async def start(self) -> None:
        """Start the service."""
        await super().start()
        try:
            self._event_for_current_loop()
        except RuntimeError:
            # Not in async context yet
            pass

    def _event_for_current_loop(self) -> asyncio.Event:
        """Return `_shutdown_event`, re-made if it belongs to another loop (#1122).

        A fresh event is created when there is none or when the running loop is
        not the one the existing event was made for; a pending shutdown request
        is carried over by setting it immediately. Must be called from a running
        loop (raises RuntimeError otherwise, like `asyncio.get_running_loop`).
        """
        loop = asyncio.get_running_loop()
        if self._shutdown_event is None or self._event_loop is not loop:
            if self._shutdown_event is not None and self._event_loop is not None:
                logger.info(
                    "ShutdownService: shutdown event re-created for a new event loop "
                    "(in-process runtime restart) -- pending request carried over: %s",
                    self._shutdown_requested,
                )
            self._shutdown_event = asyncio.Event()
            self._event_loop = loop
            if self._shutdown_requested:
                self._shutdown_event.set()
        return self._shutdown_event

    async def stop(self) -> None:
        """Stop the service."""
        await super().stop()

    # Required abstract methods from BaseService

    def get_service_type(self) -> ServiceType:
        """Get the service type enum value."""
        return ServiceType.SHUTDOWN

    def _get_actions(self) -> List[str]:
        """Get list of actions this service provides."""
        return [
            "request_shutdown",
            "register_shutdown_handler",
            "is_shutdown_requested",
            "get_shutdown_reason",
            "emergency_shutdown",
        ]

    def _check_dependencies(self) -> bool:
        """Check if all required dependencies are available."""
        # ShutdownService has no dependencies
        return True

    def get_capabilities(self) -> ServiceCapabilities:
        """Get service capabilities with custom metadata."""
        # Get metadata from parent's _get_metadata()
        service_metadata = self._get_metadata()

        # Set infrastructure-specific fields
        if service_metadata:
            service_metadata.category = "infrastructure"
            service_metadata.critical = True
            service_metadata.description = "Coordinates graceful system shutdown"

        return ServiceCapabilities(
            service_name=self.service_name,
            actions=self._get_actions(),
            version=self._version,
            dependencies=list(self._dependencies),
            metadata=service_metadata,
        )

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect shutdown-specific metrics."""
        metrics = super()._collect_custom_metrics()

        with self._lock:
            handler_count = len(self._shutdown_handlers) + len(self._async_shutdown_handlers)

        metrics.update(
            {
                "shutdown_requested": float(self._shutdown_requested),
                "registered_handlers": float(handler_count),
                "emergency_mode": float(self._emergency_mode),
            }
        )

        return metrics

    async def get_metrics(self) -> Dict[str, float]:
        """
        Get all shutdown service metrics including base, custom, and v1.4.3 specific.
        """
        # Get all base + custom metrics
        metrics = self._collect_metrics()

        with self._lock:
            shutdown_requests_total = float(self._shutdown_requests_total)
            shutdown_graceful_total = float(self._shutdown_graceful_total)
            shutdown_emergency_total = float(self._shutdown_emergency_total)

        # Calculate uptime from base service
        shutdown_uptime_seconds = self._calculate_uptime()

        # Add v1.4.3 specific metrics
        metrics.update(
            {
                "shutdown_requests_total": shutdown_requests_total,
                "shutdown_graceful_total": shutdown_graceful_total,
                "shutdown_emergency_total": shutdown_emergency_total,
                "shutdown_uptime_seconds": shutdown_uptime_seconds,
            }
        )

        return metrics

    async def request_shutdown(self, reason: str) -> None:
        """
        Request system shutdown (async version).

        Args:
            reason: Human-readable reason for shutdown
        """
        # Call the sync version but ensure it's properly awaitable
        self._request_shutdown_sync(reason)
        # No need to return anything - this method is async void

    def _request_shutdown_sync(self, reason: str) -> None:
        """
        Request system shutdown (sync version).

        Args:
            reason: Human-readable reason for shutdown
        """
        with self._lock:
            if self._shutdown_requested:
                logger.debug(f"Shutdown already requested, ignoring duplicate: {reason}")
                return

            self._shutdown_requested = True
            self._shutdown_reason = reason
            self._shutdown_requests_total += 1
            self._shutdown_graceful_total += 1

        logger.critical(f"SYSTEM SHUTDOWN REQUESTED: {reason}")

        # Set event if available
        if self._shutdown_event:
            self._shutdown_event.set()

        # Execute sync handlers
        self._execute_sync_handlers()

    def register_shutdown_handler(self, handler: Callable[[], None]) -> None:
        """
        Register a shutdown handler.

        Args:
            handler: Function to call during shutdown
        """
        with self._lock:
            self._shutdown_handlers.append(handler)
            logger.debug(f"Registered shutdown handler: {handler.__name__}")

    def _register_async_shutdown_handler(self, handler: Callable[[], Awaitable[None]]) -> None:
        """
        Register an async shutdown handler (internal method).

        Args:
            handler: Async function to call during shutdown
        """
        with self._lock:
            self._async_shutdown_handlers.append(handler)
            logger.debug(f"Registered async shutdown handler: {handler.__name__}")

    def is_shutdown_requested(self) -> bool:
        """Check if shutdown has been requested."""
        return self._shutdown_requested

    def is_force_shutdown(self) -> bool:
        """Check if this is a forced/emergency shutdown."""
        with self._lock:
            return self._emergency_mode

    async def _wait_for_shutdown(self) -> None:
        """Wait for shutdown signal (async) - internal method."""
        await self._event_for_current_loop().wait()

    def get_shutdown_reason(self) -> Optional[str]:
        """Get the reason for shutdown."""
        return self._shutdown_reason

    def _execute_sync_handlers(self) -> None:
        """Execute all registered synchronous shutdown handlers."""
        with self._lock:
            handlers = self._shutdown_handlers.copy()

        for handler in handlers:
            try:
                handler()
                logger.debug(f"Executed shutdown handler: {handler.__name__}")
            except Exception as e:
                logger.error(f"Error in shutdown handler {handler.__name__}: {e}")

    async def _execute_async_handlers(self) -> None:
        """Execute all registered asynchronous shutdown handlers - internal method."""
        with self._lock:
            handlers = self._async_shutdown_handlers.copy()

        for handler in handlers:
            try:
                if asyncio.iscoroutinefunction(handler):
                    await handler()
                else:
                    handler()
                logger.debug(f"Executed async shutdown handler: {handler.__name__}")
            except Exception as e:
                logger.error(f"Error in async shutdown handler {handler.__name__}: {e}")

    def wait_for_shutdown(self) -> None:
        """Wait for shutdown to be requested (blocking)."""
        import time

        while not self._shutdown_requested:
            time.sleep(0.1)

    async def wait_for_shutdown_async(self) -> None:
        """Wait for shutdown to be requested (async)."""
        await self._wait_for_shutdown()

    def arm_emergency_stop(
        self,
        reason: str,
        timeout_seconds: int = 5,
        grace_seconds: float = EMERGENCY_RESPONSE_GRACE_SECONDS,
        hold: bool = False,
        stopped_by: Optional[str] = None,
    ) -> datetime:
        """Accept an emergency stop and start it after `grace_seconds`, or sooner on `release_emergency_stop()`.

        A route arms the stop once the command is verified, answers its caller,
        and releases the stop when the answer has gone out. The timer is the
        guarantee: if the request is cancelled or the answer is never sent, the
        stop still starts. A second command while one is armed or running
        changes nothing and gets the first one's time back.

        `hold=True` is the OWNER'S stop (a verified emergency command, signed
        by `stopped_by`): the stopped record is written before this returns
        (also when a non-hold stop is already in hand), everything that acts
        or speaks is held, and the agent STAYS UP so the owner's resume has a
        listener. The process is not exited in any layout. `hold=False` stops
        the runtime for good and leaves no record: a forced shutdown, or a
        host replacing its own runtime (`/v1/system/local-shutdown`).

        Must be called on the event loop. Returns when the stop was first accepted.
        """
        accepted_at = datetime.now(timezone.utc)
        if hold:
            from ciris_engine.logic.utils import emergency_stop

            standing = emergency_stop.read_emergency_stop()
            if standing is not None and self._emergency_initiated_at is None:
                logger.critical("EMERGENCY STOP already stands; repeat command changes nothing")
                return standing.stopped_at
            if standing is None:
                # The record goes to disk HERE, before the caller is answered and whatever else is armed: a
                # crash after the answer, or a non-hold stop already in hand (a host replacing its runtime),
                # must not lose the owner's stop. Every gate reads the record from this moment.
                emergency_stop.record_emergency_stop(reason, stopped_by, accepted_at)
        with self._lock:
            if self._emergency_initiated_at is not None:
                logger.critical("EMERGENCY STOP already in hand; repeat command changes nothing")
                return self._emergency_initiated_at
            self._emergency_initiated_at = accepted_at
            self._emergency_reason = reason
            self._emergency_timeout_seconds = timeout_seconds
            self._emergency_hold = hold
            self._emergency_stopped_by = stopped_by
            initiated_at = self._emergency_initiated_at
        logger.critical(f"EMERGENCY STOP ACCEPTED: {reason}")
        self._emergency_loop = asyncio.get_running_loop()
        self._emergency_timer = self._emergency_loop.call_later(max(0.0, grace_seconds), self.release_emergency_stop)
        return initiated_at

    def release_emergency_stop(self) -> None:
        """Start the armed stop now. A no-op when nothing is armed or the stop already started."""
        with self._lock:
            if self._emergency_initiated_at is None or self._emergency_started:
                return
            self._emergency_started = True
        if self._emergency_timer is not None:
            self._emergency_timer.cancel()
        loop = self._emergency_loop or asyncio.get_running_loop()
        # Held on the service: the stop belongs to no request and is not lost with one.
        self._emergency_task = loop.create_task(self._run_emergency_stop(), name="EmergencyStop")
        self._emergency_watchdog = threading.Timer(self._emergency_overrun_seconds, self._emergency_overrun)
        self._emergency_watchdog.daemon = True
        self._emergency_watchdog.start()

    def emergency_stop_initiated_at(self) -> Optional[datetime]:
        """When the emergency stop in hand was accepted, or None."""
        with self._lock:
            return self._emergency_initiated_at

    async def emergency_shutdown(self, reason: str, timeout_seconds: int = 5) -> None:
        """Stop the runtime now, for good, and return. It never exits the process and never raises SystemExit.

        No negotiation: the cognitive SHUTDOWN state is not entered and the
        agent is not asked. The runtime leaves its loop on the shutdown request
        and, seeing `is_force_shutdown()`, stops the processor, adapters and
        services under a bound each. What happens to the process afterwards is
        `emergency_stop.process_is_owned()`'s answer: an owned process exits the
        way it does after any shutdown; an embedded one is left to its host.

        This is not the owner's stop: it writes no record and holds nothing
        across a restart. The owner's stop is `arm_emergency_stop(hold=True)`.
        """
        self.arm_emergency_stop(reason, timeout_seconds, grace_seconds=0.0)
        self.release_emergency_stop()

    async def _run_emergency_stop(self) -> None:
        from ciris_engine.logic.utils import emergency_stop
        from ciris_engine.logic.utils.shutdown_manager import _get_shutdown_service

        reason = self._emergency_reason or "emergency stop"
        if self._emergency_hold:
            await self._hold_for_owner_stop(reason)
            return
        owned = emergency_stop.process_is_owned()
        logger.critical(f"EMERGENCY SHUTDOWN: {reason} (process {'owned' if owned else 'embedded: left to its host'})")

        # The runtime loop watches the process-wide service, which is not this
        # instance: mark both, so the loop leaves and takes the emergency path.
        process_wide = _get_shutdown_service()
        for service in (self,) if process_wide is self else (self, process_wide):
            service._set_emergency_flags(reason)
            if service._shutdown_event:
                service._shutdown_event.set()
        try:
            for service in (self,) if process_wide is self else (self, process_wide):
                await service._execute_handlers_with_timeout(self._emergency_timeout_seconds)
        finally:
            # Disarm: this instance may outlive the runtime it stopped (an embedded host starts another), and an
            # armed instant left behind would answer every later stop "already in hand" and start none. The
            # watchdog is left running: in an owned process it is what ends a stop that overran.
            with self._lock:
                self._emergency_initiated_at = None
                self._emergency_started = False

    async def _hold_for_owner_stop(self, reason: str) -> None:
        """The owner's stop: record first, then hold. Nothing is shut down and nothing is exited."""
        from ciris_engine.logic.utils import emergency_stop

        logger.critical(f"EMERGENCY STOP BY OWNER: {reason}: the agent is held; its API keeps answering for the resume")
        try:
            # First, before anything can hang: every gate reads this record.
            emergency_stop.record_emergency_stop(reason, self._emergency_stopped_by, self._emergency_initiated_at)
            for hook in emergency_stop.hold_hooks():
                try:
                    await asyncio.wait_for(hook(), timeout=self._emergency_timeout_seconds)
                except Exception as e:  # noqa: BLE001 -- the record already holds every gate
                    logger.critical(f"EMERGENCY: a hold step did not finish ({type(e).__name__}: {e}); the record holds")
        finally:
            # The stop is in force by its record. Disarm, so a stop after a later resume runs again.
            if self._emergency_watchdog is not None:
                self._emergency_watchdog.cancel()
            with self._lock:
                self._emergency_initiated_at = None
                self._emergency_started = False

    def _emergency_overrun(self) -> None:
        """The stop overran its bound (runs on a timer thread, so a blocked loop cannot hold it)."""
        from ciris_engine.logic.utils import emergency_stop

        if not emergency_stop.process_is_owned():
            logger.critical(
                "Emergency stop overran %.0fs in an embedded process: nothing is exited or signalled; "
                "the stopped record is in place and the host decides what happens to its process",
                self._emergency_overrun_seconds,
            )
            return
        import os
        import signal

        pid = os.getpid()
        logger.critical(f"Emergency stop overran {self._emergency_overrun_seconds:.0f}s: killing our own process {pid}")
        self._send_kill_signal(pid, signal)

    def _set_emergency_flags(self, reason: str) -> None:
        """Set emergency shutdown flags and update metrics."""
        with self._lock:
            self._shutdown_requested = True
            self._shutdown_reason = f"EMERGENCY: {reason}"
            self._emergency_mode = True
            self._shutdown_requests_total += 1
            self._shutdown_emergency_total += 1

    async def _execute_handlers_with_timeout(self, timeout_seconds: int) -> None:
        """Run the handlers; the async ones get half the timeout and are then left behind."""
        try:
            # Sync handlers run on the loop (they set loop-bound events) and must be quick.
            self._execute_sync_handlers()
        except Exception as e:
            logger.error(f"Error during emergency shutdown: {e}")
        # Not wait_for: it waits for the cancelled handler to finish, and a stuck one never does.
        task = asyncio.ensure_future(self._execute_async_handlers())
        _, pending = await asyncio.wait({task}, timeout=timeout_seconds / 2)
        if pending:
            logger.warning("Emergency shutdown handlers timed out")
            task.cancel()

    def _send_kill_signal(self, pid: int, signal: Any) -> None:
        """Send kill signal to process with platform-specific handling."""
        try:
            self._try_primary_signal(pid, signal)
        except (OSError, AttributeError) as e:
            logger.error(f"Failed to force kill process: {e}")
            self._try_fallback_signal(pid, signal)

    def _try_primary_signal(self, pid: int, signal: Any) -> None:
        """Try to send primary kill signal (SIGKILL or SIGTERM)."""
        import os

        # Use platform-specific signals
        # SIGKILL doesn't exist on Windows - use SIGTERM or sys.exit
        if hasattr(signal, "SIGKILL"):
            # NOSONAR: Safe - only sending signal to our own process (os.getpid())
            os.kill(pid, signal.SIGKILL)  # NOSONAR python:S4828
        elif hasattr(signal, "SIGTERM"):
            # NOSONAR: Safe - only sending signal to our own process (os.getpid())
            os.kill(pid, signal.SIGTERM)  # NOSONAR python:S4828
        else:
            # Windows fallback - just exit
            import sys

            sys.exit(1)

    def _try_fallback_signal(self, pid: int, signal: Any) -> None:
        """Try fallback kill signal if primary fails."""
        import os

        try:
            if hasattr(signal, "SIGTERM"):
                # NOSONAR: Safe - only sending signal to our own process (os.getpid())
                os.kill(pid, signal.SIGTERM)  # NOSONAR python:S4828
            else:
                # Windows fallback
                import sys

                sys.exit(1)
        except (OSError, AttributeError):
            # Last resort
            import sys

            sys.exit(1)
