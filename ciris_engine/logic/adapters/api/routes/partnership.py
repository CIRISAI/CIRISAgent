"""
Partnership API - what the PARTNERED consent stream means.

Partnership is a data-management record (CC 4.4.3.4.3 / CC 3.3.1,
CIRISConstitution#168): the user's own retention/learning choice. It is not a
relationship the agent may refuse, and nobody becomes a partner without having
asked for it.

How a PARTNERED choice is applied lives on the consent surface, not here:

- ``POST /v1/consent/grant`` with ``stream=partnered``. A steward's own choice
  applies directly. Any other user's choice is deferred to the steward through
  the Wisdom-Based Deferral path and their current stream is unchanged until
  the steward answers.
- ``GET /v1/consent/partnership/status`` reports ``pending`` / ``partnered`` / ``none``.
- The steward answers through ``POST /v1/wa/deferrals/{deferral_id}/resolve``.

This router keeps the read-only description of the stream, and three reads of
the approval queue there was before 3.1.3, which answer that it is empty.
"""

from datetime import datetime, timezone
from typing import Annotated, Any, Dict

from fastapi import APIRouter, Depends, Request

from ciris_engine.schemas.consent.core import ConsentCategory

from ..auth import get_current_user
from ..models import StandardResponse, TokenData

router = APIRouter(prefix="/partnership", tags=["Partnership"])


@router.get("/options")
async def get_partnership_options(
    req: Request,
    current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """
    What the PARTNERED stream is, and how choosing it is applied.

    Helps a user understand the stream before they choose it.
    """
    options = {
        "required_categories": [
            ConsentCategory.INTERACTION.value,
            ConsentCategory.PREFERENCE.value,
            ConsentCategory.IMPROVEMENT.value,
        ],
        "optional_categories": [
            ConsentCategory.RESEARCH.value,
            ConsentCategory.SHARING.value,
        ],
        "approval_process": (
            "PARTNERED is your data choice: the agent retains and learns from your interactions "
            "instead of forgetting them after 14 days. If you are this agent's steward it applies "
            "immediately. Otherwise, whether this agent retains you under PARTNERED is the steward's "
            "decision: your request is deferred to them and your current stream stays as it is until "
            "they answer."
        ),
        "benefits": [
            "Deeper personalization based on preference learning",
            "Contribution to model improvement through feedback",
            "Long-term continuity without the 14-day expiry",
        ],
        "responsibilities": [
            "Provide honest feedback to help the agent improve",
            "Report any concerning behaviors through proper channels",
        ],
        "revocation": (
            "You can leave PARTNERED at any time. With TEMPORARY, the agent forgets you 14 days after your last "
            "message; if you withdraw your consent, it does so at once. A data subject access request (DSAR) is "
            "available throughout."
        ),
    }

    return StandardResponse(
        success=True,
        data=options,
        message="Partnership options retrieved",
        metadata={"timestamp": datetime.now(timezone.utc).isoformat()},
    )


# The agent has no approval queue any more. An app before 0.8 still asks for it on the consent page and would show an
# error where these are missing, so they answer in the old shape, empty. They go when no 0.7 app is supported.


def _empty_queue(data: Dict[str, Any]) -> StandardResponse:
    return StandardResponse(
        success=True,
        data=data,
        message="Partnership requests are answered by the owner, as deferrals",
        metadata={"timestamp": datetime.now(timezone.utc).isoformat()},
    )


@router.get("/pending", deprecated=True)
async def list_pending_partnerships(
    _current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """Always empty since 3.1.3: a request waits as a deferral (``GET /v1/wa/deferrals``)."""
    return _empty_queue({"requests": [], "total": 0, "by_status": {"normal": 0, "warning": 0, "critical": 0}})


@router.get("/metrics", deprecated=True)
async def get_partnership_metrics(
    _current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """Always zero since 3.1.3: the agent approves nothing."""
    counts = ("total_requests", "total_approvals", "total_rejections", "total_deferrals", "pending_count")
    rates = ("approval_rate_percent", "rejection_rate_percent", "deferral_rate_percent")
    hours = ("avg_pending_hours", "oldest_pending_hours")
    return _empty_queue(
        {**{name: 0 for name in (*counts, "critical_count")}, **{name: 0.0 for name in (*rates, *hours)}}
    )


@router.get("/history/{user_id}", deprecated=True)
async def get_partnership_history(
    user_id: str,
    _current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """Always empty since 3.1.3: the answer to a request is on its deferral."""
    return _empty_queue({"user_id": user_id, "total_requests": 0, "outcomes": [], "current_status": "none"})
