"""Trace-sharing consent: what the agent records and what it reads.

Distinct from the user-relationship consent in :mod:`.core` (``ConsentStatus`` and
friends), which governs a *user's* data streams. This module is about ONE node's
owner deciding whether that node's sealed reasoning traces may leave it.

On ciris-server 0.6 the grant is the OWNER's act: the owner signs it with their own
key on the node (owner session), and the node's share trigger follows it. The agent
authors no grant and no revocation of it. The agent does two things:

1. records the opt-in locally (``consent:community_trust:v1``, local tier), which is
   what turns trace capture on in this process;
2. reads the owner's stance (``ciris_server.capacity_analysis_consent()``) and
   reports it.
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class TraceConsentSource(str, Enum):
    """Which opt-in path recorded the choice."""

    SETUP_WIZARD = "setup_wizard"
    """First-run wizard 'Send traces' checkbox."""

    DATA_CARD = "data_card"
    """Post-wizard opt-in from the Data & Privacy / Manage Consent card."""

    LEGACY_MIGRATION = "legacy_migration"
    """Adapter boot converting ``CIRIS_ACCORD_METRICS_CONSENT`` or a pre-CEG consent
    record into the local record."""


class CapacityAnalysisStance(str, Enum):
    """The owner's stance on ``analyze:capacity`` for this agent, as the node folds it."""

    GRANTED = "granted"
    REVOKED = "revoked"
    EXPIRED = "expired"
    UNSPECIFIED = "unspecified"
    #: The agent's key is the node's own key, so no grant can stand ("a key never scores itself"). Never on a
    #: folded agent install, where the node runs on a separate key. Nothing shares.
    SINGLE_KEY = "single_key"


class TraceSharingConsent(BaseModel):
    """What stands for this agent's traces. ``None`` means "could not be read" and is
    never a grant."""

    model_config = ConfigDict(defer_build=True)

    capture: Optional[bool] = Field(None, description="The local opt-in record is in force: traces are captured")
    stance: Optional[CapacityAnalysisStance] = Field(
        None, description="The owner's analyze:capacity stance read from the node; None when it cannot be read"
    )

    @property
    def ships(self) -> bool:
        """Traces can leave this node: captured here, and the owner's grant stands."""
        return bool(self.capture) and self.stance is CapacityAnalysisStance.GRANTED


class TraceOptInResult(BaseModel):
    """Outcome of recording one opt-in. Best-effort: no opt-in path may be broken by
    a failed write, so callers get a result to log."""

    model_config = ConfigDict(defer_build=True)

    source: TraceConsentSource = Field(..., description="Which opt-in path recorded this")
    capture_grant_id: Optional[str] = Field(None, description="Attestation id of the local opt-in record")
    errors: List[str] = Field(default_factory=list, description="Failures, for logging")
    status: Optional[TraceSharingConsent] = Field(None, description="What stands after the record was written")
