"""
Consent management API endpoints - FAIL FAST, NO FAKE DATA.

Implements Consensual Evolution Protocol v0.2.
"""

import logging
from typing import Annotated, Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ciris_engine.logic.services.governance.consent import (
    ConsentNotFoundError,
    ConsentService,
    ConsentValidationError,
    StewardDeferralUnavailableError,
)
from ciris_engine.logic.services.governance.consent.partnership import last_answered_request
from ciris_engine.schemas.api.auth import Permission
from ciris_engine.schemas.consent.core import (
    CategoryMetadata,
    ConsentAuditEntry,
    ConsentCategoriesResponse,
    ConsentCategory,
    ConsentCleanupResponse,
    ConsentDecayStatus,
    ConsentImpactReport,
    ConsentQueryResponse,
    ConsentRecordResponse,
    ConsentRequest,
    ConsentStatus,
    ConsentStatusResponse,
    ConsentStream,
    ConsentStreamsResponse,
    DSARInitiateResponse,
    DSARStatusResponse,
    PartnershipRequestStatus,
    PartnershipStatusResponse,
    StreamMetadata,
)

from ._common import RESPONSES_400, RESPONSES_403, RESPONSES_404, RESPONSES_500, AuthAdminDep, AuthDep, AuthObserverDep

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/consent",
    tags=["consent"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Insufficient permissions"},
        404: {"description": "Consent not found"},
    },
)

# Stream metadata definitions - eliminate duplication
# The app shows them to people as facts, so they say what the agent does today: TEMPORARY is forgotten when it runs out
# (consent/forgetting.py), the assistant notes what it is told in every stream, and ANONYMOUS changes nothing in the app's
# chat. Whoever builds that sets its flag: `learning_enabled` (False: it does not learn), `identity_removed`.
STREAM_METADATA: Dict[ConsentStream, Dict[str, Any]] = {
    ConsentStream.TEMPORARY: {
        "name": "Temporary",
        "description": "We forget about you 14 days after your last message, unless you say otherwise",
        "duration_days": 14,
        "auto_forget": True,
        "learning_enabled": True,
    },
    ConsentStream.PARTNERED: {
        "name": "Partnered",
        "description": "Explicit consent for mutual growth and learning",
        "duration_days": None,
        "auto_forget": False,
        "learning_enabled": True,
        "requires_categories": True,
    },
    ConsentStream.ANONYMOUS: {
        "name": "Anonymous",
        "description": (
            "Meant for statistics without who you are. For now, the assistant stores the same as otherwise, "
            "and doesn't forget you by itself"
        ),
        "duration_days": None,
        "auto_forget": False,
        "learning_enabled": True,
        "identity_removed": False,
    },
}

# Category metadata definitions - eliminate duplication
CATEGORY_METADATA: Dict[ConsentCategory, Dict[str, str]] = {
    ConsentCategory.INTERACTION: {
        "name": "Interaction",
        "description": "Learn from our conversations",
    },
    ConsentCategory.PREFERENCE: {
        "name": "Preference",
        "description": "Learn preferences and patterns",
    },
    ConsentCategory.IMPROVEMENT: {
        "name": "Improvement",
        "description": "Use for self-improvement",
    },
    ConsentCategory.RESEARCH: {
        "name": "Research",
        "description": "Use for research purposes",
    },
    ConsentCategory.SHARING: {
        "name": "Sharing",
        "description": "Share learnings with others",
    },
}

# Partnership status messages. A non-steward PARTNERED choice waits on the
# steward (WBD); there is no agent-side decision to report.
PARTNERSHIP_MESSAGES = {
    PartnershipRequestStatus.PENDING: "Your PARTNERED choice is with the steward. Your current stream is unchanged.",
    PartnershipRequestStatus.PARTNERED: "You have PARTNERED consent.",
    PartnershipRequestStatus.NONE: "No PARTNERED request is open.",
}


