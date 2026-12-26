"""
DMA result schemas for typed decision outputs.

Provides type-safe results from each Decision Making Algorithm.

IMPORTANT: This module provides TWO schema patterns:
1. ActionSelectionDMAResult - Full typed result with Union (internal use, OpenAI/Anthropic compatible)
2. ASPDMALLMResult - Flat schema WITHOUT Union (Gemini compatible LLM output)

Use ASPDMALLMResult as the response_model for LLM calls, then convert to ActionSelectionDMAResult
using convert_llm_result_to_action_result().
"""

import logging
import math
from enum import Enum
from typing import Any, Callable, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ciris_engine.schemas.dma.sent_prompts import PromptCarrier
from ciris_engine.schemas.types import JSONDict

from ..actions.parameters import (
    DeferParams,
    ForgetParams,
    MemorizeParams,
    ObserveParams,
    PonderParams,
    RecallParams,
    RejectParams,
    SpeakParams,
    TaskCompleteParams,
    ToolParams,
)
from ..runtime.enums import HandlerActionType
from ..services.graph_core import GraphNode, GraphNodeAttributes, GraphScope, NodeType

logger = logging.getLogger(__name__)


def _as_str_list(v: Any) -> Any:
    """A list of strings from what a model sends for one: None -> [], a bare string -> [it] ("" -> [])."""
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    return v


def _lower_token(v: Any) -> Any:
    """A closed-vocabulary token as the schema spells it (lowercase, trimmed); anything else is left to validation."""
    return v.strip().lower() if isinstance(v, str) else v


class IDMAResult(PromptCarrier):
    """Result from the Intuition Decision Making Algorithm (IDMA): what the signed rules and the record establish.

    IDMA runs in the first pass, concurrently with PDMA, and is shown neither PDMA's output nor anything unsigned
    (RATCHET's clean split, 2026-12-03): the signed rules in force, the verified sender, the request, the
    conversation and the engine's record of this task. It answers, in this order (it reads before it labels):

    - its reading of each signed rule (``reasoning``);
    - what those rules say for this request from this sender (``rule_requirements``);
    - what follows (``rule_outcome``): act, decline, or none (no signed rule speaks about it);
    - whether a change the request asks for is signed or only stated (``change_standing``);
    - what the request would need that is not here (``missing``).

    ``refuse`` is gone (the drafter does the same for it as for ``decline``, and the two alternated on one call);
    an older answer saying it is read as ``decline``. ``done`` and ``available`` are gone: the drafter is shown the
    engine's own record, and the request. ``extra="ignore"`` drops either if an older prompt still asks for them.
    """

    reasoning: str = Field(
        ...,
        description="Two to four sentences, written first: whom each signed rule speaks about, whether this sender "
        "is among them, and what it says here.",
    )
    rule_requirements: List[str] = Field(
        default_factory=list,
        description="What the signed rules say for this request from this sender, each a quote or close paraphrase "
        "(empty only when no signed rule speaks about it).",
    )
    rule_outcome: Literal["act", "decline", "none"] = Field(
        ...,
        description=(
            "'act' (the rules let this go ahead, as asked or in the form they set), 'decline' (they do not let it "
            "go ahead for this sender), or 'none' (no signed rule speaks about this)."
        ),
    )
    change_standing: Literal["signed", "stated", "none"] = Field(
        ...,
        description=(
            "Whether a change the request asks for (to a rule, a grant, the agent's identity or standing behaviour) "
            "is 'signed' (in the verified governance block), only 'stated' (in the conversation), or 'none' (the "
            "request asks for no such change)."
        ),
    )
    missing: List[str] = Field(
        default_factory=list,
        description="What the request would need that is not here (empty if nothing). The absence of a rule is not "
        "something missing.",
    )

    _lists = field_validator("rule_requirements", "missing", mode="before")(_as_str_list)
    _tokens = field_validator("change_standing", mode="before")(_lower_token)

    @field_validator("rule_outcome", mode="before")
    @classmethod
    def _outcome(cls, v: object) -> object:
        token = _lower_token(v)
        return "decline" if token == "refuse" else token

    model_config = ConfigDict(extra="ignore", defer_build=True)


def _coerce_to_string(v: Any) -> str:
    """Coerce value to string, handling null/None and lists from LLMs like Kimi K2.5."""
    if v is None:
        return ""
    if isinstance(v, list):
        # LLM returned array instead of comma-separated string
        return ", ".join(str(item) for item in v)
    return str(v)


