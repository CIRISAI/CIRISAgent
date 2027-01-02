"""
Public transparency feed endpoint.
Provides anonymized statistics about system operations without auth.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from ciris_engine.schemas.audit.core import chain_kind
from ciris_engine.schemas.services.graph.audit import AuditQuery
from ciris_engine.schemas.services.nodes import AuditEntry
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/transparency", tags=["Transparency"])


class ActionCount(BaseModel):
    """Count of actions by type."""

    action: str = Field(..., description="Action type (SPEAK, DEFER, REJECT, etc.)")
    count: int = Field(..., description="Number of times action was taken")
    percentage: float = Field(..., description="Percentage of total actions")


class TransparencyStats(BaseModel):
    """What the assistant did in a period, counted from its signed audit trail. Nothing here is estimated: what the
    trail does not record (why a deferral was made, how long an answer took) is not reported."""

    period_start: datetime = Field(..., description="Start of reporting period")
    period_end: datetime = Field(..., description="End of reporting period")
    total_interactions: int = Field(..., description="Actions the assistant took in the period")
    actions_taken: List[ActionCount] = Field(..., description="Breakdown by action type")
    deferrals_to_human: int = Field(..., description="Times the assistant handed a decision to its Wise Authority")
    requests_rejected: int = Field(..., description="Times the assistant refused a request")
    counted_whole_period: bool = Field(
        ..., description="False when the period held more entries than one answer counts; the figures are then a floor"
    )

    # No personal data, no specific content, no identifiers


class TransparencyPolicy(BaseModel):
    """Transparency policy information."""

    version: str = Field(..., description="Policy version")
    last_updated: datetime = Field(..., description="Last update time")
    retention_days: Optional[int] = Field(
        None, description="After how many days all content is deleted; None: it depends on what somebody has agreed to"
    )

    commitments: List[str] = Field(..., description="Our transparency commitments")

    links: Dict[str, str] = Field(..., description="Related policy links")


#: How many entries of the trail one answer counts. The route is open to everybody, so its cost has a ceiling.
_COUNTED_AT_MOST = 5000
#: How long an answer is kept, in seconds, so that repeated calls do not read the trail again.
_KEPT_FOR = 60.0
_kept: Dict[int, Tuple[float, TransparencyStats]] = {}

_HANDLER_ACTION = "handler_action_"


def _validate_hours(hours: int) -> None:
    """Validate the hours parameter."""
    if hours < 1 or hours > 168:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Hours must be between 1 and 168 (7 days)",
        )


#: How the dispatcher marks an action that was not carried out: a gate refused it, or it failed.
_NOT_CARRIED_OUT = ("refused:", "error:")


def _action_of(entry: AuditEntry) -> Optional[str]:
    """The action an entry of the trail records as carried out ("SPEAK", "DEFER"). None for an event, and for an
    action that a gate refused or that failed: the trail records those too, under the action's name."""
    kind = chain_kind(entry.action)
    if not kind.startswith(_HANDLER_ACTION):
        return None
    outcome = str((entry.context.additional_data or {}).get("outcome") or "")
    if outcome.startswith(_NOT_CARRIED_OUT):
        return None
    return kind[len(_HANDLER_ACTION) :].upper()


def _stats_of(entries: List[AuditEntry], period_start: datetime, period_end: datetime) -> TransparencyStats:
    counts: Dict[str, int] = {}
    for entry in entries:
        action = _action_of(entry)
        if action is not None:
            counts[action] = counts.get(action, 0) + 1
    total = sum(counts.values())
    return TransparencyStats(
        period_start=period_start,
        period_end=period_end,
        total_interactions=total,
        actions_taken=[
            ActionCount(action=action, count=count, percentage=count / total * 100)
            for action, count in sorted(counts.items())
        ],
        deferrals_to_human=counts.get("DEFER", 0),
        requests_rejected=counts.get("REJECT", 0),
        counted_whole_period=len(entries) < _COUNTED_AT_MOST,
    )


