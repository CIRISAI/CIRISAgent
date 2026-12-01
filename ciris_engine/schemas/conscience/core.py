"""
Conscience Schemas v1 - Safety check schemas for CIRIS Agent

Provides schemas for conscience validation results and epistemic safety checks.
"""

from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.runtime.veto_record import (
    ObjectionType,
    VetoChange,
    VetoDischarge,
    VetoObjection,
)
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleCheck,
    SlotOutcome,
    VoiceResult,
)
from ciris_engine.schemas.types import JSONDict


class ConscienceStatus(str, Enum):
    """Status of a conscience check"""

    PASSED = "passed"
    FAILED = "failed"
    WARNING = "warning"
    #: The check COULD NOT RUN — the model was unreachable (timeout, connection,
    #: rate limit, auth, missing model). Distinct from FAILED, which means the
    #: check ran and objected. Conflating them is CIRISAgent#1049: a provider
    #: timeout was reported as "Epistemic humility concern: abort", which reads
    #: as the agent declining, and a scorer counted it as exactly that.
    #: Still fails closed (passed=False) — it just says so honestly.
    ERROR = "error"


class EpistemicData(BaseModel):
    """Epistemic safety metadata - core epistemic metrics only"""

    uncertainty_acknowledged: bool = Field(description="Whether uncertainty was acknowledged")
    reasoning_transparency: float = Field(ge=0.0, le=1.0, description="Transparency of reasoning")
    # NEW: Stores the actual content of a new observation that arrived during processing
    # This is used by UpdatedStatusConscience to pass the new message to retry context
    CIRIS_OBSERVATION_UPDATED_STATUS: Optional[str] = Field(
        default=None, description="Content of new observation that arrived during processing"
    )

    model_config = ConfigDict(defer_build=True, extra="forbid")

    @classmethod
    def create_neutral(cls) -> "EpistemicData":
        """Create neutral/default EpistemicData for fallback cases."""
        return cls(
            uncertainty_acknowledged=True,
            reasoning_transparency=0.5,
        )


class ConscienceCheckResult(BaseModel):
    """Unified result from conscience safety checks"""

    status: ConscienceStatus = Field(description="Overall check status")
    passed: bool = Field(description="Whether all checks passed")
    reason: Optional[str] = Field(default=None, description="Reason for failure/warning")
    check_ran: bool = Field(
        default=True,
        description=(
            "False when the shard could not reach its model, so no judgement was formed. "
            "Callers MUST NOT retry on this: the retry makes the same call and spends "
            "another full timeout (CIRISAgent#1049)."
        ),
    )
    epistemic_data: Optional[EpistemicData] = Field(
        default=None, description="Epistemic safety metadata (provided by epistemic consciences)"
    )

    # The decision contract (CIRISAgent#1366 items 7-9). A conscience that
    # objects says what KIND of objection it is and whether it held trusted
    # Wise Authority governance; the fold adds the veto id and the conscience
    # name (VetoObjection). None when the check passed or did not run; a
    # failing judgement with no type is read as SUBSTANTIVE (fail safe).
    objection_type: Optional[ObjectionType] = Field(
        default=None, description="evidence / justification / substantive, when the check objected"
    )
    held_trusted_rule: Optional[bool] = Field(
        default=None, description="Whether this conscience held trusted WA governance (signed guidance, amendments)"
    )
    held_evidence_ids: List[str] = Field(
        default_factory=list, description="Ids of the trusted governance entries this conscience held"
    )

    # Detailed check results (each conscience provides its own check)

    # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md): each shard's answer, and every slot's outcome.
    voice_check: Optional[VoiceResult] = Field(default=None, description="IRIS-V's answer")
    governance_record_check: Optional[GovernanceRecordResult] = Field(
        default=None, description="IRIS-G's record-and-authority answer"
    )
    governance_rule_checks: List[GovernanceRuleCheck] = Field(
        default_factory=list, description="IRIS-G's answer per rule in force"
    )
    fidelity_check: Optional[FidelityResult] = Field(default=None, description="IRIS-F's answer")
    shard_outcomes: List[SlotOutcome] = Field(
        default_factory=list, description="Every slot of the shard(s) this result reports, in order"
    )
    # Processing metadata
    check_timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), description="When check was performed"
    )
    processing_time_ms: Optional[float] = Field(default=None, ge=0.0, description="Processing time in milliseconds")

    # Optional replacement action for conscience checks that override the selected action
    # Used by ThoughtDepthGuardrail and UpdatedStatusConscience
    replacement_action: Optional[JSONDict] = Field(
        default=None, description="Replacement action when conscience overrides"
    )

    # Optional observation content for UpdatedStatusConscience
    CIRIS_OBSERVATION_UPDATED_STATUS: Optional[str] = Field(
        default=None, description="New observation that arrived during processing"
    )
    original_action: Optional[JSONDict] = Field(
        default=None, description="Original action payload evaluated by conscience"
    )
    thought_depth_triggered: Optional[bool] = Field(
        default=None, description="Whether the thought depth guardrail triggered"
    )
    updated_status_detected: Optional[bool] = Field(
        default=None, description="Whether the updated status conscience detected changes"
    )
    action_sequence_triggered: Optional[bool] = Field(
        default=None, description="Whether the action sequence conscience blocked a repeated SPEAK"
    )

    model_config = ConfigDict(defer_build=True, extra="forbid")


__all__ = [
    "ObjectionType",
    "VetoChange",
    "VetoDischarge",
    "VetoObjection",
    "ConscienceStatus",
    "EntropyCheckResult",
    "CoherenceCheckResult",
    "OptimizationVetoResult",
    "EpistemicHumilityResult",
    "EpistemicData",
    "ConscienceCheckResult",
]
