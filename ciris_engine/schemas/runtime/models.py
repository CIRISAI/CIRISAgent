"""
Core models for CIRIS Trinity Architecture.

Task and Thought are the fundamental units of agent processing.
NO Dict[str, Any] - everything is typed.
"""

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.types import JSONDict

from ciris_engine.schemas.services.authority_core import WARole

from .enums import TaskOrigin, TaskStatus, ThoughtStatus, ThoughtType
from .task_envelope import TaskEnvelope
from .tool_rule import ToolRule
from .veto_record import VetoRecordEntry

#: A ticket id the record may repeat: the store's identifier shape, nothing else.
_TICKET_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class ImageContent(BaseModel):
    """
    Image content for multimodal tasks.

    Supports both base64-encoded images and URLs for native vision processing.
    Used by adapters to attach images to tasks that flow through the pipeline
    to DMAs and ultimately to vision-capable LLMs.
    """

    source_type: Literal["base64", "url"] = Field(..., description="How image is stored")
    data: str = Field(..., description="Base64 data or URL")
    media_type: str = Field(default="image/jpeg", description="MIME type: image/jpeg, image/png, image/gif, image/webp")
    filename: Optional[str] = Field(default=None, description="Original filename if available")
    size_bytes: Optional[int] = Field(default=None, description="File size in bytes for tracking")

    model_config = ConfigDict(extra="forbid", defer_build=True)

    def to_data_url(self) -> str:
        """Convert to data URL format for LLM APIs."""
        if self.source_type == "url":
            return self.data
        return f"data:{self.media_type};base64,{self.data}"


class WAAuthorization(BaseModel):
    """A Wise Authority's verified approval, carried by the task it authorizes.

    Issued only by ``WiseAuthorityService.resolve_deferral`` on the guidance
    task it creates, and only when the approval's signature VERIFIED (#944).
    An unsigned legacy resolution or a refusal carries no grant. It is read at
    dispatch into ``DispatchContext.wa_authorized`` for every thought of that
    one task, which is what lets a WA-approved identity change (MEMORIZE /
    FORGET to IDENTITY scope) go through. No other task inherits it.
    """

    wa_id: str = Field(..., description="The Wise Authority that approved")
    deferral_id: str = Field(..., description="The deferral whose approval this is")
    granted_at: str = Field(..., description="ISO-8601 time the approval was applied")
    guidance: str = Field("", description="The change the Wise Authority approved, in its own words")
    response_attestation_id: Optional[str] = Field(
        None,
        description=(
            "The approved deferral:response:approved:v1 row, signed with the Wise Authority's own key "
            "(CIRISAgent#1316). Where the node authors deferral rows, an identity amendment needs it: the "
            "amendment row cites it, and the node refuses an amendment it does not authorize. None on a "
            "node without rows, and on grants stored before #1316."
        ),
    )
    request_attestation_id: Optional[str] = Field(
        None,
        description=(
            "The deferral:request:v1 row this approval answers (CIRISAgent#1316). The amendment row names it, "
            "so the node can check the approval answers THIS agent's deferral. None where response_attestation_id is."
        ),
    )
    amendment_text: Optional[str] = Field(
        None,
        description=(
            "The exact identity amendment the Wise Authority approved (CIRISAgent#1366 F1). An identity-scope "
            "MEMORIZE in this task writes these bytes, never the model's wording. None: the approval approves no "
            "identity change, and no amendment lands (Eric, 2026-11-18: no legacy grace)."
        ),
    )
    amendment_sha256: Optional[str] = Field(
        None, description="sha256 (lowercase hex) of amendment_text, as the signed resolution committed to it"
    )
    proposed_amendment: Optional[str] = Field(
        None,
        description=(
            "The text the agent's deferral proposed (#1366). Differs from amendment_text when the Wise Authority "
            "edited it; the edited text is what the consciences review, and it needs its own M-1 justification."
        ),
    )
    m1_justification: Optional[str] = Field(
        None,
        description="The deferral's M-1 (Adaptive Coherence) justification of proposed_amendment, as the WA saw it",
    )
    amendment_tool_rule: Optional[ToolRule] = Field(
        None,
        description=(
            "The tool rule the Wise Authority set on approve, signed with amendment_text (amendment_sha256 commits "
            "to it). Written with the amendment; once verified, tasks are issued without the tools it removes"
        ),
    )
    identity_change_kind: Optional[str] = Field(
        None, description="amendment | reapproval: what the deferral proposed (schemas.api.wa.IdentityChangeKind)"
    )
    wa_role: Optional[WARole] = Field(
        None,
        description=(
            "The resolving Wise Authority's role, read from its certificate when the approval was applied. None "
            "when the certificate was not found: the role is then not verified."
        ),
    )
    verification: Literal["verified"] = Field(
        "verified",
        description="Only a verified approval can be represented; unsigned or failed ones grant nothing",
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)


