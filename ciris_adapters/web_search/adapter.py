"""
The adapter for the free web tools.

Provides the BaseAdapterProtocol-compliant wrapper around WebToolService
so it can be loaded dynamically via RuntimeAdapterManager.load_adapter().
"""

import asyncio
import logging
from typing import Any, List, Optional

from ciris_engine.logic.adapters.base import Service
from ciris_engine.logic.registries.base import Priority
from ciris_engine.schemas.adapters import AdapterServiceRegistration
from ciris_engine.schemas.runtime.adapter_management import AdapterConfig, RuntimeAdapterStatus
from ciris_engine.schemas.runtime.enums import ServiceType

from .service import WebToolService, asks

logger = logging.getLogger(__name__)


class WebSearchAdapter(Service):
    """
    Web adapter platform for CIRIS.

    Wraps WebToolService to provide the BaseAdapterProtocol interface
    required for dynamic adapter loading via RuntimeAdapterManager.
    """

    adapter_type = "web_search"

    def __init__(self, runtime: Any, context: Optional[Any] = None, **kwargs: Any) -> None:
        """Initialize Web adapter."""
        super().__init__(config=kwargs.get("adapter_config"))
        self.runtime = runtime
        self.context = context

        self.web_service = WebToolService()

        # Track adapter state
        self._running = False
        self._lifecycle_task: Optional[asyncio.Task[None]] = None

        logger.info("Web adapter initialized")

    def get_services_to_register(self) -> List[AdapterServiceRegistration]:
        """Get services provided by this adapter."""
        registrations = []

        # Register the web service as a tool service with its capabilities
        registrations.append(
            AdapterServiceRegistration(
                service_type=ServiceType.TOOL,
                provider=self.web_service,
                priority=Priority.NORMAL,
                capabilities=[
                    "web:search",
                    "web:read",
                    "web:news",
                    "domain:web",
                ],
            )
        )

        return registrations

    async def start(self) -> None:
        """Start the Web adapter."""
        logger.info("Starting Web adapter")
        await self.web_service.start()
        self._running = True
        logger.info("Web adapter started")

    async def stop(self) -> None:
        """Stop the Web adapter."""
        logger.info("Stopping Web adapter")
        self._running = False

        if self._lifecycle_task and not self._lifecycle_task.done():
            self._lifecycle_task.cancel()
            # Its own cancellation comes back as a result. If it is this stop that is cancelled, that is raised on.
            await asyncio.gather(self._lifecycle_task, return_exceptions=True)

        await self.web_service.stop()
        logger.info("Web adapter stopped")

    async def run_lifecycle(self, agent_task: Any) -> None:
        """Run the adapter lifecycle.

        For Web, we just wait for the agent task to complete
        since the service is stateless and on-demand.
        """
        logger.info("Web adapter lifecycle started")
        try:
            # Wait for the agent task to signal shutdown
            await agent_task
        except asyncio.CancelledError:
            logger.info("Web adapter lifecycle cancelled")
            raise
        finally:
            await self.stop()

    def get_config(self) -> AdapterConfig:
        """Get adapter configuration."""
        return AdapterConfig(
            adapter_type="web_search",
            enabled=self._running,
            settings={"asks": ", ".join(asks())},
        )

    def get_status(self) -> RuntimeAdapterStatus:
        """Get adapter status."""
        return RuntimeAdapterStatus(
            adapter_id="web_search",
            adapter_type="web_search",
            is_running=self._running,
            loaded_at=None,
            error=None,
        )


# Export as Adapter for load_adapter() compatibility
Adapter = WebSearchAdapter
