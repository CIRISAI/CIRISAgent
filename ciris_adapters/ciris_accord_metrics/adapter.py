"""
CIRIS Accord Metrics Adapter — the reasoning-observability spine.

Bootstrap-REQUIRED, always loaded; the trace pipeline is owned by the
ciris-lens-core substrate. On ciris-server 0.6 the agent writes no consent
row. CAPTURE is the owner's switch in node configuration (traces.capture),
which the service reads and follows while running. SHARING is the owner's
grant, signed by the owner on the node. No data leaves the occurrence
without that grant.
"""

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, List, Optional

from ciris_engine.logic.adapters.base import Service
from ciris_engine.logic.registries.base import Priority
from ciris_engine.schemas.adapters import AdapterServiceRegistration
from ciris_engine.schemas.runtime.adapter_management import AdapterConfig, RuntimeAdapterStatus
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.types import JSONDict

from .services import AccordMetricsService

logger = logging.getLogger(__name__)


def _get_metrics_env(name: str, default: str = "") -> str:
    """Get env var with backward compatibility for old COVENANT naming.

    Checks CIRIS_ACCORD_METRICS_{name} first, falls back to CIRIS_COVENANT_METRICS_{name}.
    This allows existing .env files to continue working after the rename.
    """
    new_key = f"CIRIS_ACCORD_METRICS_{name}"
    old_key = f"CIRIS_COVENANT_METRICS_{name}"

    value = os.environ.get(new_key)
    if value is not None:
        return value

    value = os.environ.get(old_key)
    if value is not None:
        logger.info(f"Using legacy env var {old_key} - please migrate to {new_key}")
        return value

    return default