def get_consent_manager(request: Request) -> ConsentService:
    """Get the consent manager instance from app state."""
    if not hasattr(request.app.state, "consent_manager") or not request.app.state.consent_manager:
        # Create a default instance if not initialized
        from ciris_engine.logic.services.lifecycle.time import TimeService

        time_service = TimeService()
        request.app.state.consent_manager = ConsentService(time_service=time_service)

    # Return the consent manager with explicit type
    manager: ConsentService = request.app.state.consent_manager
    return manager


# Annotated type alias for consent manager dependency (S8410 fix)
ConsentManagerDep = Annotated[ConsentService, Depends(get_consent_manager)]


def _build_consent_record(
    consent_status: ConsentStatus, user_id: str, status_filter: Optional[str] = None
) -> ConsentRecordResponse:
    """
    Build consent record response - eliminates duplication.

    Args:
        consent_status: The consent status object
        user_id: User ID
        status_filter: Optional status filter (ACTIVE/REVOKED/etc)

    Returns:
        Consent record response
    """
    # TEMPORARY and PARTNERED are the active streams
    is_active = consent_status.stream in [ConsentStream.TEMPORARY, ConsentStream.PARTNERED]

    # Determine status
    if status_filter == "ACTIVE":
        status = "ACTIVE"
    else:
        status = "ACTIVE" if is_active else "REVOKED"

    return ConsentRecordResponse(
        id=f"consent_{user_id}",
        user_id=user_id,
        status=status,
        scope="general",
        purpose="Agent interaction and data processing",
        granted_at=consent_status.timestamp.isoformat() if hasattr(consent_status, "timestamp") else None,
        expires_at=consent_status.expiry.isoformat() if hasattr(consent_status, "expiry") else None,
        metadata={},
    )


@router.get("/status")
async def get_consent_status(
    auth: AuthDep,
    manager: ConsentManagerDep,
) -> ConsentStatusResponse:
    """
    Get current consent status for authenticated user.

    Returns None if no consent exists (user has not interacted yet). To look at it is no message, so it renews nothing.
    """
    user_id = auth.user_id  # Use user_id from auth context
    being_forgotten, forgotten_at = await manager.how_far_forgotten(user_id)
    try:
        consent = await manager.get_consent(user_id, extend_expiry=False)
        return ConsentStatusResponse(
            has_consent=True,
            user_id=user_id,
            stream=consent.stream.value if hasattr(consent.stream, "value") else str(consent.stream),
            granted_at=consent.granted_at.isoformat() if hasattr(consent, "granted_at") else None,
            expires_at=(
                consent.expires_at.isoformat() if hasattr(consent, "expires_at") and consent.expires_at else None
            ),
            being_forgotten=being_forgotten,
            forgotten_at=forgotten_at,
        )
    except ConsentNotFoundError:
        # No consent exists yet - user hasn't interacted
        return ConsentStatusResponse(
            has_consent=False,
            user_id=user_id,
            message="No consent record found. Consent will be created on first interaction.",
            being_forgotten=being_forgotten,
            forgotten_at=forgotten_at,
        )


@router.get("/query", responses={**RESPONSES_403})
async def query_consents(
    auth: AuthDep,
    manager: ConsentManagerDep,
    status: Optional[str] = None,
    user_id: Optional[str] = None,
) -> ConsentQueryResponse:
    """
    Query consent records with optional filters.

    Args:
        status: Filter by status (ACTIVE, REVOKED, EXPIRED)
        user_id: Filter by user ID (admin only)

    Returns:
        Dictionary with consents list and total count
    """
    # For non-admin users, only show their own consents
    if auth.role != "ADMIN" and user_id and user_id != auth.user_id:
        raise HTTPException(status_code=403, detail="Cannot query other users' consents")

    # If no user_id specified, use authenticated user's ID
    if not user_id:
        user_id = auth.user_id

    # Get user's consent status
    try:
        consent_status = await manager.get_consent(user_id, extend_expiry=False)
        # TEMPORARY and PARTNERED are the active streams
        is_active = consent_status.stream in [ConsentStream.TEMPORARY, ConsentStream.PARTNERED]

        # Filter by status if requested
        if status == "ACTIVE" and not is_active:
            consents = []
        else:
            consent_record = _build_consent_record(consent_status, user_id, status)
            consents = [consent_record]
    except Exception:
        # No consent found
        consents = []

    return ConsentQueryResponse(consents=consents, total=len(consents))


