"""
BusManager - Orchestrates all message buses
"""

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol

if TYPE_CHECKING:
    from ciris_engine.logic.services.governance.consent import ConsentService
    from ciris_engine.protocols.services.infrastructure.resource_monitor import ResourceMonitorServiceProtocol
from ciris_engine.schemas.types import JSONDict

from .base_bus import BaseBus
from .communication_bus import CommunicationBus
from .llm_bus import LLMBus
from .memory_bus import MemoryBus
from .runtime_control_bus import RuntimeControlBus
from .tool_bus import ToolBus
from .wise_bus import WiseBus

logger = logging.getLogger(__name__)


class BusManager:
    """
    Central manager for all message buses.

    Manages 6 buses for services with multiple providers.
    Single-instance services are accessed directly, not through buses.

    Handlers access buses through this manager:
    - bus_manager.communication.send_message(...)
    - bus_manager.memory.memorize(...)
    - etc.
    """

    def __init__(
        self,
        service_registry: ServiceRegistry,
        time_service: TimeServiceProtocol,
        telemetry_service: Optional[Any] = None,
        audit_service: Optional[Any] = None,
        resource_monitor: Optional["ResourceMonitorServiceProtocol"] = None,
    ):
        self.service_registry = service_registry
        self.time_service = time_service
        self.telemetry_service = telemetry_service
        self.audit_service = audit_service
        # Not a bus: set by ServiceInitializer once the service exists. Every observer reaches the bus manager late, so
        # through it each message, whichever adapter it came by, begins its writer's 14 days anew.
        self.consent_service: Optional["ConsentService"] = None
        # The runtime's resource monitor. The LLM bus records each completed
        # call's tokens into it, and observers late-bind it from here for
        # admission control (SHED), so every adapter reaches the same monitor.
        self.resource_monitor = resource_monitor

        logger.debug(f"BusManager.__init__ called with audit_service={audit_service}")
        logger.debug(f"audit_service type: {type(audit_service)}")
        logger.debug(f"audit_service is None: {audit_service is None}")

        # Initialize all buses with proper dependencies
        self.communication = CommunicationBus(service_registry, time_service, telemetry_service)
        self.memory = MemoryBus(service_registry, time_service, audit_service, telemetry_service)
        self.tool = ToolBus(service_registry, time_service, telemetry_service)
        self.wise = WiseBus(service_registry, time_service, telemetry_service)
        self.runtime_control = RuntimeControlBus(service_registry, time_service, telemetry_service)
        # LLM bus already has telemetry service for resource tracking.
        # When CIRIS_LLM_REPLICAS>1, default to LEAST_LOADED so the bus uses
        # each replica's semaphore headroom to distribute load (pure
        # LATENCY_BASED doesn't know about in-flight capacity).
        import os as _os

        from ciris_engine.logic.buses.llm_bus import DistributionStrategy as _Strategy

        try:
            _replicas = max(1, int(_os.environ.get("CIRIS_LLM_REPLICAS", "1")))
        except (TypeError, ValueError):
            _replicas = 1
        _strategy_env = _os.environ.get("CIRIS_LLM_DISTRIBUTION_STRATEGY", "").strip().lower()
        if _strategy_env:
            try:
                _strategy = _Strategy(_strategy_env)
            except ValueError:
                _strategy = _Strategy.LATENCY_BASED
        elif _replicas > 1:
            _strategy = _Strategy.LEAST_LOADED
        else:
            _strategy = _Strategy.LATENCY_BASED
        self.llm = LLMBus(
            service_registry,
            time_service,
            telemetry_service,
            distribution_strategy=_strategy,
            resource_monitor=resource_monitor,
        )

        # Store all buses for lifecycle management
        self._buses: Dict[str, BaseBus[Any]] = {
            "communication": self.communication,
            "memory": self.memory,
            "tool": self.tool,
            "wise": self.wise,
            "llm": self.llm,
            "runtime_control": self.runtime_control,
        }

        logger.info("BusManager initialized with all message buses")

    async def start(self) -> None:
        """Start all message buses"""
        logger.info("Starting all message buses...")
        for name, bus in self._buses.items():
            try:
                await bus.start()
                logger.info(f"Started {name} bus")
            except Exception as e:
                logger.error(f"Failed to start {name} bus: {e}", exc_info=True)
                # Continue starting other buses
        logger.info("All message buses started")

    async def stop(self) -> None:
        """Stop all message buses"""
        import asyncio

        logger.info("Stopping all message buses...")
        for name, bus in self._buses.items():
            try:
                # Add timeout protection to prevent hanging
                await asyncio.wait_for(bus.stop(), timeout=5.0)
                logger.info(f"Stopped {name} bus")
            except asyncio.TimeoutError:
                logger.error(f"Timeout stopping {name} bus after 5 seconds")
            except Exception as e:
                logger.error(f"Failed to stop {name} bus: {e}", exc_info=True)
                # Continue stopping other buses
        logger.info("All message buses stopped")

    def get_stats(self) -> JSONDict:
        """Get statistics from all buses"""
        stats = {}
        for name, bus in self._buses.items():
            stats[name] = bus.get_stats()
        return cast(JSONDict, stats)

    def get_total_queue_size(self) -> int:
        """Get total messages queued across all buses"""
        return sum(bus.get_queue_size() for bus in self._buses.values())

    def health_check(self) -> Dict[str, bool]:
        """Check health of all buses"""
        health = {}
        for name, bus in self._buses.items():
            # A bus is healthy if it's running and queue isn't full
            is_running = getattr(bus, "_running", False)
            queue_healthy = bus.get_queue_size() < bus.max_queue_size * 0.9
            health[name] = is_running and queue_healthy
        return health
