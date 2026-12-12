"""The conditions holding an agent, as one typed list.

An owner's emergency stop, an owner's pause, an accord halt and an unclaimed
node are separate states with separate records and separate ways out. This is
the one shape they are REPORTED in (``GET /v1/agent/conditions``) and the one
id a refusal carries, so a refused request and the status read name the same
thing. Reporting them together merges nothing: each keeps its own latch.
"""

from datetime import datetime
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class AgentConditionKind(str, Enum):
    """Stable ids. The strongest first: a stop holds everything a pause holds, and more."""

    STOPPED_BY_OWNER = "stopped_by_owner"
    PAUSED = "paused"
    HALTED = "halted"
    SETUP_INCOMPLETE = "setup_incomplete"


class AgentCondition(BaseModel):
    """One condition in force."""

    model_config = ConfigDict(frozen=True)

    kind: AgentConditionKind = Field(..., description="Which condition")
    since: datetime = Field(..., description="When it began (UTC)")
    by: Optional[str] = Field(
        None,
        description="An identity reference, a user id or a role word; never a display name. Null for the owner's "
        "stop and pause when the reader is not the owner.",
    )
    reason: Optional[str] = Field(
        None, description="The reason given with it, if any. Null for the owner's stop and pause to a non-owner."
    )


class AgentConditions(BaseModel):
    """Every condition in force, and a revision that only grows (across restarts too)."""

    model_config = ConfigDict(frozen=True)

    revision: int = Field(..., ge=0, description="Grows by one each time the list is seen to differ")
    agent: Optional[str] = Field(
        None,
        description="This agent's own key reference (ckt URN): the value a RESUME names as target_agent_id. Null "
        "only when the engine is not up.",
    )
    conditions: List[AgentCondition] = Field(default_factory=list, description="Empty when nothing holds the agent")


class AgentConditionRefusal(BaseModel):
    """The body of a request refused because a condition holds: ``{"detail": {...}}``."""

    kind: AgentConditionKind = Field(..., description="The condition that refused it")
    message: str = Field(..., description="One fixed sentence for the kind")
    since: datetime = Field(..., description="When the condition began (UTC)")


class EmergencyResumeStatus(BaseModel):
    """What happened to a RESUME command."""

    command_received: datetime = Field(..., description="When the command was received")
    command_verified: bool = Field(..., description="Whether the composite signature and the signer's seat verified")
    resumed_at: Optional[datetime] = Field(None, description="When the stop record was cleared")
    processor_resumed: bool = Field(False, description="False when another condition (a pause, a halt) still holds it")
    conditions: AgentConditions = Field(..., description="The conditions in force after the resume")