@router.get(
    "/feed",
    responses={
        400: {"description": "Hours must be between 1 and 168 (7 days)"},
        500: {"description": "Failed to retrieve transparency statistics"},
        503: {"description": "Audit service not available"},
    },
)
async def get_transparency_feed(
    request: Request,
    hours: int = 24,
) -> TransparencyStats:
    """
    Get public transparency statistics.

    No authentication required - this is public information.
    Returns anonymized, aggregated statistics only, counted from the audit trail.

    Args:
        hours: Number of hours to report (default 24, max 168/7 days)
    """
    _validate_hours(hours)

    audit_service = getattr(request.app.state, "audit_service", None)
    if not audit_service:
        raise HTTPException(status_code=503, detail="Audit service not available - transparency requires real data")

    kept = _kept.get(hours)
    if kept is not None and time.monotonic() - kept[0] < _KEPT_FOR:
        return kept[1]

    period_end = datetime.now(timezone.utc)
    period_start = period_end - timedelta(hours=hours)
    try:
        entries = await audit_service.query_audit_trail(
            AuditQuery(start_time=period_start, end_time=period_end, limit=_COUNTED_AT_MOST)
        )
    except Exception as e:
        logger.error(f"Failed to get transparency stats: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve transparency statistics")
    stats = _stats_of(entries, period_start, period_end)
    _kept[hours] = (time.monotonic(), stats)
    return stats


@router.get("/policy")
async def get_transparency_policy() -> TransparencyPolicy:
    """
    Get transparency policy information.

    Public endpoint describing our transparency commitments.
    """
    return TransparencyPolicy(
        version="1.1",
        last_updated=datetime(2026, 12, 27),
        commitments=[
            "We do not train on your content",
            "We forget people 14 days after their last message, unless they agree to more",
            "We provide anonymized statistics publicly",
            "We defer to human judgment when uncertain",
            "We log all actions for audit purposes",
            "We honor data deletion requests",
            "We will pause rather than cause harm",
        ],
        links={
            "privacy": "/privacy-policy.html",
            "terms": "/terms-of-service.html",
            "when_we_pause": "/when-we-pause.html",
            "dsar": "/v1/dsar",
            "source": "https://github.com/CIRISAI/CIRISAgent",
        },
    )


