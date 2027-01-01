"""Protocol of the service that lets old measurements go."""

from abc import abstractmethod
from typing import Dict, Protocol

from ...runtime.base import ServiceProtocol


class TSDBConsolidationServiceProtocol(ServiceProtocol, Protocol):
    """Deletes what the agent measured of itself, once it is old."""

    @abstractmethod
    async def get_metrics(self) -> Dict[str, float]:
        """How often it ran, and how many measurements it deleted."""
        ...
