"""Audit Service Protocol."""

from abc import abstractmethod
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional, Protocol

if TYPE_CHECKING:
    from ciris_engine.schemas.audit.core import EventPayload, AuditLogEntry
    from ciris_engine.schemas.audit.hash_chain import AuditEntryResult

from ciris_engine.schemas.runtime.audit import AuditActionContext
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.graph.audit import AuditQuery, VerificationReport
from ciris_engine.schemas.services.nodes import AuditEntry

from ...runtime.base import GraphServiceProtocol


class AuditServiceProtocol(GraphServiceProtocol, Protocol):
    """Protocol for audit service."""

    @abstractmethod
    async def log_action(
        self, action_type: HandlerActionType, context: AuditActionContext, outcome: Optional[str] = None
    ) -> "AuditEntryResult":
        """Log an action to the audit trail.

        Returns:
            AuditEntryResult with entry_id and hash chain data (REQUIRED)
        """
        ...

    @abstractmethod
    async def log_event(self, event_type: str, event_data: "EventPayload", **kwargs: object) -> "AuditEntryResult":
        """Log a general audit event.

        Returns:
            AuditEntryResult with entry_id and hash chain data (if hash chain enabled)
        """
        ...

    @abstractmethod
    async def query_audit_trail(self, query: AuditQuery) -> List[AuditEntry]:
        """Query audit trail with advanced filters."""
        ...

    @abstractmethod
    async def verify_audit_integrity(self) -> VerificationReport:
        """Verify audit trail integrity."""
        ...

    @abstractmethod
    async def query_events(
        self,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 100,
    ) -> List["AuditLogEntry"]:
        """Query audit events."""
        ...