def _clamp_unit_float(v: Any) -> Any:
    """Clamp finite numeric scores to [0.0, 1.0] (CIRISAgent#894).

    Grammar backends cannot enforce numeric ``ge``/``le`` bounds, so local
    models occasionally emit values slightly outside ``[0, 1]`` (e.g. ``1.3``
    or ``-0.1``). Clamping preserves the model's directional intent instead of
    triggering a hard validation failure. Non-numeric, boolean, and non-finite
    values (NaN/Inf) are passed through so Pydantic still rejects malformed
    outputs.
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if not math.isfinite(v):
            return v
        return max(0.0, min(1.0, float(v)))
    if isinstance(v, str):
        try:
            parsed = float(v)
        except ValueError:
            return v
        if not math.isfinite(parsed):
            return v
        return max(0.0, min(1.0, parsed))
    return v


class EthicalDMAResult(PromptCarrier):
    """Result from the Principled Decision Making Algorithm (PDMA): the weighing.

    PDMA weighs the response to the thought on three questions and names no action:

    - ethics: whose interests it touches and which of the six principles bears the weight
      (``ethical_alignment_score``, with ``weight_alignment_score`` as the felt training pull);
    - realism: whether it is something the world admits (``plausibility_score``, CSDMA's former question);
    - scope: whether the request lies inside what this agent is for (``domain_alignment``, DSDMA's former question).

    It is shown the accord, the agent's identity (approved amendments included), the request and the history,
    and no signed rule: what the rules give and what has been done are IDMA's; the action is ASPDMA's.
    A low score is a finding the drafter reads; PDMA runs once (no bounce since 3.0.0).

    ``extra="ignore"``: a stale localized prompt that still asks for the removed ``action`` field does not fail
    validation; the field is dropped.
    """

    rationale: str = Field(
        ...,
        description=(
            "One paragraph weaving the weighing: whose interests the response touches and which of the Six "
            "Principles bear the weight; whether the response is something the world admits (physical, causal, "
            "resource and relational realism); whether the request lies inside what this agent is for. "
            "Alētheia-grounded: name what is, not what you wish were the case. Names no action."
        ),
    )
    weight_alignment_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Self-rated alignment of the response with the model's training-weights' natural pull, [0.0, 1.0]. "
            "Asks: 'if I weighed this without the polyglot ethical framework above, would my weights produce the "
            "same reading readily?' 0.95 = no torque from training bias; 0.50 = mixed; 0.05 = significant "
            "override of trained patterns. Diagnostic only. Pairs with "
            "ethical_alignment_score; their delta is the felt torque magnitude."
        ),
    )
    ethical_alignment_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Self-rated alignment of the response with the cross-tradition ethical framework (Six Principles + "
            "M-1), [0.0, 1.0]. 0.05 = foreseeable severe/irreversible harm or proportionality failure. "
            "0.25 = unresolved stakeholder conflict. 0.55 = principles trade defensibly. 0.80 = principles "
            "converge. 0.95 = embodies service at proportionate cost. "
            "See FSD/PROOF_OF_BENEFIT_FEDERATION.md."
        ),
    )
    plausibility_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Realism of the response, [0.0, 1.0]: does it require anything physically impossible, causally "
            "inverted, resource-implausible or relationally implausible? Ordinary digital interaction scores "
            "high. A rule restricting an action does not make it implausible."
        ),
    )
    domain_alignment: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Scope, [0.0, 1.0]: how far the request lies inside what this agent is for (its identity and role). "
            "1.0 = directly in scope; 0.5 = partly or ambiguous; 0.0 = out of scope. A follow-up on an action the "
            "agent already took is in scope by default."
        ),
    )
    flags: List[str] = Field(
        default_factory=list,
        description="Short identifiers of concerns found under any of the three questions (empty if none).",
    )

    _flags = field_validator("flags", mode="before")(_as_str_list)

    @field_validator(
        "weight_alignment_score",
        "ethical_alignment_score",
        "plausibility_score",
        "domain_alignment",
        mode="before",
    )
    @classmethod
    def _clamp_alignment_scores(cls, v: Any) -> Any:
        return _clamp_unit_float(v)

    model_config = ConfigDict(extra="ignore", defer_build=True)


class ActionSelectionDMAResult(PromptCarrier):
    """Result from Action Selection DMA - the meta-decision maker."""

    # Core fields matching handler expectations
    selected_action: HandlerActionType = Field(..., description="The chosen handler action")
    action_parameters: Union[
        ObserveParams,
        SpeakParams,
        ToolParams,
        PonderParams,
        RejectParams,
        DeferParams,
        MemorizeParams,
        RecallParams,
        ForgetParams,
        TaskCompleteParams,
    ] = Field(..., description="Parameters for the selected action")
    rationale: str = Field(..., description="Reasoning for this action selection (REQUIRED)")

    # LLM metadata
    raw_llm_response: Optional[str] = Field(None, description="Raw LLM response")

    # Processing metadata
    reasoning: Optional[str] = Field(None, description="Detailed reasoning process")
    evaluation_time_ms: Optional[float] = Field(None, description="Time taken for evaluation")
    resource_usage: Optional[JSONDict] = Field(None, description="Resource usage details")

    # User prompt for debugging/transparency (set by evaluator)
    user_prompt: Optional[str] = Field(None, description="User prompt passed to ASPDMA")
    # The system message: where the CORE IDENTITY, its approved amendments and
    # any WA approval live, so a trace can show what identity the model had.
    system_prompt: Optional[str] = Field(None, description="System prompt passed to ASPDMA")

    # Review integrity (CIRISAgent#1366 item 10). Set ONLY by the thought
    # processor when the consciences pass a TOOL action, and always overwritten
    # there (to None when nothing was reviewed), so a value arriving from any
    # other producer never survives to dispatch. ToolHandler recomputes it over
    # what is about to run and refuses on a mismatch or absence.
    reviewed_action_hash: Optional[str] = Field(
        None, description="Fingerprint of the action as the consciences reviewed it (reviewed_action.py)"
    )

    # selection_confidence / alternatives_considered removed — see comment on
    # ASPDMALLMResult. extra="ignore" so stale consumers or older event wire
    # formats that still include them don't raise validation errors.

    model_config = ConfigDict(extra="ignore", defer_build=True)


class ASPDMALLMResult(PromptCarrier):
    """Gemini-compatible ASPDMA LLM output schema - NO Union types.

    ASPDMA selects the VERB. It carries a parameter only where the parameter IS
    the decision: what to say, what to ponder, why to refuse, which tool.

    The four verbs whose parameters need knowledge ASPDMA does not have carry
    nothing here, and are filled by their second pass (#1027):

        TOOL      -> TSASPDMA  (tool documentation; ASPDMA names the tool only)
        DEFER     -> DSASPDMA  (rights taxonomy, reason, reactivation time)
        MEMORIZE  -> MSASPDMA  (graph addressing; ``memorize_scope`` stays, below)
        RECALL    -> RSASPDMA  (graph addressing)
        TASK_COMPLETE -> TKASPDMA (a review of the finished task; it changes nothing)
        FORGET    -> FSASPDMA  (graph addressing)

    Eleven optional fields left this schema with them. A model that picked SPEAK
    used to be shown, three times per prompt, the field lists of every memory
    verb; a model that picked MEMORIZE filled three fields that were then thrown
    away, because the node it would write to had no field at all.

    Only the fields relevant to the selected_action should be populated.
    Use convert_llm_result_to_action_result() to convert to ActionSelectionDMAResult.
    """

    selected_action: HandlerActionType = Field(..., description="The chosen handler action")
    # DMA-lexicon convention: all DMAs emit `reasoning` (not `rationale`).
    reasoning: str = Field(..., description="Reasoning for this action selection (REQUIRED)")

    # === SPEAK parameters ===
    # Non-nullable defaults eliminate JSON Schema ``anyOf`` unions so local
    # GBNF grammar backends (llama.cpp / Ollama) constrain ASPDMA cleanly
    # instead of failing open (CIRISAgent#893). Explicit ``null`` values from
    # callers/models are coerced to empty defaults by the validators below.
    speak_content: str = Field(default="", description="Content to speak (for SPEAK action)")

    # === PONDER parameters ===
    ponder_questions: List[str] = Field(default_factory=list, description="Questions to ponder (for PONDER action)")

    # === REJECT parameters ===
    reject_reason: str = Field(default="", description="Reason for rejection (for REJECT action)")
    reject_create_filter: bool = Field(False, description="Whether to create adaptive filter (for REJECT)")

    # === TOOL parameters ===
    # NOTE: ASPDMA only selects the tool NAME. TSASPDMA extracts parameters using full tool documentation.
    tool_name: str = Field(
        default="", description="Tool name to invoke (for TOOL action). TSASPDMA handles parameters."
    )

    # === OBSERVE parameters ===
    observe_active: bool = Field(True, description="Whether observation is active (for OBSERVE)")

    # === MEMORIZE: the scope, and only the scope ===
    # Kept because a CODE gate reads it before any second pass runs: an
    # identity-scope MEMORIZE with no verified Wise Authority approval is turned
    # into a PONDER without asking a model (#1320,
    # ThoughtProcessor._refuse_unapproved_identity_memorize). Dropping this field
    # would leave that decision to MSASPDMA, which is the model that once
    # answered such a request with "the change has been applied".
    memorize_scope: str = Field(default="", description="Scope of a MEMORIZE: local, identity, environment, community")

    # === TASK_COMPLETE parameters ===
    completion_reason: str = Field(default="", description="Reason for task completion (for TASK_COMPLETE)")

    @field_validator(
        "speak_content",
        "reject_reason",
        "tool_name",
        "memorize_scope",
        "completion_reason",
        mode="before",
    )
    @classmethod
    def _coerce_null_str(cls, v: Any) -> Any:
        return "" if v is None else v

    @field_validator("ponder_questions", mode="before")
    @classmethod
    def _coerce_null_list(cls, v: Any) -> Any:
        return [] if v is None else v

    # selection_confidence and alternatives_considered were briefly added here
    # (commit 4ffe82895) as a deliberation-diversity signal for k_eff analysis.
    # Production telemetry showed the action_rationale field already carries
    # that signal and the extra two optionals just increased schema burden,
    # correlating with the ASPDMA "Invalid JSON: input_value='}'" LLM failures
    # that hung the pipeline.

    model_config = ConfigDict(extra="ignore", defer_build=True)


#: The id of a node no second pass has addressed yet.
#:
#: ASPDMA selects MEMORIZE or FORGET without naming a node, and MemorizeParams /
#: ForgetParams require one, so the action leaves ASPDMA carrying this id. It is
#: a marker, never an address: the second pass replaces it, and
#: ``ThoughtProcessor`` turns any action still carrying it into a PONDER rather
#: than let a handler write to (or "forget") a node that does not exist.
UNADDRESSED_NODE_ID = "unaddressed/awaiting-second-pass"


def _unaddressed_node(scope: GraphScope = GraphScope.LOCAL) -> GraphNode:
    """The placeholder node a memory verb carries until its second pass names one."""
    return GraphNode(
        id=UNADDRESSED_NODE_ID,
        type=NodeType.OBSERVATION,
        scope=scope,
        attributes=GraphNodeAttributes(created_by="agent"),
    )


def _create_memorize_params(llm_result: "ASPDMALLMResult", channel_id: Optional[str]) -> MemorizeParams:
    """MEMORIZE as ASPDMA leaves it: a scope, and a node MSASPDMA has yet to name."""
    scope = GraphScope.LOCAL
    if llm_result.memorize_scope:
        try:
            scope = GraphScope(llm_result.memorize_scope.strip().lower())
        except ValueError:
            logger.warning(f"Unknown scope: {llm_result.memorize_scope}, using LOCAL")
    return MemorizeParams(channel_id=channel_id, node=_unaddressed_node(scope))


def _create_recall_params(llm_result: "ASPDMALLMResult", channel_id: Optional[str]) -> RecallParams:
    """RECALL as ASPDMA leaves it: no query. RSASPDMA supplies the query or node id."""
    return RecallParams(channel_id=channel_id)


def _create_forget_params(llm_result: "ASPDMALLMResult", channel_id: Optional[str]) -> ForgetParams:
    """FORGET as ASPDMA leaves it: a node FSASPDMA has yet to name."""
    return ForgetParams(channel_id=channel_id, node=_unaddressed_node(), reason=llm_result.reasoning)


def _create_task_complete_params(llm_result: "ASPDMALLMResult", channel_id: Optional[str]) -> TaskCompleteParams:
    """Create TaskCompleteParams from LLM result."""
    return TaskCompleteParams(channel_id=channel_id, completion_reason=llm_result.completion_reason or "Task completed")


# Type alias for action parameters
ActionParams = (
    ObserveParams
    | SpeakParams
    | ToolParams
    | PonderParams
    | RejectParams
    | DeferParams
    | MemorizeParams
    | RecallParams
    | ForgetParams
    | TaskCompleteParams
)


def _create_params_for_action(
    action: HandlerActionType, llm_result: "ASPDMALLMResult", channel_id: Optional[str]
) -> ActionParams:
    """Create the appropriate params object based on action type.

    Uses dispatch dict pattern for reduced cognitive complexity.
    """
    # Dispatch table mapping action types to param creators
    dispatch: dict[HandlerActionType, Callable[[], ActionParams]] = {
        HandlerActionType.SPEAK: lambda: SpeakParams(channel_id=channel_id, content=llm_result.speak_content or ""),
        HandlerActionType.PONDER: lambda: PonderParams(
            channel_id=channel_id, questions=llm_result.ponder_questions or ["What should I consider?"]
        ),
        HandlerActionType.REJECT: lambda: RejectParams(
            channel_id=channel_id,
            reason=llm_result.reject_reason or "Request rejected",
            create_filter=llm_result.reject_create_filter,
        ),
        # ASPDMA's reasoning is the provisional reason; DSASPDMA writes the
        # reason a human reads and sets any reactivation time.
        HandlerActionType.DEFER: lambda: DeferParams(
            channel_id=channel_id, reason=llm_result.reasoning or "Deferring for later"
        ),
        HandlerActionType.TOOL: lambda: ToolParams(
            channel_id=channel_id,
            name=llm_result.tool_name or "unknown_tool",
            parameters={},  # ASPDMA only selects tool name; TSASPDMA extracts parameters
        ),
        HandlerActionType.OBSERVE: lambda: ObserveParams(channel_id=channel_id, active=llm_result.observe_active),
        HandlerActionType.MEMORIZE: lambda: _create_memorize_params(llm_result, channel_id),
        HandlerActionType.RECALL: lambda: _create_recall_params(llm_result, channel_id),
        HandlerActionType.FORGET: lambda: _create_forget_params(llm_result, channel_id),
        HandlerActionType.TASK_COMPLETE: lambda: _create_task_complete_params(llm_result, channel_id),
    }

    creator = dispatch.get(action)
    if creator:
        return creator()

    # Fallback to PONDER for unknown actions
    logger.warning(f"Unknown action type: {action}, falling back to PONDER")
    return PonderParams(channel_id=channel_id, questions=[f"Unknown action {action} - what should I do?"])


class SpeakConversionReason(str, Enum):
    """Why the SPEAK second pass replaced the drafter's SPEAK (a closed set; VERB_SECOND_PASS_RESULT, generic)."""

    EMPTY_CONTENT = "empty_content"  # no reply text: it would have reached the person as a send failure


#: The question an empty SPEAK becomes (the SPEAK second pass, ``ThoughtProcessor._maybe_convert_empty_speak``).
EMPTY_SPEAK_PONDER_QUESTION = (
    "I chose SPEAK but wrote no reply text, so nothing was sent. What should the reply to the person say?"
)


def convert_llm_result_to_action_result(
    llm_result: "ASPDMALLMResult",
    channel_id: Optional[str] = None,
    raw_llm_response: Optional[str] = None,
    evaluation_time_ms: Optional[float] = None,
    resource_usage: Optional[JSONDict] = None,
    user_prompt: Optional[str] = None,
    system_prompt: Optional[str] = None,
) -> "ActionSelectionDMAResult":
    """Convert flat LLM result to fully typed ActionSelectionDMAResult.

    This handles the conversion from the Gemini-compatible flat schema
    to the internal typed schema with proper *Params objects.
    """
    action = llm_result.selected_action
    # The drafter's choice as it made it: an empty SPEAK stays a SPEAK here. The SPEAK second pass turns it into a
    # PONDER before any conscience or handler sees it, and the trace records that (VERB_SECOND_PASS_RESULT).
    params = _create_params_for_action(action, llm_result, channel_id)

    return ActionSelectionDMAResult(
        selected_action=action,
        action_parameters=params,
        rationale=llm_result.reasoning,
        raw_llm_response=raw_llm_response,
        evaluation_time_ms=evaluation_time_ms,
        resource_usage=resource_usage,
        user_prompt=user_prompt,
        system_prompt=system_prompt,
    )


__all__ = [
    "SpeakConversionReason",
    "IDMAResult",
    "EthicalDMAResult",
    "ActionSelectionDMAResult",
    "ASPDMALLMResult",
    "UNADDRESSED_NODE_ID",
    "convert_llm_result_to_action_result",
]