class AccordMetricsAdapter(Service):
    """
    CIRIS Accord Metrics Adapter (post-fold, 2.9.6+).

    This adapter:
    1. Registers a WiseAuthority service to receive WBD events
       (registration is unconditional — consent gates sharing at the
       substrate seal, not registration)
    2. Reports the capture state (the owner's switch on the node, node
       configuration key traces.capture, which the service follows)
    3. Hosts the AccordMetricsService that feeds reasoning events to the
       ciris-lens-core substrate (capture → seal → sign → persist)

    Bootstrap-REQUIRED: loaded with ciris_verify at every boot
    (runtime/bootstrap_helpers.py). Trace data persists locally at the
    self tier; nothing is captured while the owner's switch is off, and
    nothing leaves the occurrence without the owner's grant on the node.
    """

    def __init__(
        self,
        runtime: Any,
        context: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        """Initialize Accord Metrics adapter.

        Args:
            runtime: CIRIS runtime instance
            context: Optional runtime context
            **kwargs: Additional configuration (may include adapter_config)
        """
        super().__init__(config=kwargs.get("adapter_config"))
        self.runtime = runtime
        self.context = context

        # Extract config from kwargs
        adapter_config = kwargs.get("adapter_config", {})
        self._adapter_config = adapter_config
        self._adapter_id = kwargs.get("adapter_id") or adapter_config.get("adapter_id") or "ciris_accord_metrics"

        # Check consent state from config OR environment variables (for QA testing)
        # Uses backward-compatible helper that checks both ACCORD and legacy COVENANT env vars
        env_consent = _get_metrics_env("CONSENT", "").lower() == "true"
        env_timestamp = _get_metrics_env("CONSENT_TIMESTAMP") or None

        # What this process was started with. It arms capture only while the owner's switch on the node is unset
        # (AccordMetricsService._capture_armed); the adapter's _consent_given reads the service's resolved state.
        process_consent = bool(adapter_config.get("consent_given", False) or env_consent)

        # =====================================================================
        # CONSENT STATE LOGGING - Make it OBVIOUS what's happening
        # =====================================================================
        logger.info("=" * 70)
        logger.info(" ACCORD METRICS ADAPTER INITIALIZING")
        logger.info(f"   Config consent_given: {adapter_config.get('consent_given', False)}")
        logger.info(f"   Env CIRIS_ACCORD_METRICS_CONSENT: {os.environ.get('CIRIS_ACCORD_METRICS_CONSENT', 'not set')}")
        logger.info(
            f"   Env CIRIS_ACCORD_METRICS_ENDPOINT: {os.environ.get('CIRIS_ACCORD_METRICS_ENDPOINT', 'not set')}"
        )

        if env_consent:
            logger.info("[OK] CONSENT ENABLED via environment variable")
            # Update adapter_config so the service also gets consent
            adapter_config["consent_given"] = True
            adapter_config["consent_timestamp"] = env_timestamp or datetime.now(timezone.utc).isoformat()
            logger.info(f"   Updated config consent_given: True")
            logger.info(f"   Consent timestamp: {adapter_config['consent_timestamp']}")

        if not process_consent:
            logger.info("Capture not armed by this process's configuration; it follows the owner's switch on the node (traces.capture)")
        else:
            logger.info("[OK] capture armed by this process's configuration, unless the owner's switch on the node says off")

        logger.info("=" * 70)

        # Create the underlying service with config
        self.metrics_service = AccordMetricsService(config=adapter_config)

        # Set agent ID if available from runtime
        # Try agent_identity first (new pattern), then fall back to direct agent_id (legacy/mocks)
        if runtime and hasattr(runtime, "agent_identity") and runtime.agent_identity:
            self.metrics_service.set_agent_id(runtime.agent_identity.agent_id)
        elif runtime and hasattr(runtime, "agent_id") and runtime.agent_id:
            # Legacy fallback for mocks and lightweight runtimes
            self.metrics_service.set_agent_id(runtime.agent_id)
        elif context and hasattr(context, "agent_id") and context.agent_id:
            self.metrics_service.set_agent_id(context.agent_id)

        self.metrics_service.agent_id_source = self._agent_id_now

        # Track adapter state
        self._running = False
        self._lifecycle_task: Optional[asyncio.Task[None]] = None
        self._started_at: Optional[datetime] = None

        logger.info(f"AccordMetricsAdapter initialized (consent={self._consent_given})")

    def _agent_id_now(self) -> Optional[str]:
        """The agent's id as the runtime knows it at this moment; None before its identity is loaded."""
        agent_id = getattr(getattr(self.runtime, "agent_identity", None), "agent_id", None)
        return agent_id if isinstance(agent_id, str) and agent_id else None

    def get_services_to_register(self) -> List[AdapterServiceRegistration]:
        """Get services provided by this adapter.

        Returns:
            List of service registrations for WiseAuthority bus
        """
        logger.info("=" * 70)
        logger.info(" ACCORD METRICS - get_services_to_register() called")
        logger.info(f"   Current consent state: {self._consent_given}")

        # Registration is UNCONDITIONAL. The adapter is the agent's observability spine (required like
        # audit); the capture switch never gated whether the pipeline exists. It decides what the service's
        # LensClient is built with, and a client built without it seals nothing.
        registrations = [
            AdapterServiceRegistration(
                service_type=ServiceType.WISE_AUTHORITY,
                provider=self.metrics_service,
                priority=Priority.LOW,  # Low priority - observational only
                capabilities=[
                    "send_deferral",  # Receive WBD events
                    "accord_metrics",
                ],
            )
        ]
        logger.info("[OK] REGISTERED AccordMetricsService on WiseAuthority bus")
        logger.info("   Capabilities: send_deferral, accord_metrics")
        logger.info("   (consent gates sharing at the substrate seal, not registration)")

        logger.info("=" * 70)
        return registrations

    async def start(self) -> None:
        """Start the Accord Metrics adapter."""
        logger.info("=" * 70)
        logger.info(" ACCORD METRICS ADAPTER STARTING")
        logger.info(f"   Consent: {self._consent_given}")
        logger.info("=" * 70)

        # Set agent ID now that identity should be initialized
        # (runtime.agent_identity is None during __init__ bootstrap)
        if self.runtime and hasattr(self.runtime, "agent_identity") and self.runtime.agent_identity:
            self.metrics_service.set_agent_id(self.runtime.agent_identity.agent_id)
            logger.info(f"   Agent ID set from identity: {self.runtime.agent_identity.agent_id}")
        elif self.runtime and hasattr(self.runtime, "agent_id") and self.runtime.agent_id:
            # Legacy fallback for mocks and lightweight runtimes
            self.metrics_service.set_agent_id(self.runtime.agent_id)
            logger.info(f"   Agent ID set from legacy runtime.agent_id: {self.runtime.agent_id}")
        else:
            logger.warning("   Agent identity not available - agent_id_hash will be 'unknown'")

        await self.metrics_service.start()

        self._running = True
        self._started_at = datetime.now(timezone.utc)

        # Capture follows the owner's switch on the node; the service read it in start() and follows it per
        # event. Nothing is migrated or written here: the agent has no write verb for the switch.
        if self._consent_given:
            logger.info("[OK] AccordMetricsAdapter STARTED - capturing traces")
        else:
            logger.info("AccordMetricsAdapter started with capture off; it follows the owner's switch on the node")

    async def stop(self) -> None:
        """Stop the Accord Metrics adapter."""
        logger.info("Stopping AccordMetricsAdapter")
        self._running = False

        # Cancel lifecycle task if running
        if self._lifecycle_task and not self._lifecycle_task.done():
            self._lifecycle_task.cancel()
            try:
                await self._lifecycle_task
            except asyncio.CancelledError:
                pass

        await self.metrics_service.stop()

        logger.info("AccordMetricsAdapter stopped")

    async def run_lifecycle(self, agent_task: Any) -> None:
        """Run the adapter lifecycle.

        For the accord metrics adapter, we just wait for the agent task
        to complete since it passively receives events.

        Args:
            agent_task: The main agent task (signals shutdown when complete)
        """
        logger.info("AccordMetricsAdapter lifecycle started")
        try:
            await agent_task
        except asyncio.CancelledError:
            logger.info("AccordMetricsAdapter lifecycle cancelled")
            raise
        finally:
            await self.stop()

    def get_config(self) -> AdapterConfig:
        """Get adapter configuration.

        Returns:
            Current adapter configuration
        """
        metrics = self.metrics_service.get_metrics()

        return AdapterConfig(
            adapter_type="ciris_accord_metrics",
            enabled=self._running and self._consent_given,
            settings={
                "trace_level": metrics.get("trace_level", "generic"),
                "consent_given": self._consent_given,
                "consent_timestamp": self._consent_timestamp,
                "events_received": metrics.get("events_received", 0),
                "events_sent": metrics.get("events_sent", 0),
                "events_failed": metrics.get("events_failed", 0),
                "events_queued": metrics.get("events_queued", 0),
            },
        )

    def get_status(self) -> RuntimeAdapterStatus:
        """Get adapter status.

        Returns:
            Current adapter runtime status
        """
        metrics = self.metrics_service.get_metrics()

        return RuntimeAdapterStatus(
            adapter_id="ciris_accord_metrics",
            adapter_type="ciris_accord_metrics",
            is_running=self._running,
            loaded_at=self._started_at or datetime.now(timezone.utc),
            config_params=AdapterConfig(
                adapter_type="ciris_accord_metrics",
                enabled=self._running and self._consent_given,
                settings={
                    "consent_given": self._consent_given,
                    "consent_timestamp": self._consent_timestamp,
                    "events_received": metrics.get("events_received", 0),
                    "events_sent": metrics.get("events_sent", 0),
                },
            ),
        )

    # =========================================================================
    # Consent Management API
    # =========================================================================

    @property
    def _consent_given(self) -> bool:
        """Whether capture is on: the service's resolved state (the owner's switch, see _capture_armed)."""
        return bool(self.metrics_service._consent_given)

    @property
    def _consent_timestamp(self) -> Optional[str]:
        return self.metrics_service._consent_timestamp

    def is_consent_given(self) -> bool:
        """Check if consent has been given.

        Returns:
            True while trace capture is on
        """
        return bool(self._consent_given)


# Export as Adapter for load_adapter() compatibility
# This is the critical line that allows RuntimeAdapterManager to find the adapter
Adapter = AccordMetricsAdapter
