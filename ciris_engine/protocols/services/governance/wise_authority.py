"""Wise Authority Service Protocol.

Handles authorization, deferrals, and decision guidance.
Authorization = "What can you do?"
"""

from abc import abstractmethod
from typing import List, Optional, Protocol

from ciris_engine.schemas.services.authority.wise_authority import PendingDeferral, WAStatusFigures
from ciris_engine.schemas.services.authority_core import (
    AuthorizationDecision,
    AuthorizationDenialReason,
    DeferralApprovalContext,
    DeferralRequest,
    DeferralResponse,
    GuidanceRequest,
    GuidanceResponse,
    WAPermission,
)
from ciris_engine.schemas.services.context import GuidanceContext

from ...runtime.base import ServiceProtocol


class WiseAuthorityServiceProtocol(ServiceProtocol, Protocol):
    """Protocol for wise authority service - authorization and guidance."""

    @abstractmethod
    async def check_authorization(self, wa_id: str, action: str, resource: Optional[str] = None) -> bool:
        """Check if a WA is authorized for an action on a resource.

        Boolean face of :meth:`authorize`. Kept because it is the signature
        every adapter implements.
        """
        ...

    async def authorize(self, wa_id: str, action: str, resource: Optional[str] = None) -> AuthorizationDecision:
        """Authorize a WA for an action on a resource, WITH the reasoning.

        The decision face of :meth:`check_authorization`. Callers that must
        tell a human *why* they were refused cannot do it from a bool: the
        API's jurisdiction gate needs ``required_scope`` and ``reason`` to say
        "you may not resolve a MEDICAL deferral, you need
        resolve_deferrals:medical" instead of a bare 403.

        NOT abstract, deliberately. Wise authority is a multi-provider bus, and
        not every provider authorizes by CIRIS scope strings — the Discord
        adapter decides by guild role and has no ``held_scopes`` to report.
        Demanding a scope-shaped answer from it would either break it outright
        or invite a fabricated one. So the default derives an honest, coarse
        decision from :meth:`check_authorization` and reports
        ``scope_enforced=False``, which is precisely what that field is for:
        this rests on the role gate alone. Providers that DO enforce scope
        (WiseAuthorityService) override this with the scope-aware version.
        """
        allowed = await self.check_authorization(wa_id, action, resource)
        return AuthorizationDecision(
            allowed=allowed,
            reason=None if allowed else AuthorizationDenialReason.ROLE_FORBIDS_ACTION,
            message=(
                f"{'Permitted' if allowed else 'Refused'} by {type(self).__name__} role gate; "
                "this provider does not enforce resource scope."
            ),
            wa_id=wa_id,
            action=action,
            resource=resource,
            scope_enforced=False,
        )

    @abstractmethod
    async def request_approval(self, action: str, context: DeferralApprovalContext) -> bool:
        """Request approval for an action - may defer to human."""
        ...

    @abstractmethod
    async def get_guidance(self, request: GuidanceRequest) -> GuidanceResponse:
        """Get guidance for a situation."""
        ...

    @abstractmethod
    async def send_deferral(self, deferral: DeferralRequest) -> str:
        """Send a decision deferral to human WAs."""
        ...

    @abstractmethod
    async def get_pending_deferrals(self, wa_id: Optional[str] = None) -> List[PendingDeferral]:
        """Get pending deferrals (optionally filtered by WA)."""
        ...

    async def status_figures(self) -> WAStatusFigures:
        """Figures for the Wise Authority's page. Not abstract: a provider that keeps no deferrals has none to report."""
        return WAStatusFigures(active_was=0, deferrals_24h=0)

    @abstractmethod
    async def resolve_deferral(self, deferral_id: str, response: DeferralResponse) -> bool:
        """Resolve a deferred decision."""
        ...

    @abstractmethod
    async def grant_permission(self, wa_id: str, permission: str, resource: Optional[str] = None) -> bool:
        """Grant a permission to a WA."""
        ...

    @abstractmethod
    async def revoke_permission(self, wa_id: str, permission: str, resource: Optional[str] = None) -> bool:
        """Revoke a permission from a WA."""
        ...

    @abstractmethod
    async def list_permissions(self, wa_id: str) -> List[WAPermission]:
        """List all permissions for a WA."""
        ...

    @abstractmethod
    async def fetch_guidance(self, context: GuidanceContext) -> Optional[str]:
        """Fetch guidance from WAs (WiseBus-compatible method)."""
        ...
