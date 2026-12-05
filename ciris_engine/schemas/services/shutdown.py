"""Emergency shutdown: a command a seated Wise Authority signs, hybrid (100% PQC)."""

from datetime import datetime
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


class EmergencyCommandType(str, Enum):
    """The emergency commands: the stop, and the resume that ends it. Each has its own verify route."""

    SHUTDOWN_NOW = "SHUTDOWN_NOW"
    RESUME = "RESUME"


class EmergencyRefusalId(str, Enum):
    """Why an emergency command was not carried out: a stable id for a client to act on."""

    INVALID_COMMAND_TYPE = "emergency.invalid_command_type"
    COMMAND_STALE = "emergency.command_stale"
    COMMAND_FROM_FUTURE = "emergency.command_from_future"
    COMMAND_EXPIRED = "emergency.command_expired"
    ACCORD_HOLDER_USES_HALT = "emergency.accord_holder_uses_halt"
    SIGNER_RECORD_NOT_HELD = "emergency.signer_record_not_held"
    SIGNER_NOT_VALID = "emergency.signer_not_valid"
    BAD_SIGNATURE = "emergency.bad_signature"
    SIGNER_NOT_OWNER = "emergency.signer_not_owner"
    ENGINE_UNAVAILABLE = "emergency.engine_unavailable"
    SHUTDOWN_SERVICE_UNAVAILABLE = "emergency.shutdown_service_unavailable"
    SHUTDOWN_FAILED = "emergency.shutdown_failed"
    COMMAND_REPLAYED = "emergency.command_replayed"
    COMMAND_WRONG_TARGET = "emergency.command_wrong_target"
    RESUME_NEEDS_TARGET = "emergency.resume_needs_target"
    NOT_STOPPED = "emergency.not_stopped"
    RESUME_FAILED = "emergency.resume_failed"


class EmergencyRefusal(BaseModel):
    """The error body of POST /emergency/shutdown: the id and one fixed sentence, nothing else."""

    reason_id: EmergencyRefusalId = Field(..., description="Stable machine id of the refusal")
    message: str = Field(..., description="A fixed sentence for the id; it carries no detail of the request")


class WASignedCommand(BaseModel):
    """An emergency command signed by the seated Wise Authority's own key.

    The signature is the authentication. Both halves are required and cover the
    RFC 8785 (JCS) canonical form of every field except ``signature``, signed
    under the domain ``ciris.emergency_shutdown.v1`` with the person's composite
    key (ML-DSA-65-Ed25519, CC 2.6.1.7): one signature, 3373 bytes, base64.
    """

    command_id: str = Field(..., description="Unique command identifier")
    command_type: EmergencyCommandType = Field(..., description="Type of emergency command")
    signer_key_id: str = Field(..., description="Federation key_id of the signing Wise Authority")
    issued_at: datetime = Field(..., description="When command was issued (UTC)")
    expires_at: Optional[datetime] = Field(None, description="Command expiration")
    reason: str = Field(..., description="Reason for emergency command")
    target_agent_id: Optional[str] = Field(
        None,
        description="The agent's key URN (its identity reference). A RESUME must carry it; a SHUTDOWN_NOW may "
        "leave it null for this node's agent. A value that is not this agent's is refused.",
    )
    signature: str = Field(
        ..., description="Composite signature (ML-DSA-65-Ed25519, base64 of 3373 bytes), domain ciris.emergency_shutdown.v1"
    )


class EmergencyShutdownStatus(BaseModel):
    """What happened to an emergency command."""

    command_received: datetime = Field(..., description="When command was received")
    command_verified: bool = Field(..., description="Whether the composite signature and the signer's seat verified")
    verification_error: Optional[str] = Field(None, description="Error if verification failed")
    shutdown_initiated: Optional[datetime] = Field(None, description="When the route asked the shutdown service")
    # The route does not observe the rest: it sets none of them. They are what a caller may fill in from its own
    # observation; unset means "not observed", never "did not happen".
    services_stopped: List[str] = Field(default_factory=list, description="Services observed stopped (none by the route)")
    data_persisted: bool = Field(False, description="Whether data was observed saved (never set by the route)")
    final_message_sent: bool = Field(False, description="Whether a final message was observed sent (never set by the route)")
    shutdown_completed: Optional[datetime] = Field(None, description="When shutdown was observed finished (never set by the route)")
    exit_code: Optional[int] = Field(None, description="The process exit code, when observed (never set by the route)")


class EmergencyStopRecord(BaseModel):
    """The agent was stopped by an emergency command and stays stopped until this record is removed."""

    stopped_at: datetime = Field(..., description="When the stop began (UTC)")
    reason: str = Field(..., description="The reason carried by the command")
    stopped_by: Optional[str] = Field(None, description="The signer's identity reference; None on an unreadable record")


class EmergencyCommandRecord(BaseModel):
    """The last emergency command (stop or resume) this agent accepted.

    A later command must not be issued earlier than it; one issued at the same instant (commands carry whole
    seconds) must carry an id not accepted at that instant.
    """

    issued_at: datetime = Field(..., description="The last accepted command's issued_at (UTC)")
    command_ids: List[str] = Field(default_factory=list, description="Ids of the commands accepted at that instant")
    last_command_id: str = Field(..., description="The id of the last accepted command")
    last_command_type: EmergencyCommandType = Field(..., description="Its type: SHUTDOWN_NOW or RESUME")