class VerifiedSender(BaseModel):
    """Who sent the message that created a task, as the adapter verified it (#1366 item 5, #1365).

    Built by the observer from the adapter's own fields, never from message
    text. The model used to see the sender only as ``@display-name (ID: …,
    role: …)`` inside the observation text, and on v2.21.0 two consciences
    read the display name as the identity and overturned a correct
    ID-mismatch refusal. This record keeps the three apart:

    - ``user_id``: the id the adapter's authentication (or platform) attached.
    - ``role``: the role the adapter's authentication verified (the API's
      ``AuthContext.role``); None where the adapter does not verify roles.
      Never inferred: the ``wa-`` prefix every minted user id carries is not
      a role.
    - ``self_chosen_display_name``: the name the sender chose. Kept only so it
      can be labelled as not identity.

    Not :class:`RequesterAuthorization`: that record floors an unknown role to
    OBSERVER for the envelope, and a prompt has to be able to say "not
    verified" instead.
    """

    user_id: Optional[str] = Field(None, description="Sender id as the adapter verified it")
    role: Optional[UserRole] = Field(
        None, description="Sender role from the adapter's authentication; None when the adapter does not verify roles"
    )
    source: str = Field(
        "unverified",
        description=(
            "What vouches for the id and role: '<adapter>_auth' (e.g. 'api_auth') when the role came from "
            "authentication, the adapter name when only the platform id is known, 'unverified' otherwise"
        ),
    )
    self_chosen_display_name: Optional[str] = Field(
        None, description="The sender's self-chosen display name. Not identity."
    )

    model_config = ConfigDict(extra="forbid", frozen=True, defer_build=True)


class TaskContext(BaseModel):
    """Typed context for tasks."""

    channel_id: Optional[str] = Field(None, description="Channel where task originated")
    user_id: Optional[str] = Field(None, description="User who created task")
    correlation_id: str = Field(..., description="Correlation ID for tracing")
    parent_task_id: Optional[str] = Field(None, description="Parent task if nested")
    agent_occurrence_id: str = Field(default="default", description="Runtime occurrence ID that owns this task")
    preferred_language: Optional[str] = Field(
        None,
        description=(
            "ISO 639-1 language code for the agent's working language on this "
            "task. When present, takes priority over user/system defaults in "
            "the localization chain. Set by adapters from the originating "
            "channel/user metadata (e.g. MessageContext.metadata.language)."
        ),
    )
    envelope: Optional[TaskEnvelope] = Field(
        None,
        description=(
            "Task-scoped authorization envelope (CIRISAgent#938). Issued at task "
            "creation from outside the reasoning loop and bound to this task id; "
            "its lifetime is the task's. None means DENY to a future tool gate — "
            "never 'unconstrained'. Nothing enforces it in Phase 1."
        ),
    )

    wa_authorization: Optional[WAAuthorization] = Field(
        None,
        description=(
            "Set only on a guidance task created from a VERIFIED Wise Authority "
            "approval. Dispatch reads it into DispatchContext.wa_authorized. None "
            "means no WA authorization."
        ),
    )
    verified_sender: Optional[VerifiedSender] = Field(
        None,
        description=(
            "The sender of the message that created this task, as the adapter verified it "
            "(#1366 item 5). None for tasks not created from a message."
        ),
    )
    origin: Optional[TaskOrigin] = Field(
        None,
        description=(
            "Who created the task, set by the creating code (#1366). None on records written before the field "
            "existed, and never read as an engine origin."
        ),
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)


