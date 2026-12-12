"""
Conscience Check Context Schema.

Provides typed context for conscience check operations, replacing Dict[str, Any].
"""

from typing import Any, Optional

from ciris_engine.schemas.runtime.models import VerifiedSender, WAAuthorization
from ciris_engine.schemas.runtime.veto_record import VetoRecordEntry
from pydantic import BaseModel, ConfigDict, Field


class ConscienceCheckContext(BaseModel):
    """Context for conscience check operations.

    This schema replaces Dict[str, Any] context parameters in conscience checks,
    providing type safety while maintaining flexibility for additional context data.
    """

    # Core context - thought being evaluated
    thought: Any = Field(..., description="Thought being evaluated (Thought object)")

    # Optional context fields
    task: Optional[Any] = Field(None, description="Associated task if available (Task object)")
    round_number: Optional[int] = Field(None, description="Current processing round number")
    system_snapshot: Optional[Any] = Field(None, description="System state snapshot (SystemSnapshot object)")

    # Upstream DMA outputs that every conscience should be able to read when
    # forming its judgment. These are populated from the DMA chain BEFORE
    # conscience execution — they are inputs to the conscience layer, not
    # outputs of it.
    #
    # idma_result gives the conscience IDMA's reading for this thought: what
    # the signed rules in force give this sender for this request
    # (rule_outcome, rule_requirements), whether a requested change is signed
    # or only stated (change_standing), what has run (done) and what is
    # missing. A conscience can cross-reference its own judgment against it.
    idma_result: Optional[Any] = Field(
        None, description="IDMAResult from the first pass (rule outcome, requirements, change standing, record)"
    )

    # The thought's deadline (ciris_engine.logic.config.llm_budget.Deadline,
    # CIRISAgent#1186): set once when the thought starts processing, so each
    # conscience LLM attempt is clamped to what is left of it rather than
    # getting a fresh budget. A runtime clock object, not data: excluded from
    # serialisation. Typed Any because schemas must not import the logic
    # layer; consumers read it through conscience.core.deadline_of(), which
    # accepts only a real Deadline. None -> static per-try x attempts.
    deadline: Optional[Any] = Field(
        None, exclude=True, description="Thought Deadline (llm_budget.Deadline) the conscience stage spends from"
    )

    # The verified Wise Authority approval the thought's task carries, if any
    # (WiseAuthorityService.resolve_deferral). A conscience judging an approved
    # change has to know the review already happened (formatters/wa_approval.py).
    wa_authorization: Optional[WAAuthorization] = Field(
        None, description="Verified WA approval carried by the thought's task"
    )

    # The agent's identity (IdentityData or its dict form), read from the same
    # system snapshot the DMAs read, approved amendments included. Every
    # conscience renders it with the DMAs' one identity block
    # (formatters.identity.format_core_identity_block), so a conscience judges
    # the agent as it is now, not as it was before an approved amendment.
    agent_identity: Optional[Any] = Field(None, description="Agent identity from the system snapshot")

    # Set by the SYSTEM when it re-reviews an evidence objection (#1366 item 9):
    # trusted governance exists that the objecting conscience was not shown, so
    # it is attached (the verified WA governance block) and that conscience
    # judges once more. Never set from drafter or message text.
    attached_evidence: bool = Field(
        False, description="The verified WA governance block is attached for an evidence re-review"
    )

    # The verified sender of the message the thought answers (#1366 item 5):
    # the thought's own sender when it took up a coalesced message, else the
    # task creator's. Consciences render it apart from the self-chosen display
    # name; the input-ablated pair get id and role only, and only when an
    # ID-scoped trusted rule is in force (formal/h3ere_ctxflow/context_policy.yaml).
    verified_sender: Optional[VerifiedSender] = Field(
        None, description="Verified sender of the message being answered (never the display name as identity)"
    )

    # Set by the SYSTEM when the draft repeats an action this conscience stopped earlier in the task (RATCHET
    # split_prompts.yaml variant second_look, clean split item 6): the conscience is shown its earlier objection and
    # the drafter's answer and judges again; the action is banned only if this look fails too. Set on the copy of
    # the context that conscience is given, never on the others'. Never set from drafter or message text: the
    # answer is the drafter's, labelled as such.
    second_look: Optional[VetoRecordEntry] = Field(
        None, description="The earlier veto of this same action by this conscience, for its second look"
    )
    second_look_answer: str = Field("", description="The drafter's reasoning for choosing the vetoed action again")

    # Additional context can be added via extra fields
    model_config = ConfigDict(
        extra="allow",  # Allow additional context fields
        arbitrary_types_allowed=True,  # Allow runtime objects
    )


__all__ = ["ConscienceCheckContext"]