@router.post("/grant", responses={**RESPONSES_400})
async def grant_consent(
    request: ConsentRequest,
    auth: AuthDep,
    manager: ConsentManagerDep,
) -> ConsentStatus:
    """
    Grant or update consent.

    Streams:
    - TEMPORARY: 14-day auto-forget (default)
    - PARTNERED: Explicit consent for mutual growth
    - ANONYMOUS: Statistics only, no identity

    The stream is the user's data choice. A steward (anyone who may resolve
    deferrals: the owner / a Wise Authority) choosing PARTNERED gets it
    directly. Any other user's PARTNERED choice is deferred to the steward
    through WBD and the CURRENT stream is returned unchanged; poll
    ``GET /v1/consent/partnership/status`` for ``pending`` -> ``partnered``.
    """
    # Ensure user can only update their own consent
    request.user_id = auth.user_id

    # Channel the deferral is attributed to, for a non-steward PARTNERED request
    channel_id = f"api_{auth.user_id}"

    try:
        return await manager.grant_consent(
            request,
            channel_id=channel_id,
            requester_is_steward=auth.has_permission(Permission.RESOLVE_DEFERRALS),
        )
    except ConsentValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except StewardDeferralUnavailableError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )


@router.post("/revoke", responses={**RESPONSES_404})
async def revoke_consent(
    auth: AuthDep,
    manager: ConsentManagerDep,
    reason: Optional[str] = None,
) -> ConsentDecayStatus:
    """
    Withdraw consent. The agent forgets this person at once, and that can't be undone.

    What goes and what stays: `consent/forgetting.py`. The record of the withdrawal and the history stay.
    """
    user_id = auth.user_id
    try:
        return await manager.revoke_consent(user_id, reason)
    except ConsentNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No consent found to revoke",
        )


@router.get(
    "/impact",
    responses={**RESPONSES_400, **RESPONSES_404, **RESPONSES_500, 501: {"description": "Memory bus not available"}},
)
async def get_impact_report(
    auth: AuthDep,
    manager: ConsentManagerDep,
) -> ConsentImpactReport:
    """
    Get impact report showing contribution to collective learning.

    Shows:
    - Patterns contributed
    - Users helped
    - Impact score
    - Example contributions (anonymized)
    """
    user_id = auth.user_id
    try:
        return await manager.get_impact_report(user_id)
    except ConsentNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No consent data found",
        )
    except ValueError as e:
        # Handle memory bus requirement error
        if "memory bus" in str(e).lower():
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail=str(e),  # Pass through the actual error message
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error(f"Error generating impact report for {user_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate impact report: {str(e)}",
        )


@router.get("/audit", responses={**RESPONSES_500})
async def get_audit_trail(
    auth: AuthDep,
    manager: ConsentManagerDep,
    limit: int = 100,
) -> list[ConsentAuditEntry]:
    """
    Get consent change history - IMMUTABLE AUDIT TRAIL.
    """
    user_id = auth.user_id
    try:
        audit_entries = await manager.get_audit_trail(user_id, limit)

        # Log if audit trail is empty (might indicate missing memory bus)
        if not audit_entries:
            logger.warning(f"Audit trail empty for {user_id} - may indicate missing memory bus or no consent history")

        return audit_entries
    except Exception as e:
        logger.error(f"Error retrieving audit trail for {user_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve audit trail: {str(e)}",
        )