class TaskOutcome(BaseModel):
    """Typed outcome for completed tasks."""

    status: str = Field(..., description="Final status: success, partial, failure")
    summary: str = Field(..., description="Human-readable summary")
    actions_taken: List[str] = Field(default_factory=list, description="Actions performed")
    memories_created: List[str] = Field(default_factory=list, description="Memory node IDs created")
    errors: List[str] = Field(default_factory=list, description="Errors encountered")

    model_config = ConfigDict(extra="forbid", defer_build=True)


class ThoughtContext(BaseModel):
    """Typed context for thoughts."""

    task_id: str = Field(..., description="Parent task ID")
    channel_id: Optional[str] = Field(None, description="Channel where thought operates")
    round_number: int = Field(0, description="Processing round")
    depth: int = Field(0, description="Ponder depth (max 7)")
    parent_thought_id: Optional[str] = Field(None, description="Parent thought if pondering")
    correlation_id: str = Field(..., description="Correlation ID")
    agent_occurrence_id: str = Field(default="default", description="Runtime occurrence ID (inherited from task)")
    preferred_language: Optional[str] = Field(
        None,
        description=(
            "ISO 639-1 language code for the agent's working language on this "
            "thought. Inherited from the parent task's preferred_language at "
            "thought creation time. Top of the localization chain."
        ),
    )
    verified_sender: Optional[VerifiedSender] = Field(
        None,
        description=(
            "The sender of the message THIS thought answers, as the adapter verified it (#1366 item 5). "
            "Per message, not per task: a message coalesced onto a channel's active task carries its own "
            "sender here, so it is never rendered under the task creator's verified identity. None means "
            "the thought answers the message that created its task (TaskContext.verified_sender applies)."
        ),
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)


#: The closed set of failure classes a FinalAction may carry: the tool bus's own execution statuses for a call
#: that did not succeed, and ``exception`` for a handler that raised. Enum values, never translated.
ACTION_FAILURE_CLASSES = frozenset({"unauthorized", "not_found", "timeout", "failed", "exception"})


class FinalAction(BaseModel):
    """Typed final action from thought processing."""

    action_type: str = Field(..., description="Action type chosen")
    action_params: JSONDict = Field(..., description="Action parameters (will be typed per action)")
    reasoning: str = Field(..., description="Why this action was chosen")
    outcome: Optional[str] = Field(
        None,
        description=(
            "What the action produced, as its handler reported it (a tool's result summary). "
            "Read back into later follow-ups' action record, so the next round knows what ran."
        ),
    )
    tool_result: Optional[str] = Field(
        None,
        description=(
            "What a TOOL action's call returned (its result data), as indented JSON cut at the enrichment bound. "
            "Untrusted tool bytes: shown to IRIS-G and IRIS-F as a tool_output segment apart from the record, never to "
            "IRIS-V (policy v8)"
        ),
    )
    failure_class: Optional[str] = Field(
        None,
        description=(
            "Why a failed action failed, as a closed engine value (ACTION_FAILURE_CLASSES), never free text: "
            "the one part of a failure the input-ablated consciences may be shown (CIRISAgent#1398)"
        ),
    )
    ticket_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Ids of tickets the action filed, from the tool handler's effect refs (EffectKind.TICKET). "
            "Shown in the consciences' factual record so a true 'filed PROP-…' claim is checkable (RATCHET M4 #2)"
        ),
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)

    @field_validator("ticket_ids", mode="before")
    @classmethod
    def _id_shaped(cls, v: object) -> List[str]:
        """Only id-shaped values: a ticket id is the store's identifier, never prose."""
        if not isinstance(v, list):
            return []
        return [str(x) for x in v if isinstance(x, str) and _TICKET_ID.match(x)][:8]

    @field_validator("failure_class", mode="before")
    @classmethod
    def _closed_failure_class(cls, v: object) -> Optional[str]:
        """Anything outside the closed set is dropped: this value is rendered into system-trusted prompt text."""
        return v if isinstance(v, str) and v in ACTION_FAILURE_CLASSES else None