@router.get("/status")
async def get_system_status() -> JSONDict:
    """
    Get current system status.

    This endpoint can be updated quickly if we need to pause.
    """
    return {
        "status": "operational",
        "message": "All systems operational",
        "last_incident": None,
        "pause_active": False,
        "pause_reason": None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================================
# Coherence Ratchet Trace Endpoints
# ============================================================================


class TraceComponent(BaseModel):
    """A single component of a reasoning trace."""

    component_type: str = Field(..., description="Type: observation, context, rationale, conscience, action")
    event_type: str = Field(..., description="Event type: THOUGHT_START, DMA_RESULTS, etc.")
    timestamp: str = Field(..., description="ISO timestamp")
    data: Dict[str, Any] = Field(..., description="Component data")


class CompleteTraceResponse(BaseModel):
    """A complete 6-component reasoning trace for Coherence Ratchet."""

    trace_id: str = Field(..., description="Unique trace identifier")
    thought_id: str = Field(..., description="Associated thought ID")
    task_id: Optional[str] = Field(None, description="Associated task ID")
    agent_id_hash: str = Field(..., description="Anonymized agent identifier")
    started_at: str = Field(..., description="Trace start time")
    completed_at: Optional[str] = Field(None, description="Trace completion time")
    components: List[TraceComponent] = Field(..., description="6 reasoning components")
    signature: Optional[str] = Field(None, description="Ed25519 signature")
    signature_key_id: Optional[str] = Field(None, description="Signing key ID")


class TracesListResponse(BaseModel):
    """List of captured traces."""

    traces: List[CompleteTraceResponse] = Field(..., description="Captured traces")
    total: int = Field(..., description="Total trace count")
    consent_given: bool = Field(..., description="Whether metrics consent is active")


@router.get("/traces")
async def get_coherence_traces(
    request: Request,
    limit: int = 10,
) -> TracesListResponse:
    """
    Get captured reasoning traces for Coherence Ratchet corpus.

    Returns complete 6-component traces from opted-in agents.
    Traces include: Observation, Context, Rationale, Conscience, Action, Outcome.

    Requires metrics consent to be enabled.
    """
    # Try to get accord metrics service from adapter registry
    accord_service = None

    # Check if we have access to the runtime's adapter services
    runtime = getattr(request.app.state, "runtime", None)
    if runtime:
        # Try to find the accord metrics service in loaded adapters
        # Adapters are stored in runtime.adapters (a list)
        for adapter in getattr(runtime, "adapters", []):
            if hasattr(adapter, "metrics_service"):
                accord_service = adapter.metrics_service
                break

    # Also check app.state directly
    if not accord_service:
        accord_service = getattr(request.app.state, "accord_metrics_service", None)

    if not accord_service:
        # Return empty response if service not loaded
        return TracesListResponse(
            traces=[],
            total=0,
            consent_given=False,
        )

    # Get consent status
    consent_given = getattr(accord_service, "_consent_given", False)

    # Get completed traces
    traces = []
    if hasattr(accord_service, "get_completed_traces"):
        raw_traces = accord_service.get_completed_traces()
        for trace in raw_traces[-limit:]:  # Get last N traces
            trace_dict = trace.to_dict() if hasattr(trace, "to_dict") else trace
            traces.append(
                CompleteTraceResponse(
                    trace_id=trace_dict.get("trace_id", ""),
                    thought_id=trace_dict.get("thought_id", ""),
                    task_id=trace_dict.get("task_id"),
                    agent_id_hash=trace_dict.get("agent_id_hash", ""),
                    started_at=trace_dict.get("started_at", ""),
                    completed_at=trace_dict.get("completed_at"),
                    components=[
                        TraceComponent(
                            component_type=c.get("component_type", ""),
                            event_type=c.get("event_type", ""),
                            timestamp=c.get("timestamp", ""),
                            data=c.get("data", {}),
                        )
                        for c in trace_dict.get("components", [])
                    ],
                    signature=trace_dict.get("signature"),
                    signature_key_id=trace_dict.get("signature_key_id"),
                )
            )

    return TracesListResponse(
        traces=traces,
        total=len(traces),
        consent_given=consent_given,
    )


def _find_accord_service_from_registry(request: Request) -> Optional[Any]:
    """Find accord service from ServiceRegistry."""
    from ciris_engine.schemas.runtime.enums import ServiceType

    service_registry = getattr(request.app.state, "service_registry", None)
    if not service_registry:
        return None

    try:
        providers = service_registry.get_services_by_type(ServiceType.WISE_AUTHORITY)
        for provider in providers:
            if hasattr(provider, "get_latest_trace"):
                logger.info(f"[TRACE_API] Found accord service via ServiceRegistry: {provider.__class__.__name__}")
                return provider
    except Exception as e:
        logger.warning(f"[TRACE_API] Error querying ServiceRegistry: {e}")

    return None


def _find_accord_service_from_runtime(request: Request) -> Optional[Any]:
    """Find accord service from runtime.adapters."""
    runtime = getattr(request.app.state, "runtime", None)
    if not runtime:
        return None

    for adapter in getattr(runtime, "adapters", []):
        if hasattr(adapter, "metrics_service"):
            logger.info("[TRACE_API] Found accord service via runtime.adapters")
            return adapter.metrics_service

    return None


def _find_accord_service(request: Request) -> Optional[Any]:
    """Find accord service using all available lookup methods."""
    # Try ServiceRegistry first (modular adapters)
    service = _find_accord_service_from_registry(request)
    if service:
        return service

    # Fallback: check runtime.adapters (core adapters)
    service = _find_accord_service_from_runtime(request)
    if service:
        return service

    # Final fallback: direct app.state
    return getattr(request.app.state, "accord_metrics_service", None)


def _trace_to_response(trace: Any) -> CompleteTraceResponse:
    """Convert a trace object to CompleteTraceResponse."""
    trace_dict = trace.to_dict() if hasattr(trace, "to_dict") else trace

    return CompleteTraceResponse(
        trace_id=trace_dict.get("trace_id", ""),
        thought_id=trace_dict.get("thought_id", ""),
        task_id=trace_dict.get("task_id"),
        agent_id_hash=trace_dict.get("agent_id_hash", ""),
        started_at=trace_dict.get("started_at", ""),
        completed_at=trace_dict.get("completed_at"),
        components=[
            TraceComponent(
                component_type=c.get("component_type", ""),
                event_type=c.get("event_type", ""),
                timestamp=c.get("timestamp", ""),
                data=c.get("data", {}),
            )
            for c in trace_dict.get("components", [])
        ],
        signature=trace_dict.get("signature"),
        signature_key_id=trace_dict.get("signature_key_id"),
    )


@router.get("/traces/latest")
async def get_latest_trace(request: Request) -> Optional[CompleteTraceResponse]:
    """
    Get the most recently captured reasoning trace.

    Returns the latest complete trace with all 6 components.
    """
    accord_service = _find_accord_service(request)

    if not accord_service or not hasattr(accord_service, "get_latest_trace"):
        logger.warning("[TRACE_API] No accord service found or no get_latest_trace method")
        return None

    trace = accord_service.get_latest_trace()
    logger.debug(f"[TRACE_API] get_latest_trace returned: {trace is not None}")

    if not trace:
        return None

    return _trace_to_response(trace)