@router.get("/streams")
async def get_consent_streams() -> ConsentStreamsResponse:
    """
    Get available consent streams and their descriptions.
    """
    # Convert metadata to typed models
    streams_dict = {
        str(k.value): StreamMetadata(
            name=v["name"],
            description=v["description"],
            duration_days=v.get("duration_days"),
            auto_forget=v.get("auto_forget", False),
            learning_enabled=v.get("learning_enabled", False),
            identity_removed=v.get("identity_removed", False),
            requires_categories=v.get("requires_categories", False),
        )
        for k, v in STREAM_METADATA.items()
    }
    return ConsentStreamsResponse(
        streams=streams_dict,
        default=ConsentStream.TEMPORARY.value,
        withdrawal_forgets=True,  # an app offers "forget me now" only where this stands (consent/forgetting.py)
    )


@router.get("/categories")
async def get_consent_categories() -> ConsentCategoriesResponse:
    """
    Get available consent categories for PARTNERED stream.
    """
    # Convert metadata to typed models
    categories_dict = {
        str(k.value): CategoryMetadata(
            name=v["name"],
            description=v["description"],
        )
        for k, v in CATEGORY_METADATA.items()
    }
    return ConsentCategoriesResponse(categories=categories_dict)


@router.get("/partnership/status")
async def check_partnership_status(
    auth: AuthDep,
    manager: ConsentManagerDep,
) -> PartnershipStatusResponse:
    """
    Where the caller's PARTNERED choice stands.

    ``pending``: deferred to the steward, nothing changed yet. ``partnered``:
    the stream is PARTNERED. ``none``: neither. A steward's refusal leaves the
    stream as it was, and ``last_request`` tells it from never having asked.
    """
    user_id = auth.user_id

    request_status = await manager.get_partnership_request_status(user_id)

    # Get current consent status
    try:
        current_consent = await manager.get_consent(user_id, extend_expiry=False)
        current_stream = current_consent.stream
    except ConsentNotFoundError:
        current_stream = ConsentStream.TEMPORARY

    # Convert enum to string
    stream_value = current_stream.value if hasattr(current_stream, "value") else str(current_stream)

    return PartnershipStatusResponse(
        current_stream=stream_value,
        partnership_status=request_status.value,
        message=PARTNERSHIP_MESSAGES[request_status],
        last_request=last_answered_request(user_id),
    )


@router.post("/cleanup")
async def cleanup_expired(
    _auth: AuthAdminDep,
    manager: ConsentManagerDep,
) -> ConsentCleanupResponse:
    """
    Forget everybody whose consent has ended, now instead of with the hourly housekeeping (admin only).

    What the agent keeps of them is deleted; the consent record and its history stay. Answers how many people.
    """
    count = await manager.cleanup_expired()
    return ConsentCleanupResponse(
        cleaned=count,
        message=f"Cleaned up {count} expired consent records",
    )


# DSAR helper functions to reduce cognitive complexity
async def _get_consent_export_data(manager: ConsentService, user_id: str) -> Optional[dict[str, object]]:
    """Extract consent data for DSAR export.

    Args:
        manager: Consent service manager
        user_id: User ID

    Returns:
        Consent data dictionary or None if not found
    """
    try:
        consent = await manager.get_consent(user_id, extend_expiry=False)
        return {
            "user_id": user_id,
            "stream": consent.stream.value if hasattr(consent.stream, "value") else str(consent.stream),
            "categories": [c.value if hasattr(c, "value") else str(c) for c in consent.categories],
            "granted_at": consent.granted_at.isoformat() if hasattr(consent, "granted_at") else None,
            "expires_at": (
                consent.expires_at.isoformat() if hasattr(consent, "expires_at") and consent.expires_at else None
            ),
            "last_modified": (consent.last_modified.isoformat() if hasattr(consent, "last_modified") else None),
        }
    except ConsentNotFoundError:
        return None