class Task(BaseModel):
    """Core task object - the unit of work.

    The Task is the record of truth for `preferred_language`. Every Thought
    derived from this task inherits `preferred_language` directly. The same
    value is also mirrored on `context.preferred_language` so the localization
    helper finds it via either path.
    """

    task_id: str = Field(..., description="Unique task identifier")
    channel_id: str = Field(..., description="Channel where task originated/reports to")
    agent_occurrence_id: str = Field(default="default", description="Runtime occurrence ID that owns this task")
    description: str = Field(..., description="What needs to be done")
    status: TaskStatus = Field(default=TaskStatus.PENDING)
    priority: int = Field(default=0, ge=0, le=10, description="Priority 0-10")
    created_at: str = Field(..., description="ISO8601 timestamp")
    updated_at: str = Field(..., description="ISO8601 timestamp")
    parent_task_id: Optional[str] = Field(None, description="Parent task for nested work")
    context: Optional[TaskContext] = Field(None, description="Task context")
    preferred_language: Optional[str] = Field(
        None,
        description=(
            "ISO 639-1 language code for the agent's working language on this "
            "task. Top of the localization chain. The Task is the record of "
            "truth — every Thought derived from this task inherits this value, "
            "and the same value is mirrored on context.preferred_language."
        ),
    )
    outcome: Optional[TaskOutcome] = Field(None, description="Outcome when complete")
    # Task signing fields
    signed_by: Optional[str] = Field(None, description="Identity reference of the key that signed this task")
    signature: Optional[str] = Field(
        None,
        description="Composite signature (ML-DSA-65-Ed25519, base64) of an agent-signed task, domain ciris.agent.system_task.v1",
    )
    signed_at: Optional[str] = Field(None, description="ISO8601 timestamp when signed")
    # Updated info tracking
    updated_info_available: bool = Field(
        default=False, description="Flag indicating new observation arrived for this task"
    )
    updated_info_content: Optional[str] = Field(
        None, description="New observation content that arrived after task creation"
    )
    updated_info_sender: Optional[VerifiedSender] = Field(
        None,
        description=(
            "The verified sender of updated_info_content (#1366 item 5): the coalesced message's own "
            "sender, never the task creator's. The thought that answers the update renders this one."
        ),
    )
    # Native multimodal support - images attached to task flow through to LLM
    images: List[ImageContent] = Field(
        default_factory=list, description="Images attached to this task for multimodal processing"
    )
    # The conscience vetoes raised on this task's drafts (CIRISAgent#1366 item
    # 8). Each conscience call is stateless, so without this a vetoed action
    # could pass on a later roll; every retry and follow-up thought reads it.
    veto_record: List[VetoRecordEntry] = Field(
        default_factory=list, description="Typed conscience vetoes raised on this task's drafts"
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)


class Thought(BaseModel):
    """Core thought object - a single reasoning step."""

    thought_id: str = Field(..., description="Unique thought identifier")
    source_task_id: str = Field(..., description="Task that generated this thought")
    agent_occurrence_id: str = Field(default="default", description="Runtime occurrence ID (inherited from task)")
    channel_id: Optional[str] = Field(None, description="Channel where thought operates")
    thought_type: ThoughtType = Field(default=ThoughtType.STANDARD)
    status: ThoughtStatus = Field(default=ThoughtStatus.PENDING)
    created_at: str = Field(..., description="ISO8601 timestamp")
    updated_at: str = Field(..., description="ISO8601 timestamp")
    round_number: int = Field(0, ge=0, description="Processing round")
    content: str = Field(..., description="Thought content/reasoning")
    context: Optional[ThoughtContext] = Field(None, description="Thought context")
    thought_depth: int = Field(0, ge=0, le=7, description="Pondering depth")
    ponder_notes: Optional[List[str]] = Field(None, description="Notes from pondering")
    parent_thought_id: Optional[str] = Field(None, description="Parent if pondering")
    final_action: Optional[FinalAction] = Field(None, description="Action chosen")
    # Native multimodal support - images inherited from source task
    images: List[ImageContent] = Field(
        default_factory=list, description="Images from source task for multimodal processing"
    )
    preferred_language: Optional[str] = Field(
        None,
        description=(
            "ISO 639-1 language code for the agent's working language on this "
            "thought. Copied from the parent Task's preferred_language at "
            "thought creation time, and propagated to follow-up thoughts. "
            "Mirrored on context.preferred_language; the localization helper "
            "finds it via either path."
        ),
    )

    model_config = ConfigDict(extra="forbid", defer_build=True)


__all__ = [
    "ImageContent",
    "Task",
    "Thought",
    "TaskContext",
    "VerifiedSender",
    "TaskOutcome",
    "ThoughtContext",
    "FinalAction",
]
