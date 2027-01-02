"""
Audit API response schemas - fully typed replacements for Dict[str, Any].
"""

from datetime import datetime
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from ciris_engine.schemas.types import JSONDict


class AuditContext(BaseModel):
    """Structured audit context information."""

    model_config = ConfigDict(defer_build=True)

    entity_id: Optional[str] = Field(None, description="Entity being audited")
    entity_type: Optional[str] = Field(None, description="Type of entity")
    operation: Optional[str] = Field(None, description="Operation performed")
    description: Optional[str] = Field(None, description="Human-readable description")
    request_id: Optional[str] = Field(None, description="Request ID")
    correlation_id: Optional[str] = Field(None, description="Correlation ID")
    user_id: Optional[str] = Field(None, description="User who triggered action")
    ip_address: Optional[str] = Field(None, description="IP address if applicable")
    user_agent: Optional[str] = Field(None, description="User agent if applicable")
    result: Optional[str] = Field(None, description="Operation result")
    error: Optional[str] = Field(None, description="Error message if failed")
    outcome: Optional[str] = Field(None, description="Action outcome (success, failure, etc.)")
    metadata: Optional[JSONDict] = Field(None, description="Additional metadata")


class EntryVerification(BaseModel):
    """Audit entry verification details."""

    model_config = ConfigDict(defer_build=True)

    signature_valid: Optional[bool] = Field(None, description="Whether signature is valid; null: not checked")
    hash_chain_valid: Optional[bool] = Field(None, description="Whether hash chain is intact; null: not checked")
    verified_at: Optional[datetime] = Field(None, description="When verification occurred; null: not checked")
    verifier: str = Field("system", description="Who performed verification")
    algorithm: str = Field("sha256", description="Hash algorithm used")
    previous_hash_match: Optional[bool] = Field(None, description="Whether previous hash matches")


_CHECKED = (
    "This agent checks entries against the signed chain, so `integrity_valid: true` means intact. Agents before 3.1.0 "
    "do not send it, and their `true` was never checked"
)


class AuditEntryResponse(BaseModel):
    """An entry of the audit trail."""

    id: str = Field(..., description="Audit entry ID")
    action: str = Field(..., description="Action performed")
    actor: str = Field(..., description="Who performed the action")
    timestamp: datetime = Field(..., description="When action occurred")
    context: AuditContext = Field(..., description="Action context")
    signature: Optional[str] = Field(None, description="Cryptographic signature")
    hash_chain: Optional[str] = Field(None, description="Previous hash for chain")
    storage_sources: List[str] = Field(
        default_factory=list,
        description="Where the agent's store has it: in the signed chain (`chain`), in the `graph`",
    )
    integrity_valid: Optional[bool] = Field(
        None,
        description="true: this read checked the entry against the signed chain and it is intact; false: it is not, "
        "see integrity_warnings; null: not checked, as for an entry the chain does not hold",
    )
    integrity_warnings: List[str] = Field(default_factory=list, description="Integrity issues detected")

    @field_serializer("timestamp")
    def serialize_timestamp(self, timestamp: datetime, _info: Any) -> Optional[str]:
        return timestamp.isoformat() if timestamp else None


class AuditEntryDetailResponse(BaseModel):
    """Detailed audit entry with verification info."""

    entry: AuditEntryResponse = Field(..., description="The audit entry")
    verification: Optional[EntryVerification] = Field(None, description="Entry verification status")
    chain_position: Optional[int] = Field(None, description="Position in audit chain")
    next_entry_id: Optional[str] = Field(None, description="Next entry in chain")
    previous_entry_id: Optional[str] = Field(None, description="Previous entry in chain")
    integrity_checked: bool = Field(True, description=_CHECKED)


class AuditEntriesResponse(BaseModel):
    """List of audit entries."""

    entries: List[AuditEntryResponse] = Field(..., description="Audit entries")
    total: int = Field(..., description="Total matching entries")
    offset: int = Field(0, description="Results offset")
    limit: int = Field(100, description="Results limit")
    integrity_checked: bool = Field(True, description=_CHECKED)
    cohort_scoped: bool = Field(
        False,
        description=(
            "Whether this list was narrowed to one circle. It is not, and the route takes no such filter: the trail "
            "is the assistant's own record of what it did, one list. A page that shows it under several circles "
            "shows the same list each time (CIRISAgent#1205)"
        ),
    )


class AuditExportResponse(BaseModel):
    """The audit trail as one text."""

    format: str = Field(..., description="Export format")
    total_entries: int = Field(..., description="Total entries exported")
    export_data: str = Field(..., description="The entries, in that format")