async def _get_impact_export_data(manager: ConsentService, user_id: str) -> Optional[dict[str, object]]:
    """Extract impact data for DSAR export.

    Args:
        manager: Consent service manager
        user_id: User ID

    Returns:
        Impact data dictionary or None if not found
    """
    try:
        impact = await manager.get_impact_report(user_id)
        return {
            "total_interactions": impact.total_interactions,
            "patterns_contributed": impact.patterns_contributed,
            "users_helped": impact.users_helped,
            "categories_active": [c.value if hasattr(c, "value") else str(c) for c in impact.categories_active],
            "impact_score": impact.impact_score,
            "example_contributions": impact.example_contributions,
        }
    except ConsentNotFoundError:
        return None


async def _get_audit_export_data(manager: ConsentService, user_id: str) -> list[dict[str, object]]:
    """Extract audit trail data for DSAR export.

    Args:
        manager: Consent service manager
        user_id: User ID

    Returns:
        List of audit entry dictionaries (empty list if error)
    """
    try:
        audit_entries = await manager.get_audit_trail(user_id, limit=1000)
        return [
            {
                "entry_id": entry.entry_id,
                "user_id": entry.user_id,
                "timestamp": entry.timestamp.isoformat(),
                "previous_stream": (
                    entry.previous_stream.value
                    if hasattr(entry.previous_stream, "value")
                    else str(entry.previous_stream)
                ),
                "new_stream": (entry.new_stream.value if hasattr(entry.new_stream, "value") else str(entry.new_stream)),
                "previous_categories": [c.value if hasattr(c, "value") else str(c) for c in entry.previous_categories],
                "new_categories": [c.value if hasattr(c, "value") else str(c) for c in entry.new_categories],
                "initiated_by": entry.initiated_by,
                "reason": entry.reason,
            }
            for entry in audit_entries
        ]
    except Exception:
        return []


# DSAR (Data Subject Access Request) endpoints
@router.post("/dsar/initiate", responses={**RESPONSES_500})
async def initiate_dsar(
    auth: AuthDep,
    manager: ConsentManagerDep,
    request_type: str = "full",
) -> DSARInitiateResponse:
    """
    Initiate automated DSAR (Data Subject Access Request).

    Args:
        request_type: Type of DSAR - "full", "consent_only", "impact_only", or "audit_only"

    Returns:
        Export data matching the request type
    """
    user_id = auth.user_id

    try:
        # Build the export data based on request type using helper functions
        export_data: dict[str, object] = {}

        if request_type in ["full", "consent_only"]:
            export_data["consent"] = await _get_consent_export_data(manager, user_id)

        if request_type in ["full", "impact_only"]:
            export_data["impact"] = await _get_impact_export_data(manager, user_id)

        if request_type in ["full", "audit_only"]:
            export_data["audit_trail"] = await _get_audit_export_data(manager, user_id)

        # Generate a request ID for tracking (using timezone-aware datetime)
        from datetime import datetime, timezone

        request_id = f"dsar_{user_id}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

        return DSARInitiateResponse(
            request_id=request_id,
            user_id=user_id,
            request_type=request_type,
            status="completed",
            export_data=export_data,
        )

    except Exception as e:
        logger.error(f"Error generating DSAR for {user_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate DSAR: {str(e)}",
        )


@router.get("/dsar/status/{request_id}", responses={**RESPONSES_400, **RESPONSES_403})
async def get_dsar_status(
    request_id: str,
    auth: AuthDep,
) -> DSARStatusResponse:
    """
    Get status of a DSAR request.

    Since DSAR requests are processed immediately, this always returns "completed".
    In a production system with async processing, this would track actual status.
    """
    # Extract user_id from request_id (format: dsar_{user_id}_{timestamp})
    parts = request_id.split("_")
    if len(parts) < 3 or parts[0] != "dsar":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid request_id format",
        )

    request_user_id = "_".join(parts[1:-1])  # Reconstruct user_id (may contain underscores)

    # Verify the request belongs to the authenticated user
    if request_user_id != auth.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot access another user's DSAR request",
        )

    return DSARStatusResponse(
        request_id=request_id,
        user_id=auth.user_id,
        status="completed",
        message="DSAR request completed - data is immediately available",
    )
