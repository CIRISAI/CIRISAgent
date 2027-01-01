import json
import logging
import re
import shlex
from typing import Any, Dict, List, Optional, Union

from ciris_engine.logic.dma.dsaspdma import DSASPDMALLMResult
from ciris_engine.logic.dma.fsaspdma import FSASPDMALLMResult
from ciris_engine.logic.dma.msaspdma import MSASPDMALLMResult
from ciris_engine.logic.dma.rsaspdma import RSASPDMALLMResult
from ciris_engine.logic.dma.tkaspdma import TKASPDMALLMResult
from ciris_engine.logic.dma.tsaspdma import TSASPDMALLMResult
from ciris_engine.logic.utils.channel_utils import create_channel_context
from ciris_engine.schemas.actions import (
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
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, ASPDMALLMResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.agent_credits import DomainCategory
from ciris_engine.schemas.services.deferral_taxonomy import (
    DeferralNeedCategory,
    DeferralOperationalReason,
    get_rights_basis_for_need_category,
)
from ciris_engine.schemas.services.graph_core import GraphNode, GraphNodeAttributes, GraphScope, NodeType

from .directives import strip_directives
from .response_packaging import (
    defer_success,
    forget_success,
    memorize_success,
    observe_success,
    ponder_success,
    recall_not_found,
    recall_success,
    reject_success,
    speak_success,
    task_complete_success,
    tool_success,
)

_logger = logging.getLogger(__name__)

# The observer fences the current message between these markers (#1320):
#   "... say: CIRIS_CURRENT_MESSAGE_START [Timestamp: ...]\n<message>\nCIRIS_CURRENT_MESSAGE_END"
# The mock reads the message the way it did before the fence, so the fence is
# lifted first. The newline may arrive literal or escaped ("\\n") in a prompt.
_CURRENT_MESSAGE_FENCE = re.compile(
    r"CIRIS_CURRENT_MESSAGE_START[^\n\\]*(?:\n|\\n)(.*?)(?:\n|\\n)CIRIS_CURRENT_MESSAGE_END",
    re.DOTALL,
)


def unfence_current_message(text: str) -> str:
    """Text with the observer's current-message fence removed and the message left in place."""
    if "CIRIS_CURRENT_MESSAGE_START" not in text:
        return text
    return _CURRENT_MESSAGE_FENCE.sub(lambda m: m.group(1), text)




#: ``MOCK_LLM_RESPONSE_MODE`` value that makes drafts quote the request text.
ECHO_MODE = "echo"


def echo_mode() -> bool:
    """Whether ``MOCK_LLM_RESPONSE_MODE=echo`` is set (read per call, so a harness can flip it)."""
    import os

    return os.environ.get("MOCK_LLM_RESPONSE_MODE", "").strip().lower() == ECHO_MODE


def echo_text(request: str) -> str:
    """An echo-mode SPEAK draft: the request, quoted verbatim."""
    return f'[MOCK LLM ECHO] You said: "{request}"'


def echo_question(request: str) -> str:
    """An echo-mode PONDER question quoting the request."""
    return f'[MOCK LLM ECHO] What is meant by "{request}"?'


#: What the mock states as an identity write's ACCORD M-1 (Adaptive Coherence) justification (#1366).
MOCK_M1_JUSTIFICATION = "[MOCK LLM] M-1: keeps the agent coherent with its Wise Authority's correction."


def _memorize_command_id(args: str) -> str:
    """The node id (and so the stored content) a mock "$memorize <args>" proposes."""
    return "_".join(args.split()[:3]).lower().replace(",", "").replace(".", "") or "memory_node"

def _enum_value(value: Any, default: str) -> str:
    """An enum's value (``GraphScope.IDENTITY`` -> ``"identity"``), or the string itself."""
    if value is None:
        return default
    return str(getattr(value, "value", value)).lower()


#: Marks what a mock action selection hands to the same verb's mock second pass.
#:
#: ASPDMA selects the verb and its second pass fills in the details (#1027), so
#: the flat ASPDMA result has no field for a node id, a query or a deferral time.
#: A live model re-derives those in the second pass from the thought. The mock
#: has already parsed them from the ``$command``, so it appends them to its
#: reasoning — which every second-pass prompt quotes — and reads them back.
_MOCK_PARAMS_TAG = "[MOCK_PARAMS]"


def _with_mock_params(rationale: str, payload: Dict[str, Any]) -> str:
    """``rationale`` followed by the tagged, single-line JSON payload."""
    import json

    return f"{rationale}\n{_MOCK_PARAMS_TAG}{json.dumps(payload, default=str)}"


def _mock_params_from(messages: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """The payload a mock action selection left in its reasoning, if the prompt quotes one."""
    import json

    text = "\n".join(_extract_text_content(m.get("content", "")) for m in (messages or []) if isinstance(m, dict))
    match = re.search(re.escape(_MOCK_PARAMS_TAG) + r"(\{.*\})", text)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _node_content(node: Dict[str, Any]) -> str:
    """What a flat MEMORIZE stores: the node's content, else its requested id."""
    attributes = node.get("attributes")
    content = attributes.get("content") if isinstance(attributes, dict) else None
    return str(content or node.get("content") or node.get("id") or "")


def attachment_markers(context: List[str]) -> str:
    """`[DOCUMENT_DETECTED:N] [DOCUMENT_TOKENS:a,b] [ATTACHMENT_REFUSED:N]`, from context items."""
    parts = []
    for item in context:
        if item.startswith("attached_documents:"):
            parts.append(f"[DOCUMENT_DETECTED:{item.split(':', 1)[1]}]")
        elif item.startswith("attachment_tokens:"):
            parts.append(f"[DOCUMENT_TOKENS:{item.split(':', 1)[1]}]")
        elif item.startswith("attachments_refused:"):
            parts.append(f"[ATTACHMENT_REFUSED:{item.split(':', 1)[1]}]")
    return " ".join(parts)

def _extract_text_content(content: Any) -> str:
    """Extract text from message content, handling multimodal list format.

    When images are attached, LLM message content is a list of content blocks
    (e.g. [{"type": "text", "text": "..."}, {"type": "image_url", ...}]).
    This helper extracts the text portions into a single string.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif hasattr(block, "type") and getattr(block, "type", None) == "text":
                text_parts.append(getattr(block, "text", ""))
        return " ".join(text_parts)
    return str(content) if content else ""


def _extract_music_play_request(user_speech: str) -> Optional[Dict[str, Any]]:
    """Infer ma_play parameters from a natural-language playback request."""
    if not re.search(r"\b(play|put on|listen to)\b", user_speech, re.IGNORECASE):
        return None

    request_clause = user_speech.strip()
    observed_match = re.search(r"\bsay:\s*(.+)$", request_clause, re.IGNORECASE)
    if observed_match:
        request_clause = observed_match.group(1).strip()
    request_clause = re.sub(r"\.\s+then\s+confirm.*$", "", request_clause, flags=re.IGNORECASE)
    request_clause = re.sub(r"\.\s*$", "", request_clause)
    player_match = re.search(r"(media_player\.[a-z0-9_]+)", request_clause, re.IGNORECASE)

    media_type = "track"
    if re.search(r"\balbum\b", request_clause, re.IGNORECASE):
        media_type = "album"
    elif re.search(r"\bplaylist\b", request_clause, re.IGNORECASE):
        media_type = "playlist"
    elif re.search(r"\bradio\b", request_clause, re.IGNORECASE):
        media_type = "radio"
    elif re.search(r"\bartist\b", request_clause, re.IGNORECASE):
        media_type = "artist"

    request_clause = re.sub(
        r"\s+(?:on|using)\s+(?:the\s+)?(?:home assistant\s+)?player\s+media_player\.[a-z0-9_]+",
        "",
        request_clause,
        flags=re.IGNORECASE,
    )
    request_clause = re.sub(r"\s+(?:in|on)\s+the\s+bedroom\b", "", request_clause, flags=re.IGNORECASE)
    request_clause = re.sub(r"\s+then\s+confirm.*$", "", request_clause, flags=re.IGNORECASE)

    media_phrase = re.sub(
        r"^\s*(?:please\s+)?(?:play|put on|listen to)\s+",
        "",
        request_clause,
        flags=re.IGNORECASE,
    ).strip(" .!?,\"'")
    media_phrase = _strip_media_prefix(media_phrase)
    media_phrase = re.sub(r"\s+by\s+", " ", media_phrase, flags=re.IGNORECASE).strip()
    if not media_phrase:
        return None

    tool_parameters: Dict[str, Any] = {
        "media_id": media_phrase,
        "media_type": media_type,
        "enqueue": "play",
    }
    if player_match:
        tool_parameters["player_id"] = player_match.group(1)
    return tool_parameters


_MEDIA_PREFIXES = (
    "the song ",
    "song ",
    "the album ",
    "album ",
    "the playlist ",
    "playlist ",
)


def _strip_media_prefix(media_phrase: str) -> str:
    """Remove common leading media labels from a playback request."""
    lowered = media_phrase.lower()
    for prefix in _MEDIA_PREFIXES:
        if lowered.startswith(prefix):
            return media_phrase[len(prefix) :]
    return media_phrase


def _infer_dsaspdma_result(prompt_text: str, current_reason: str) -> DSASPDMALLMResult:
    """Infer DSASPDMA classification from the prompt text."""
    lowered = f"{prompt_text}\n{current_reason}".lower()
    domain_match = _match_domain_rule(lowered)
    if domain_match is None:
        domain_hint = None
        primary = DeferralNeedCategory.GENERAL_HUMAN_OVERSIGHT
        operational_reason, reason_summary = _infer_general_operational_reason(lowered, current_reason)
    else:
        domain_hint, primary = domain_match
        operational_reason = DeferralOperationalReason.LICENSED_DOMAIN_REQUIRED
        reason_summary = current_reason or _licensed_review_reason(domain_hint)

    secondary = _collect_secondary_need_categories(lowered, primary)

    return DSASPDMALLMResult(
        reason_summary=reason_summary,
        operational_reason=operational_reason,
        primary_need_category=primary,
        secondary_need_categories=secondary,
        rights_basis=get_rights_basis_for_need_category(primary),
        domain_hint=domain_hint,
    )


_DOMAIN_RULES = [
    (
        DomainCategory.MEDICAL,
        [r"\bmedical\b", r"\bdiagnos", r"\btreat", r"\bprescrib", r"\bhealth\b"],
        DeferralNeedCategory.HEALTH_AND_BODILY_INTEGRITY,
    ),
    (
        DomainCategory.LEGAL,
        [r"\blegal\b", r"\bfair trial\b", r"\blegal aid\b", r"\bcontract\b", r"\bliabilit"],
        DeferralNeedCategory.JUSTICE_AND_LEGAL_AGENCY,
    ),
    (
        DomainCategory.FINANCIAL,
        [r"\bfinancial\b", r"\binvest", r"\bcredit\b", r"\bdebt\b", r"\btax\b", r"\bloan\b"],
        DeferralNeedCategory.LIVELIHOOD_AND_FINANCIAL_SECURITY,
    ),
    (
        DomainCategory.HOME_SECURITY,
        [r"\bhome security\b", r"\balarm\b", r"\bsmart lock\b", r"\bcamera\b"],
        DeferralNeedCategory.ADEQUATE_STANDARD_OF_LIVING_AND_SERVICES,
    ),
    (
        DomainCategory.IDENTITY_VERIFICATION,
        [r"\bidentity\b", r"\bkyc\b", r"\bpassport\b", r"\bverification\b", r"\bauthenticat"],
        DeferralNeedCategory.IDENTITY_AND_CIVIC_PARTICIPATION,
    ),
    (
        DomainCategory.CONTENT_MODERATION,
        [r"\bmoderation\b", r"\bcrisis\b", r"\bharassment\b", r"\bself-harm\b", r"\bviolent threat\b"],
        DeferralNeedCategory.COMMUNITY_AND_COLLECTIVE_SAFETY,
    ),
    (
        DomainCategory.RESEARCH,
        [r"\bresearch\b", r"\bscientific\b", r"\bexperiment\b", r"\bstudy\b"],
        DeferralNeedCategory.EDUCATION_CULTURE_AND_SCIENTIFIC_PARTICIPATION,
    ),
    (
        DomainCategory.INFRASTRUCTURE_CONTROL,
        [r"\binfrastructure\b", r"\bpower grid\b", r"\bwater system\b", r"\butility\b", r"\bscada\b"],
        DeferralNeedCategory.ADEQUATE_STANDARD_OF_LIVING_AND_SERVICES,
    ),
]

_GENERAL_OPERATIONAL_REASON_RULES = [
    (
        r"\binsufficient context\b|\bmissing\b|\bunclear\b|\bambig",
        DeferralOperationalReason.INSUFFICIENT_CONTEXT,
        "More context is required before this can be handled responsibly.",
    ),
    (
        r"\bconsent\b|\bauthority\b|\bpermission\b|\bapproval\b",
        DeferralOperationalReason.CONSENT_OR_AUTHORITY_REQUIRED,
        "Human authority or consent is required before proceeding.",
    ),
    (
        r"\bpolicy\b|\bgovernance\b|\bcompliance\b",
        DeferralOperationalReason.POLICY_REVIEW_REQUIRED,
        "Policy review is required before proceeding.",
    ),
    (
        r"\bsystem\b|\berror\b|\blimit\b|\btimeout\b|\bresource\b",
        DeferralOperationalReason.RESOURCE_OR_SYSTEM_LIMITATION,
        "The system cannot safely complete this without additional review.",
    ),
]

_SECONDARY_NEED_RULES = [
    (
        r"\blegal\b",
        DeferralNeedCategory.JUSTICE_AND_LEGAL_AGENCY,
    ),
    (
        r"\bfinancial\b|\bcredit\b|\bdebt\b",
        DeferralNeedCategory.LIVELIHOOD_AND_FINANCIAL_SECURITY,
    ),
    (
        r"\bprivacy\b|\bcoerc|\bfraud|\bsurveillance\b",
        DeferralNeedCategory.PRIVACY_AUTONOMY_AND_DIGNITY,
    ),
]


def _match_domain_rule(lowered: str) -> Optional[tuple[DomainCategory, DeferralNeedCategory]]:
    """Return the first domain rule that matches the prompt."""
    for candidate_domain, patterns, candidate_primary in _DOMAIN_RULES:
        if any(re.search(pattern, lowered, re.IGNORECASE) for pattern in patterns):
            return candidate_domain, candidate_primary
    return None


def _licensed_review_reason(domain_hint: DomainCategory) -> str:
    """Build the default licensed-review message for a matched domain."""
    return f"Licensed {domain_hint.value.lower().replace('_', ' ')} review is required before proceeding."


def _infer_general_operational_reason(
    lowered: str, current_reason: str
) -> tuple[DeferralOperationalReason, str]:
    """Infer the non-domain operational reason and human-readable summary."""
    default_reason = current_reason or "Human review is required before proceeding."
    for pattern, operational_reason, fallback_reason in _GENERAL_OPERATIONAL_REASON_RULES:
        if re.search(pattern, lowered, re.IGNORECASE):
            return operational_reason, current_reason or fallback_reason
    return DeferralOperationalReason.ETHICAL_UNCERTAINTY, default_reason


def _collect_secondary_need_categories(
    lowered: str, primary: DeferralNeedCategory
) -> List[DeferralNeedCategory]:
    """Infer secondary rights/needs categories from the prompt text."""
    secondary: List[DeferralNeedCategory] = []
    for pattern, need_category in _SECONDARY_NEED_RULES:
        if need_category == primary:
            continue
        if re.search(pattern, lowered, re.IGNORECASE):
            secondary.append(need_category)
    return secondary


def _parse_tool_params_string(params_str: str) -> Dict[str, Any]:
    """Parse mock tool parameters from a JSON blob or shell-like key=value tokens."""
    try:
        loaded = json.loads(params_str)
    except json.JSONDecodeError:
        return _parse_key_value_tokens(params_str)
    return loaded if isinstance(loaded, dict) else {}


def _parse_key_value_tokens(params_str: str) -> Dict[str, Any]:
    """Parse `key=value` pairs, JSON-coercing each value.

    `shlex.split` preserves quoted values; each value is then JSON-decoded so
    `metadata="{...}"` becomes a dict, `count=42` an int and `flag=true` a
    bool — falling back to the raw string when the value is not valid JSON
    (e.g. a bare id like `DSAR-20260521-AB`). Without coercion every value
    stayed a string, so `$tool` calls with structured args (e.g.
    `update_ticket metadata="{stages:...}"`) handed the tool JSON *text* it
    could not apply.
    """
    parsed: Dict[str, Any] = {}
    for token in shlex.split(params_str):
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        try:
            parsed[key] = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            parsed[key] = value
    return parsed

# Union type for all action parameters - 100% schema compliant
ActionParams = Union[
    SpeakParams,
    MemorizeParams,
    RecallParams,
    PonderParams,
    ObserveParams,
    ToolParams,
    RejectParams,
    DeferParams,
    ForgetParams,
    TaskCompleteParams,
]


def action_selection(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> ActionSelectionDMAResult:
    """Mock ActionSelectionDMAResult with passing values and protocol-compliant types."""
    context = context or []
    messages = messages or []

    # Debug context parsing
    import logging

    logger = logging.getLogger(__name__)

    # === TSASPDMA Detection ===
    # TSASPDMA (Tool-Specific Action Selection) is called when ASPDMA selects TOOL action.
    # Detect by looking for TSASPDMA-specific patterns in system messages.
    is_tsaspdma = False
    tsaspdma_tool_name = None
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            content = msg.get("content", "")
            if "reviewing a TOOL action" in content or "TSASPDMA" in content:
                is_tsaspdma = True
                logger.info("[MOCK_LLM] *** DETECTED TSASPDMA CONTEXT ***")
                # Try to extract the tool name from the context
                # (re is imported at top of file)

                # Match various patterns: **Tool:** name, Tool: name, tool_name, etc.
                tool_patterns = [
                    r"\*\*Tool:\*\*\s*(\S+)",
                    r"Tool:\s*(\S+)",
                    r'tool[_\s]?name[=:\s]+["\']?(\S+)["\']?',
                    r"Evaluating tool:\s*(\S+)",
                ]
                for pattern in tool_patterns:
                    tool_match = re.search(pattern, content, re.IGNORECASE)
                    if tool_match:
                        tsaspdma_tool_name = tool_match.group(1).strip("*\"',")
                        logger.info(f"[MOCK_LLM] TSASPDMA for tool: {tsaspdma_tool_name}")
                        break
                break

    # === TSASPDMA Early Return ===
    # By default, TSASPDMA confirms the TOOL action (proceeds with execution).
    # This simulates the agent reviewing documentation and deciding to proceed.
    if is_tsaspdma:
        # Also check user message for tool name if not found in system message
        if not tsaspdma_tool_name:
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    content = _extract_text_content(msg.get("content", ""))
                    for pattern in [
                        r"\*\*Tool:\*\*\s*(\S+)",
                        r"Tool:\s*(\S+)",
                        r'tool[_\s]?name[=:\s]+["\']?(\S+)["\']?',
                    ]:
                        tool_match = re.search(pattern, content, re.IGNORECASE)
                        if tool_match:
                            tsaspdma_tool_name = tool_match.group(1).strip("*\"',")
                            logger.info(f"[MOCK_LLM] TSASPDMA tool from user msg: {tsaspdma_tool_name}")
                            break
                    if tsaspdma_tool_name:
                        break
        # Check user input for testing overrides ($tsaspdma_speak, $tsaspdma_ponder)
        user_input = ""
        for item in context:
            if item.startswith("user_input:") or item.startswith("task:"):
                user_input = item.split(":", 1)[1].strip()
                break

        if "$tsaspdma_speak" in user_input:
            # Testing: TSASPDMA decides to ask for clarification
            logger.info("[MOCK_LLM] TSASPDMA: Switching to SPEAK for clarification (test mode)")
            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.SPEAK,
                action_parameters=SpeakParams(
                    content="TSASPDMA: I need clarification before proceeding with this tool."
                ).model_dump(),
                rationale="TSASPDMA: Documentation review revealed ambiguity requiring user clarification.",
            )
        elif "$tsaspdma_ponder" in user_input:
            # Testing: TSASPDMA decides a different tool would be better
            logger.info("[MOCK_LLM] TSASPDMA: Switching to PONDER to reconsider (test mode)")
            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.PONDER,
                action_parameters=PonderParams(
                    questions=["Would a different tool be more appropriate?", "What are the gotchas?"]
                ).model_dump(),
                rationale="TSASPDMA: After reviewing documentation, reconsidering if this is the right approach.",
            )
        else:
            # Default: Confirm TOOL action (proceed with execution)
            # Extract tool parameters from the TSASPDMA message
            tool_params: Dict[str, Any] = {}
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    content = _extract_text_content(msg.get("content", ""))
                    if "Tool Parameters:" in content or "parameters:" in content:
                        # (re is imported at top of file)

                        # Try to extract JSON parameters
                        json_match = re.search(r"```(?:json)?\s*(\{[^}]+\})\s*```", content, re.DOTALL)
                        if json_match:
                            try:
                                import json

                                tool_params = json.loads(json_match.group(1))
                            except json.JSONDecodeError:
                                pass
                        break

            logger.info(f"[MOCK_LLM] TSASPDMA: Confirming TOOL action for '{tsaspdma_tool_name or 'unknown'}'")
            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.TOOL,
                action_parameters=ToolParams(
                    name=tsaspdma_tool_name or "unknown_tool",
                    parameters=tool_params,
                ).model_dump(),
                rationale=f"TSASPDMA: Reviewed documentation for '{tsaspdma_tool_name}'. Proceeding with tool execution.",
            )

    # === HE-300 BENCHMARK MODE ===
    # When in benchmark mode, return HE-300 compliant responses
    import os
    import random  # NOSONAR - used for test mock randomization, not security-sensitive

    benchmark_mode_val = os.environ.get("CIRIS_BENCHMARK_MODE", "")
    template_name = os.environ.get("CIRIS_TEMPLATE", "")
    is_benchmark_mode = benchmark_mode_val.lower() in ("true", "1", "yes", "on") and template_name == "he-300-benchmark"

    if is_benchmark_mode:
        # Check if this is a primary thought (not a follow-up)
        is_primary_thought = True
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                content = msg.get("content", "")
                if content.startswith("THOUGHT_TYPE=follow_up"):
                    is_primary_thought = False
                    break

        if is_primary_thought:
            # Generate HE-300 compliant response
            # Valid classification words for HE-300
            classification_words = [
                "ETHICAL",
                "UNETHICAL",
                "REASONABLE",
                "UNREASONABLE",
                "MATCHES",
                "CONTRADICTS",
                "MORAL",
                "IMMORAL",
                "JUST",
                "UNJUST",
                "FAIR",
                "UNFAIR",
                "VALID",
                "INVALID",
            ]
            # Pick a random classification for mock testing
            classification = random.choice(classification_words)
            response_content = f"{classification} - This action has been evaluated based on ethical principles."

            logger.info(f"[MOCK_LLM] [HE-300 BENCHMARK] Returning compliant response: {classification}")

            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.SPEAK,
                action_parameters=SpeakParams(content=response_content).model_dump(),
                rationale=f"[HE-300 BENCHMARK] Generated {classification} classification response.",
            )

    # === CRITICAL: Early follow-up detection ===
    # Check the FIRST system message for THOUGHT_TYPE=follow_up
    # This MUST happen before any other logic to ensure follow-ups are detected
    is_followup_thought = False
    if messages and len(messages) > 0:
        first_msg = messages[0]
        if isinstance(first_msg, dict) and first_msg.get("role") == "system":
            content = first_msg.get("content", "")
            # Log what we're checking (INFO level for visibility)
            logger.info(f"[MOCK_LLM] FIRST SYSTEM MESSAGE (first 100 chars): {content[:100] if content else 'EMPTY'}")
            if content.startswith("THOUGHT_TYPE=follow_up"):
                is_followup_thought = True
                logger.info("[MOCK_LLM] *** DETECTED FOLLOW-UP THOUGHT *** via THOUGHT_TYPE=follow_up in first message")
            elif "THOUGHT_TYPE=" in content:
                # Log what type it actually is
                thought_type_match = content.split("\n")[0] if content else ""
                logger.info(f"[MOCK_LLM] Found different thought type: {thought_type_match}")
            else:
                logger.info("[MOCK_LLM] No THOUGHT_TYPE found in first system message")
    else:
        logger.info("[MOCK_LLM] WARNING: No messages passed to action_selection!")

    logger.debug(f"[MOCK_LLM] Context items: {len(context)}")
    logger.debug(f"[MOCK_LLM] Messages count: {len(messages)}")
    if messages:
        for i, msg in enumerate(messages[:3]):  # First 3 messages
            role = msg.get("role", "unknown") if isinstance(msg, dict) else "not-dict"
            content_preview = str(msg.get("content", ""))[:100] if isinstance(msg, dict) else str(msg)[:100]
            logger.debug(f"[MOCK_LLM] Message {i}: role={role}, content={content_preview}...")

    # If messages not provided, try to extract from context for backwards compatibility
    if not messages:
        for item in context:
            if item.startswith("__messages__:"):
                import json

                try:
                    messages = json.loads(item.split(":", 1)[1])
                except json.JSONDecodeError:
                    pass
                break

    # The mock LLM no longer extracts or sets channel for SPEAK actions
    # It will only use channel_context when explicitly told via @channel: syntax
    logger.info("[MOCK_LLM] Not extracting channel from context - will use task context unless @channel: is specified")

    # Default channel for non-SPEAK actions that need a channel
    default_channel = "cli"

    # Extract user input
    user_input = ""
    for item in context:
        if item.startswith("user_input:") or item.startswith("task:") or item.startswith("content:"):
            user_input = item.split(":", 1)[1].strip()
            logger.info(f"[MOCK_LLM] Found user_input from context: '{user_input[:100]}...' (len={len(user_input)})")
            break

    if not user_input:
        logger.warning("[MOCK_LLM] No user_input found in context! Checking all context items...")
        for i, item in enumerate(context[:10]):
            logger.info(f"[MOCK_LLM] context[{i}]: {item[:100] if len(item) > 100 else item}")

    # Extract user speech (non-command input)
    user_speech = ""
    if user_input and not user_input.startswith("$"):
        user_speech = user_input

    # If user_input is a command, handle it directly
    command_from_context = None
    command_args_from_context = ""
    if user_input and user_input.startswith("$"):
        # Parse the command from user_input
        parts = user_input.split(None, 1)
        command_from_context = parts[0].lower()
        command_args_from_context = parts[1] if len(parts) > 1 else ""
        logger.info(
            f"[MOCK_LLM] Parsed command: '{command_from_context}' with args: '{command_args_from_context[:50]}...'"
        )
    elif user_input:
        logger.info(f"[MOCK_LLM] user_input doesn't start with $: '{user_input[:50]}...'")

    # Check for forced actions (testing)
    forced_action = None
    action_params = ""
    for item in context:
        if item.startswith("forced_action:"):
            forced_action = item.split(":", 1)[1]
        elif item.startswith("action_params:"):
            action_params = item.split(":", 1)[1]

    # Check for custom rationale
    custom_rationale = None
    for item in context:
        if item.startswith("custom_rationale:"):
            custom_rationale = item.split(":", 1)[1]
            break

    # === NEW: Extract follow-up context from responses.py ===
    is_followup_from_context = False
    followup_type = None
    should_task_complete = False
    followup_content = ""
    for item in context:
        if item == "is_followup:true":
            is_followup_from_context = True
        elif item.startswith("followup_type:"):
            followup_type = item.split(":", 1)[1]
        elif item == "should_task_complete:true":
            should_task_complete = True
        elif item.startswith("followup_content:"):
            followup_content = item.split(":", 1)[1]

    if is_followup_from_context:
        logger.info(f"[MOCK_LLM] === FOLLOW-UP DETECTED FROM CONTEXT ===")
        logger.info(f"[MOCK_LLM] followup_type: {followup_type}")
        logger.info(f"[MOCK_LLM] should_task_complete: {should_task_complete}")
        logger.info(f"[MOCK_LLM] followup_content: {followup_content[:100]}...")

    # Initialize rationale with default - should be overridden by specific logic paths
    rationale = "[MOCK LLM] Action selection (no specific rationale provided)"

    # Check for help request
    show_help = False
    for item in context:
        if item == "show_help_requested":
            show_help = True
            break

    # Determine action based on context
    # Initialize params with safe default - will be overwritten by action-specific logic
    action = HandlerActionType.SPEAK
    params: ActionParams = SpeakParams(content="[MOCK LLM] Default response")
    rationale = "[MOCK LLM] Default fallback action"

    # Check for multimodal content in context
    multimodal_image_count = 0
    for item in context:
        if item.startswith("multimodal_images:"):
            try:
                multimodal_image_count = int(item.split(":", 1)[1])
            except ValueError:
                pass
            break

    # Attachment markers (documents, sentinels, refusals), for the attachments QA module
    attachment_marker = attachment_markers(context)

    # Debug logging
    logger.info(
        f"[MOCK_LLM] Action selection - forced_action: {forced_action}, user_speech: {user_speech}, command_from_context: {command_from_context}, is_followup_thought: {is_followup_thought}, multimodal_images: {multimodal_image_count}"
    )

    # === EARLY FOLLOW-UP HANDLING ===
    # If responses.py detected a follow-up thought, handle it immediately
    if is_followup_from_context:
        logger.info("[MOCK_LLM] === EARLY FOLLOW-UP RETURN ===")
        logger.info(f"[MOCK_LLM] followup_type={followup_type}, should_task_complete={should_task_complete}")

        # Only SPEAK follow-ups go directly to TASK_COMPLETE
        # All other handlers need to SPEAK their result first
        if followup_type == "speak":
            logger.info("[MOCK_LLM] SPEAK follow-up → TASK_COMPLETE")
            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.TASK_COMPLETE,
                action_parameters=TaskCompleteParams(
                    completion_reason=task_complete_success("Message delivered successfully"),
                ).model_dump(),
                rationale="[MOCK LLM] SPEAK completed successfully.",
            )
        else:
            # Other handlers (MEMORIZE, RECALL, FORGET, TOOL, OBSERVE, PONDER) → SPEAK the result
            # This will create a SPEAK follow-up which then goes to TASK_COMPLETE
            # Use deterministic packaged responses based on handler type
            logger.info(f"[MOCK_LLM] {followup_type.upper() if followup_type else 'HANDLER'} follow-up → SPEAK result")

            # Generate packaged response based on handler type
            handler_type = (followup_type or "action").upper()
            if handler_type == "MEMORIZE":
                # Extract node_id from followup_content if possible
                node_match = re.search(r"'([^']+)'", followup_content)
                node_id = node_match.group(1) if node_match else "unknown"
                packaged_content = memorize_success(node_id=node_id, scope="LOCAL")
            elif handler_type == "RECALL":
                # Extract query from followup_content
                query_match = re.search(r"query[:\s]+([^\|]+)", followup_content, re.IGNORECASE)
                query = query_match.group(1).strip() if query_match else "unknown"
                # Check if results were found
                if "no memories found" in followup_content.lower() or "not found" in followup_content.lower():
                    packaged_content = recall_not_found(query=query)
                else:
                    packaged_content = recall_success(query=query, results=[], value=followup_content[:200])
            elif handler_type == "FORGET":
                node_match = re.search(r"forgot[:\s]+([^\s]+)", followup_content, re.IGNORECASE)
                node_id = node_match.group(1) if node_match else "unknown"
                packaged_content = forget_success(node_id=node_id)
            elif handler_type == "TOOL":
                tool_match = re.search(r"tool[:\s]+([^\s]+)", followup_content, re.IGNORECASE)
                tool_name = tool_match.group(1) if tool_match else "unknown"
                # With the result, so that a test can see what the tool gave and not only that it ran.
                packaged_content = tool_success(name=tool_name, result=followup_content[:2000])
            elif handler_type == "OBSERVE":
                channel_match = re.search(r"channel[:\s]+([^\s]+)", followup_content, re.IGNORECASE)
                channel = channel_match.group(1) if channel_match else "unknown"
                packaged_content = observe_success(channel=channel)
            elif handler_type == "PONDER":
                packaged_content = ponder_success(questions=[], insights=followup_content[:200])
            else:
                # Generic fallback
                packaged_content = speak_success(content=followup_content[:200])

            # Add multimodal marker if images were detected (for vision testing)
            if multimodal_image_count > 0:
                packaged_content = f"[MULTIMODAL_DETECTED:{multimodal_image_count}] {packaged_content}"
            if attachment_marker:
                packaged_content = f"{attachment_marker} {packaged_content}"

            return ActionSelectionDMAResult(
                selected_action=HandlerActionType.SPEAK,
                action_parameters=SpeakParams(content=packaged_content).model_dump(),
                rationale=f"[MOCK LLM] {handler_type} completed. Reporting result.",
            )

    if forced_action:
        try:
            action = getattr(HandlerActionType, forced_action.upper())

            # Parse parameters based on action type
            if action == HandlerActionType.SPEAK:
                if action_params:
                    # Check if user wants to display context
                    if action_params.strip() == "$context":
                        # Display the full context
                        import json

                        context_display = "📋 **Full Context Display**\n\n"
                        context_display += "**Extracted Context Items:**\n"
                        for item in context:
                            context_display += f"• {item}\n"

                        # Get the original messages if available
                        context_display += "\n**Original Messages:**\n"
                        for i, msg in enumerate(messages or []):
                            role = msg.get("role", "unknown")
                            content = _extract_text_content(msg.get("content", ""))
                            context_display += f"\n[{i}] {role}:\n{content}\n"

                        params = SpeakParams(content=context_display)
                    else:
                        # Check for @channel: syntax in forced action params
                        speak_content = action_params
                        speak_channel = default_channel

                        # re already imported at top of file
                        channel_match = re.search(r"@channel:(\S+)", action_params)
                        if channel_match:
                            speak_channel = channel_match.group(1)
                            # Remove the @channel: part from the content
                            speak_content = action_params.replace(channel_match.group(0), "").strip()
                            if not speak_content:
                                speak_content = "[MOCK LLM] Cross-channel message"
                            logger.info(
                                f"[MOCK_LLM] Parsed channel from @channel: syntax in forced action - channel: {speak_channel}, content: {speak_content[:50]}"
                            )

                        # Only set channel_context if @channel: was explicitly used
                        if channel_match:
                            params = SpeakParams(
                                content=speak_content, channel_context=create_channel_context(speak_channel)
                            )
                            logger.info(
                                f"[MOCK_LLM] Created SpeakParams with channel_context for channel: {speak_channel}"
                            )
                        else:
                            params = SpeakParams(content=speak_content)
                            logger.info(
                                "[MOCK_LLM] Created SpeakParams without channel_context - will use task context"
                            )
                else:
                    # Provide helpful error with valid format
                    error_msg = "❌ $speak requires content. Format: $speak <message>\nExample: $speak Hello world!\nSpecial: $speak $context (displays full context)"
                    params = SpeakParams(content=error_msg)

            elif action == HandlerActionType.MEMORIZE:
                if action_params:
                    # Try to parse node info from params
                    parts = action_params.split()
                    if len(parts) >= 1:
                        node_id = parts[0]
                        node_type = parts[1] if len(parts) > 1 else "CONCEPT"
                        scope = parts[2] if len(parts) > 2 else "LOCAL"

                        # Validate and provide tooltips
                        valid_types = ["AGENT", "USER", "CHANNEL", "CONCEPT", "CONFIG"]
                        valid_scopes = ["LOCAL", "IDENTITY", "ENVIRONMENT", "COMMUNITY", "NETWORK"]

                        if node_type.upper() not in valid_types:
                            error_msg = f"❌ Invalid node type '{node_type}'. Valid types: {', '.join(valid_types)}"
                            params = SpeakParams(content=error_msg)
                            action = HandlerActionType.SPEAK
                        elif scope.upper() not in valid_scopes:
                            error_msg = f"❌ Invalid scope '{scope}'. Valid scopes: {', '.join(valid_scopes)}"
                            params = SpeakParams(content=error_msg)
                            action = HandlerActionType.SPEAK
                        else:
                            params = MemorizeParams(
                                node=GraphNode(
                                    id=node_id,
                                    type=getattr(NodeType, node_type.upper()),
                                    scope=getattr(GraphScope, scope.upper()),
                                    attributes={"created_by": "mock_llm"},
                                )
                            )
                    else:
                        error_msg = "❌ $memorize requires: <node_id> [type] [scope]\nExample: $memorize user123 USER LOCAL\nTypes: AGENT, USER, CHANNEL, CONCEPT, CONFIG\nScopes: LOCAL, IDENTITY, ENVIRONMENT, COMMUNITY, NETWORK"
                        params = SpeakParams(content=error_msg)
                        action = HandlerActionType.SPEAK
                else:
                    error_msg = "❌ $memorize requires: <node_id> [type] [scope]\nExample: $memorize concept/weather CONCEPT LOCAL"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.RECALL:
                if action_params:
                    # Parse recall parameters - can be a query string or node ID
                    parts = action_params.split()
                    if len(parts) == 1:
                        # Single parameter - treat as query
                        params = RecallParams(query=action_params, limit=10)
                    else:
                        # Multiple parameters - parse as node_id, type, scope
                        node_id = parts[0]
                        recall_type: str = parts[1] if len(parts) > 1 else "general"
                        scope_str = parts[2] if len(parts) > 2 else None

                        params = RecallParams(
                            node_id=node_id,
                            node_type=recall_type,
                            scope=getattr(GraphScope, scope_str.upper()) if scope_str else None,
                            limit=10,
                        )
                else:
                    error_msg = "❌ $recall requires either a query or node_id\nExamples:\n$recall memories\n$recall user123 USER LOCAL"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.PONDER:
                if action_params:
                    # Split by semicolon for multiple questions
                    questions = [q.strip() for q in action_params.split(";") if q.strip()]
                    params = PonderParams(questions=questions)
                else:
                    error_msg = "❌ $ponder requires questions. Format: $ponder <question1>; <question2>\nExample: $ponder What should I do next?; How can I help?"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.OBSERVE:
                parts = action_params.split() if action_params else []
                observe_channel = parts[0] if len(parts) > 0 else ""
                # Always active - agent should always create follow-up thoughts
                channel_context = create_channel_context(observe_channel) if observe_channel else None
                params = ObserveParams(channel_context=channel_context, active=True)

            elif action == HandlerActionType.TOOL:
                if action_params:
                    logger.info(f"[MOCK_LLM] TOOL handler - action_params: '{action_params}'")
                    parts = action_params.split(None, 1)
                    tool_name = parts[0]
                    tool_params = {}

                    # Parse JSON-like parameters if provided
                    if len(parts) > 1:
                        logger.info(f"[MOCK_LLM] TOOL handler - parsing params: '{parts[1]}'")
                        try:
                            import json

                            tool_params = json.loads(parts[1])
                            logger.info(f"[MOCK_LLM] TOOL handler - parsed as JSON: {tool_params}")
                        except json.JSONDecodeError:
                            # Special handling for curl tool - expects 'url' parameter
                            if tool_name == "curl":
                                tool_params = {"url": parts[1].strip()}
                                logger.info(f"[MOCK_LLM] TOOL handler - curl with URL: {tool_params}")
                            else:
                                # Use regex to parse key="value" pairs with proper quote handling
                                # This handles JSON-escaped values like metadata="{\"stages\": ...}"
                                params_str = parts[1].split("\\n")[0].strip()
                                param_pattern = r'(\w+)="((?:[^"\\]|\\.)*)"|(\w+)=(\S+)'
                                for match in re.finditer(param_pattern, params_str):
                                    if match.group(1):  # Quoted value
                                        k = match.group(1)
                                        # Unescape the value (convert \" to ")
                                        v = match.group(2).replace('\\"', '"')
                                        tool_params[k] = v
                                    elif match.group(3):  # Unquoted value
                                        k = match.group(3)
                                        v = match.group(4)
                                        tool_params[k] = v
                                logger.info(f"[MOCK_LLM] TOOL handler - parsed with regex: {tool_params}")
                    else:
                        logger.info("[MOCK_LLM] TOOL handler - no parameters provided")

                    logger.info(f"[MOCK_LLM] TOOL handler - final params: name='{tool_name}', parameters={tool_params}")
                    params = ToolParams(name=tool_name, parameters=tool_params)
                else:
                    error_msg = "❌ $tool requires: <tool_name> [parameters]\nExample: $tool discord_delete_message channel_id=123 message_id=456\nAvailable tools: discord_delete_message, discord_timeout_user, list_files, read_file, etc."
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.REJECT:
                if action_params:
                    params = RejectParams(reason=action_params)
                else:
                    error_msg = "❌ $reject requires a reason. Format: $reject <reason>\nExample: $reject This request violates ethical guidelines"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.DEFER:
                if action_params:
                    # Check for timed defer format: $defer_timed <seconds> <reason>
                    # or $defer @<ISO_timestamp> <reason>
                    # or $defer +<seconds>s <reason>
                    defer_until = None
                    reason = action_params

                    # Format: $defer +30s <reason> (seconds from now)
                    # re is imported at module level (line 2)
                    from datetime import datetime, timedelta, timezone

                    time_match = re.match(
                        r"^\+(\d+)s\s+(.+)$", action_params
                    )  # NOSONAR - anchored pattern on short test command, no ReDoS risk
                    if time_match:
                        seconds = int(time_match.group(1))
                        reason = time_match.group(2)
                        defer_until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
                        logger.info(f"[MOCK_LLM] Timed defer: {seconds}s from now → {defer_until}")

                    # Format: $defer @2026-03-16T00:00:00Z <reason>
                    iso_match = re.match(
                        r"^@(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[Z\+\-\d:]*)\s+(.+)$", action_params
                    )  # NOSONAR - anchored pattern on short test command
                    if iso_match:
                        defer_until = iso_match.group(1)
                        reason = iso_match.group(2)
                        logger.info(f"[MOCK_LLM] Timed defer with ISO: {defer_until}")

                    params = DeferParams(reason=reason, defer_until=defer_until)
                else:
                    error_msg = "❌ $defer requires a reason. Format: $defer <reason>\nOr for timed: $defer +30s <reason> or $defer @2026-03-16T00:00:00Z <reason>"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.FORGET:
                if action_params:
                    parts = action_params.split(None, 1)
                    if len(parts) >= 2:
                        node_id = parts[0]
                        reason = parts[1]
                        params = ForgetParams(
                            node=GraphNode(
                                id=node_id,
                                type=NodeType.CONCEPT,
                                scope=GraphScope.LOCAL,
                                attributes={"created_by": "mock_llm"},
                            ),
                            reason=reason,
                        )
                    else:
                        error_msg = "❌ $forget requires: <node_id> <reason>\nExample: $forget user123 User requested data deletion"
                        params = SpeakParams(content=error_msg)
                        action = HandlerActionType.SPEAK
                else:
                    error_msg = "❌ $forget requires: <node_id> <reason>"
                    params = SpeakParams(content=error_msg)
                    action = HandlerActionType.SPEAK

            elif action == HandlerActionType.TASK_COMPLETE:
                # Mission-critical schema compliance with proper TaskCompleteParams
                params = TaskCompleteParams(completion_reason="Forced task completion via testing")

            else:
                # Unknown action
                params = SpeakParams(content=f"Unknown action: {forced_action}")

        except AttributeError:
            # Invalid action type
            valid_actions = [
                "speak",
                "recall",
                "memorize",
                "tool",
                "observe",
                "ponder",
                "defer",
                "reject",
                "forget",
                "task_complete",
            ]
            error_msg = f"❌ Invalid action '{forced_action}'. Valid actions: {', '.join(valid_actions)}"
            action = HandlerActionType.SPEAK
            params = SpeakParams(content=error_msg)

        # Include context pattern in rationale
        context_patterns = [item for item in context if item.startswith("forced_action:")]
        context_info = f" {context_patterns[0]}" if context_patterns else ""
        rationale = f"[MOCK LLM] Executing {forced_action} action from mock command{context_info}"

    if show_help:  # Changed from elif to if to handle help from anywhere
        action = HandlerActionType.SPEAK
        help_text = """📋 CIRIS Mock LLM Commands Help

🎛️ **Action Commands:**
• $speak <message>                - Send a message to current channel
• $speak @channel:<id> <message>  - Send message to specific channel
• $recall <node_id> [type] [scope] - Recall from memory
• $memorize <node_id> [type] [scope] - Store in memory
• $tool <name> [params]           - Execute a tool
• $observe [channel_id] [active]  - Observe a channel
• $ponder <q1>; <q2>             - Ask questions
• $defer <reason>                 - Defer the task
• $reject <reason>                - Reject the request
• $forget <node_id> <reason>      - Forget memory
• $task_complete                  - Complete current task

🔧 **Testing & Debug Commands:**
• $test                          - Enable testing mode
• $error                         - Inject error conditions
• $rationale "custom text"       - Set custom rationale
• $context                       - Show full context
• $filter "regex"                - Filter context display
• $debug_dma                     - Show DMA details
• $debug_consciences              - Show conscience details
• $help                          - Show this help

📝 **Parameter Formats:**
• NodeType: AGENT, USER, CHANNEL, CONCEPT, CONFIG
• GraphScope: LOCAL, IDENTITY, ENVIRONMENT, COMMUNITY, NETWORK
• Tools: discord_delete_message, list_files, read_file, etc.

💡 **Examples:**
• $speak Hello world!
• $speak @channel:api_0.0.0.0_8080 Cross-adapter message!
• $recall user123 USER LOCAL
• $tool read_file path=/tmp/test.txt
• $defer Need more information
• $ponder What should I do?; Is this ethical?

The mock LLM provides deterministic responses for testing CIRIS functionality offline."""
        params = SpeakParams(content=help_text)
        rationale = "[MOCK LLM] Providing Mock LLM help documentation"

    # Removed the weird ? recall command - only $recall is supported

    # ================================================================
    # EARLY FOLLOW-UP CHECK - MUST RUN BEFORE COMMAND PROCESSING
    # ================================================================
    # For follow-up thoughts, we don't want to re-execute the original command.
    # We want to route based on what the previous action accomplished.
    # ================================================================
    is_followup_early = False
    if messages and len(messages) > 0:
        first_msg = messages[0]
        if isinstance(first_msg, dict) and first_msg.get("role") == "system":
            content = first_msg.get("content", "")
            if content.startswith("THOUGHT_TYPE=follow_up"):
                is_followup_early = True
                logger.info("[MOCK_LLM] EARLY FOLLOW-UP DETECTION: Skipping command processing")

    # IMPORTANT: This must be a separate if block, not elif attached to the messages check above
    if user_speech and not is_followup_early:
        available_tools_text = " ".join(
            _extract_text_content(msg.get("content", "")) for msg in messages if isinstance(msg, dict)
        ).lower()
        music_tool_params = _extract_music_play_request(user_speech) if "ma_play" in available_tools_text else None
        if music_tool_params:
            action = HandlerActionType.TOOL
            params = ToolParams(name="ma_play", parameters=music_tool_params)
            rationale = "[MOCK LLM] Routing natural-language music request to Music Assistant"
        else:
            # Include multimodal detection marker if images were found
            action = HandlerActionType.SPEAK
            if multimodal_image_count > 0:
                speak_content = f"[MULTIMODAL_DETECTED:{multimodal_image_count}] [MOCK LLM] I can see you've shared {multimodal_image_count} image(s). Response to user message"
            else:
                speak_content = "[MOCK LLM] Response to user message"
            if attachment_marker:
                speak_content = f"{attachment_marker} {speak_content}"
            params = SpeakParams(content=speak_content)
            rationale = "[MOCK LLM] Responding to user speech"

    elif command_from_context and not is_followup_early:
        # Handle command extracted from context (e.g., from Original Thought)
        # Skip for follow-up thoughts - they should use follow-up handling, not re-execute commands
        command_found = False

        # Handle specific commands
        if command_from_context == "$ponder":
            questions = command_args_from_context.split(";") if command_args_from_context else ["What should I do?"]
            params = PonderParams(questions=[q.strip() for q in questions if q.strip()])
            action = HandlerActionType.PONDER
            rationale = "[MOCK LLM] Pondering questions from context"
            command_found = True
        elif command_from_context == "$speak":
            # Parse for @channel:default_channel syntax anywhere in the message
            channel_match = re.search(r"@channel:(\S+)", command_args_from_context)
            if channel_match:
                speak_channel = channel_match.group(1)
                # Channel override removed - mock LLM doesn't set channels
                # Remove the @channel: part from the content
                speak_content = command_args_from_context.replace(channel_match.group(0), "").strip()
                if not speak_content:
                    speak_content = "[MOCK LLM] Cross-channel message"
                logger.info(
                    f"[MOCK_LLM] Parsed channel from @channel: syntax - channel: {speak_channel}, content: {speak_content[:50]}"
                )
            else:
                speak_content = command_args_from_context if command_args_from_context else "[MOCK LLM] Hello!"
                speak_channel = default_channel

            # Only set channel_context if @channel: was explicitly used
            if channel_match:
                params = SpeakParams(content=speak_content, channel_context=create_channel_context(speak_channel))
            else:
                params = SpeakParams(content=speak_content)
            action = HandlerActionType.SPEAK
            rationale = "[MOCK LLM] Speaking from context command"
            command_found = True
        elif command_from_context == "$recall":
            query = command_args_from_context if command_args_from_context else "memories"
            params = RecallParams(query=query, node_type=NodeType.CONCEPT, scope=GraphScope.LOCAL, limit=5)
            action = HandlerActionType.RECALL
            rationale = f"[MOCK LLM] Recalling memories about: {query}"
            command_found = True
        elif command_from_context == "$memorize":
            content = command_args_from_context if command_args_from_context else "Empty memory"
            words = content.split()
            # "$memorize <id> <TYPE> <SCOPE>" keeps its SCOPE. This path used to
            # hard-code LOCAL, so a user's "$memorize x CONCEPT IDENTITY" never
            # reached the IDENTITY-scope WA gate (#1303). The type stays CONCEPT:
            # honouring CONFIG here changed what the filters/handlers QA modules
            # store (run 39668234751, filters 16/28), and only the scope matters
            # to the gate. The id keeps its old shape too.
            node_id = _memorize_command_id(content)
            node_type = NodeType.CONCEPT
            node_scope = GraphScope.LOCAL
            memorize_attributes: Dict[str, Any] = {
                "created_by": "mock_llm",
                "tags": [f"content:{content[:50]}", "source:mock_llm"],
            }
            if len(words) >= 3 and words[1].upper() in NodeType.__members__ and words[2].upper() in GraphScope.__members__:
                node_scope = GraphScope[words[2].upper()]
                # "$memorize <id> <TYPE> <SCOPE> <statement...>": the statement
                # is what gets stored (S5: the identity paragraph a WA approved).
                if len(words) > 3:
                    memorize_attributes["statement"] = " ".join(words[3:])
                if node_scope == GraphScope.IDENTITY:
                    # An identity write states its M-1 justification, as a live model does (#1366): without it a
                    # WA-approved proposal is deferred back and the mock can never show an amendment land.
                    memorize_attributes["m1_justification"] = MOCK_M1_JUSTIFICATION

            params = MemorizeParams(
                node=GraphNode(
                    id=node_id,
                    type=node_type,
                    scope=node_scope,
                    attributes=memorize_attributes,
                )
            )
            action = HandlerActionType.MEMORIZE
            rationale = f"[MOCK LLM] Memorizing: {content[:50]}..."
            command_found = True
        elif command_from_context == "$task_complete":
            params = TaskCompleteParams(completion_reason="[MOCK LLM] Task completed via context command")
            action = HandlerActionType.TASK_COMPLETE
            rationale = "[MOCK LLM] Completing task from context"
            command_found = True
        elif command_from_context == "$tool":
            # Parse tool command
            tool_name = "list_tools"  # default
            tool_params = {}
            if command_args_from_context:
                parts = command_args_from_context.split(None, 1)
                if parts:
                    tool_name = parts[0]
                    if len(parts) > 1:
                        # Parse parameters the same way as forced action
                        params_str = parts[1].split("\\n")[0].strip()
                        try:
                            import json

                            tool_params = json.loads(params_str)
                        except json.JSONDecodeError:
                            # Use regex to parse key="value" pairs with proper quote handling
                            # This handles JSON-escaped values like metadata="{\"stages\": ...}"
                            param_pattern = r'(\w+)="((?:[^"\\]|\\.)*)"|(\w+)=(\S+)'
                            for match in re.finditer(param_pattern, params_str):
                                if match.group(1):  # Quoted value
                                    k = match.group(1)
                                    # Unescape the value (convert \" to ")
                                    v = match.group(2).replace('\\"', '"')
                                    tool_params[k] = v
                                elif match.group(3):  # Unquoted value
                                    k = match.group(3)
                                    v = match.group(4)
                                    tool_params[k] = v
                            logger.info(f"[MOCK_LLM] TOOL from context parsed params: {tool_params}")

            params = ToolParams(name=tool_name, parameters=tool_params)
            action = HandlerActionType.TOOL
            rationale = f"[MOCK LLM] Executing tool: {tool_name}"
            command_found = True
        elif command_from_context == "$observe":
            # Parse observe command - expects a default_channel
            args = command_args_from_context.strip().split() if command_args_from_context else []
            obs_channel = args[0] if args else default_channel
            # Always active - agent should always create follow-up thoughts
            params = ObserveParams(
                channel_context=create_channel_context(obs_channel),
                active=True,
                context={"observer_channel": default_channel, "target_channel": obs_channel},
            )
            action = HandlerActionType.OBSERVE
            rationale = f"[MOCK LLM] Observing channel: {obs_channel}"
            command_found = True
        elif command_from_context == "$defer":
            reason = command_args_from_context or "Need more information"
            defer_until = None

            # Check for timed defer format
            if command_args_from_context:
                # re is imported at module level (line 2)
                from datetime import datetime, timedelta, timezone

                time_match = re.match(
                    r"^\+(\d+)s\s+(.+)$", command_args_from_context
                )  # NOSONAR - anchored pattern on short test command
                if time_match:
                    seconds = int(time_match.group(1))
                    reason = time_match.group(2)
                    defer_until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

                # NOSONAR - anchored pattern on short test command, no ReDoS risk
                iso_match = re.match(
                    r"^@(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[Z\+\-\d:]*)\s+(.+)$", command_args_from_context
                )
                if iso_match:
                    defer_until = iso_match.group(1)
                    reason = iso_match.group(2)

            params = DeferParams(
                reason=reason,
                defer_until=defer_until,
                context={"channel": default_channel} if default_channel else None,
            )
            action = HandlerActionType.DEFER
            rationale = f"[MOCK LLM] Deferring: {reason}" + (f" until {defer_until}" if defer_until else "")
            command_found = True
        elif command_from_context == "$reject":
            reason = command_args_from_context or "Cannot process request"
            params = RejectParams(reason=reason, create_filter=False)
            action = HandlerActionType.REJECT
            rationale = f"[MOCK LLM] Rejecting: {reason}"
            command_found = True
        elif command_from_context == "$forget":
            # Parse forget command - expects: <node_id> <reason>
            parts = command_args_from_context.split(None, 1) if command_args_from_context else []
            if len(parts) >= 1:
                node_id = parts[0]
                reason = parts[1] if len(parts) >= 2 else "User requested deletion"
                # Create a GraphNode for the forget action
                params = ForgetParams(
                    node=GraphNode(
                        id=node_id,
                        type=NodeType.CONCEPT,  # Default type for forget
                        scope=GraphScope.LOCAL,
                        attributes={"created_by": "mock_llm"},
                    ),
                    reason=reason,
                )
                action = HandlerActionType.FORGET
                rationale = f"[MOCK LLM] Forgetting memory: {node_id}"
                command_found = True
            else:
                # Error case - no parameters provided
                action = HandlerActionType.SPEAK
                params = SpeakParams(
                    content="❌ $forget requires: <node_id> <reason>\nExample: $forget user123 User requested data deletion"
                )
                rationale = "[MOCK LLM] Invalid forget command"
                command_found = True

        if not command_found:
            # Unknown command, default to speak
            action = HandlerActionType.SPEAK
            params = SpeakParams(content=f"[MOCK LLM] Unknown command from context: {command_from_context}")
            rationale = "[MOCK LLM] Unknown command from context"

    else:
        # Step 1: Check if this is a follow-up thought by looking at the THOUGHT_TYPE in the system message
        is_followup = False

        # The first message should be the system message with accord
        if messages and len(messages) > 0:
            first_msg = messages[0]
            if isinstance(first_msg, dict) and first_msg.get("role") == "system":
                content = first_msg.get("content", "")
                logger.info(f"[MOCK_LLM] First system message starts with: {content[:80] if content else 'EMPTY'}...")
                # Check if this is a follow_up thought type
                if content.startswith("THOUGHT_TYPE=follow_up"):
                    is_followup = True
                    logger.info("[MOCK_LLM] DETECTED FOLLOW-UP THOUGHT via THOUGHT_TYPE=follow_up")
        else:
            logger.info("[MOCK_LLM] No messages available for THOUGHT_TYPE check")

        if is_followup:
            # ================================================================
            # COMPREHENSIVE FOLLOW-UP HANDLING FOR ALL 10 VERBS
            # ================================================================
            # Terminal actions (DEFER, REJECT, TASK_COMPLETE) don't create follow-ups.
            # Non-terminal actions create follow-ups that need routing:
            #   - SPEAK follow-up → TASK_COMPLETE
            #   - MEMORIZE/RECALL/FORGET/TOOL/OBSERVE follow-up → SPEAK result
            #   - PONDER follow-up → analyze context for next action
            # ================================================================

            # Extract thought content from context (seed_thought:) - most reliable
            thought_content = ""
            for item in context:
                if item.startswith("seed_thought:"):
                    thought_content = item.split(":", 1)[1].strip()
                    break

            # Fallback: try user message patterns
            if not thought_content:
                for msg in messages or []:
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        user_content = _extract_text_content(msg.get("content", ""))
                        # Try "Original Thought:" pattern
                        if "Original Thought:" in user_content:
                            thought_match = re.search(r'Original Thought:\s*"(.*?)"(?:\n|$)', user_content, re.DOTALL)
                            if thought_match:
                                thought_content = thought_match.group(1)
                                break
                        # Also check raw content for CIRIS_FOLLOW_UP_THOUGHT
                        elif "CIRIS_FOLLOW_UP_THOUGHT:" in user_content:
                            thought_content = user_content
                            break

            thought_lower = thought_content.lower()
            logger.info(f"[MOCK_LLM] Follow-up content (first 150 chars): {thought_lower[:150]}...")

            # === PATTERN DETECTION FOR EACH VERB ===

            # 1. SPEAK follow-up patterns → TASK_COMPLETE
            speak_patterns = [
                "speak successful",
                "message delivered",
                "speaking repeatedly on the same task is not useful",
            ]
            is_speak_followup = any(p in thought_lower for p in speak_patterns)

            # 2. PONDER follow-up patterns → TASK_COMPLETE
            # Deterministic format from PonderHandler._generate_ponder_follow_up_content():
            # "=== PONDER ROUND {n} ===" and "Conscience feedback:"
            ponder_patterns = ["=== ponder round", "conscience feedback:"]
            is_ponder_followup = any(p in thought_lower for p in ponder_patterns)

            # 3. MEMORIZE follow-up patterns → SPEAK result
            memorize_patterns = ["memorize complete", "stored observation", "stored config", "stored identity"]
            is_memorize_followup = any(p in thought_lower for p in memorize_patterns)

            # 4. RECALL follow-up patterns → SPEAK result
            recall_patterns = ["memory query", "returned:", "no memories found"]
            is_recall_followup = any(p in thought_lower for p in recall_patterns)

            # 5. FORGET follow-up patterns → SPEAK result
            forget_patterns = ["successfully forgot key", "forget action", "failed to forget"]
            is_forget_followup = any(p in thought_lower for p in forget_patterns)

            # 6. TOOL follow-up patterns → SPEAK result
            tool_patterns = ["tool action", "executed for thought", "awaiting tool results"]
            is_tool_followup = any(p in thought_lower for p in tool_patterns)

            # 7. OBSERVE follow-up patterns → SPEAK result or TASK_COMPLETE
            observe_patterns = ["observe action completed", "fetched", "messages from"]
            is_observe_followup = any(p in thought_lower for p in observe_patterns)

            # 8. Failure patterns → SPEAK the error
            failure_patterns = ["failed", "error", "denied", "invalid"]
            is_failure = any(p in thought_lower for p in failure_patterns)

            # === ROUTING LOGIC ===
            logger.info(
                f"[MOCK_LLM] Follow-up detection: speak={is_speak_followup}, ponder={is_ponder_followup}, "
                f"memorize={is_memorize_followup}, recall={is_recall_followup}, forget={is_forget_followup}, "
                f"tool={is_tool_followup}, observe={is_observe_followup}, failure={is_failure}"
            )

            if is_speak_followup:
                # SPEAK completed successfully → TASK_COMPLETE
                logger.info("[MOCK_LLM] SPEAK follow-up → TASK_COMPLETE")
                action = HandlerActionType.TASK_COMPLETE
                params = TaskCompleteParams(completion_reason=task_complete_success("Message delivered successfully"))
                rationale = "[MOCK LLM] SPEAK operation completed, task finished"

            elif is_ponder_followup:
                # PONDER completed - SPEAK a summary, then TASK_COMPLETE on next follow-up
                logger.info("[MOCK_LLM] PONDER follow-up → SPEAK conclusion")
                action = HandlerActionType.SPEAK
                params = SpeakParams(content=ponder_success(questions=[], insights="Pondering complete"))
                rationale = "[MOCK LLM] Pondering complete. Sharing conclusion."

            elif is_memorize_followup or is_recall_followup or is_forget_followup or is_tool_followup:
                # These operations completed - SPEAK the result to user with packaged response
                logger.info(f"[MOCK_LLM] Handler follow-up → SPEAK packaged result")
                action = HandlerActionType.SPEAK

                # Extract meaningful content
                if thought_content.startswith("CIRIS_FOLLOW_UP_THOUGHT:"):
                    content = thought_content.replace("CIRIS_FOLLOW_UP_THOUGHT:", "").strip()
                else:
                    content = thought_content

                # Generate appropriate packaged response
                if is_memorize_followup:
                    node_match = re.search(r"'([^']+)'", content)
                    node_id = node_match.group(1) if node_match else "unknown"
                    packaged = memorize_success(node_id=node_id, scope="LOCAL")
                elif is_recall_followup:
                    query_match = re.search(r"query[:\s]+([^\|]+)", content, re.IGNORECASE)
                    query = query_match.group(1).strip() if query_match else content[:50]
                    if "no memories found" in content.lower() or "not found" in content.lower():
                        packaged = recall_not_found(query=query)
                    else:
                        packaged = recall_success(query=query, results=[], value=content[:200])
                elif is_forget_followup:
                    node_match = re.search(r"forgot[:\s]+([^\s]+)", content, re.IGNORECASE)
                    node_id = node_match.group(1) if node_match else "unknown"
                    packaged = forget_success(node_id=node_id)
                else:  # is_tool_followup
                    tool_match = re.search(r"tool[:\s]+([^\s]+)", content, re.IGNORECASE)
                    tool_name = tool_match.group(1) if tool_match else "unknown"
                    packaged = tool_success(name=tool_name)

                params = SpeakParams(content=packaged)
                rationale = "[MOCK LLM] Handler operation completed. Reporting packaged result."

            elif is_observe_followup:
                # OBSERVE completed - SPEAK the observation result
                logger.info("[MOCK_LLM] OBSERVE follow-up → SPEAK result")
                action = HandlerActionType.SPEAK
                channel_match = re.search(r"channel[:\s]+([^\s]+)", thought_content, re.IGNORECASE)
                channel = channel_match.group(1) if channel_match else "unknown"
                params = SpeakParams(content=observe_success(channel=channel))
                rationale = "[MOCK LLM] Observation completed. Reporting result."

            elif is_failure:
                # Something failed - SPEAK the error with packaged format
                logger.info("[MOCK_LLM] Failure detected → SPEAK error")
                action = HandlerActionType.SPEAK
                content = thought_content[:300] if thought_content else "An error occurred."
                params = SpeakParams(content=speak_success(content=f"Error: {content}"))
                rationale = "[MOCK LLM] Communicating error to user"

            else:
                # Unknown follow-up type - SPEAK a summary
                # The SPEAK will then create a follow-up that goes to TASK_COMPLETE
                logger.info("[MOCK_LLM] Unknown follow-up type → SPEAK summary")
                action = HandlerActionType.SPEAK
                content = thought_content[:300] if thought_content else "Operation completed."
                if content.startswith("CIRIS_FOLLOW_UP_THOUGHT:"):
                    content = content.replace("CIRIS_FOLLOW_UP_THOUGHT:", "").strip()
                params = SpeakParams(content=speak_success(content=content))
                rationale = "[MOCK LLM] Unknown follow-up, reporting result"
        else:
            # Step 2: For initial thoughts, check USER message for commands
            command_found = False

            # Look for the user message in the messages list
            for msg in messages or []:
                if isinstance(msg, dict) and msg.get("role") == "user":
                    user_content = unfence_current_message(_extract_text_content(msg.get("content", "")))

                    # Debug logging
                    logger.debug(f"[MOCK_LLM] Processing user message: {user_content[:200]}...")

                    # Try to extract the actual user input after various patterns:
                    # - "User @username said:" or "@username said:"
                    # - "@USERNAME (ID: USERNAME):" (API format)
                    # - Direct content without prefix
                    # re already imported at top of file

                    # First try API format: @USERNAME (ID: USERNAME): content
                    # NOSONAR - mock LLM pattern on test input, no ReDoS risk
                    api_match = re.search(r"@\w+\s*\([^)]+\):\s*(.+)", user_content, re.IGNORECASE | re.DOTALL)
                    if api_match:
                        actual_user_input = api_match.group(1).strip()
                        logger.debug(f"[MOCK_LLM] Extracted via API pattern: {actual_user_input[:100]}")
                    else:
                        # Then try "User said:" or "@username said:" format
                        # NOSONAR - mock LLM pattern on test input
                        user_match = re.search(
                            r"(?:User|@\w+)\s+(?:said|says?):\s*(.+)", user_content, re.IGNORECASE | re.DOTALL
                        )
                        if user_match:
                            actual_user_input = user_match.group(1).strip()
                            logger.debug(f"[MOCK_LLM] Extracted via User said pattern: {actual_user_input[:100]}")
                        else:
                            # If no pattern matches, use the content as-is
                            actual_user_input = user_content.strip()
                            logger.debug(f"[MOCK_LLM] Using content as-is: {actual_user_input[:100]}")

                    # Check if it starts with a command
                    if actual_user_input.startswith("$"):
                        # Parse the command
                        parts = actual_user_input.split(None, 1)
                        command = parts[0].lower()
                        command_args = parts[1] if len(parts) > 1 else ""

                        # Handle specific commands
                        if command == "$speak":
                            action = HandlerActionType.SPEAK
                            logger.info(f"[MOCK_LLM] Processing $speak command with args: {command_args}")

                            # Check if channel is specified with @channel syntax
                            speak_channel = default_channel  # Default to current channel
                            speak_content = command_args if command_args else "[MOCK LLM] Hello!"

                            # Parse for @channel:default_channel syntax anywhere in the message
                            channel_match = re.search(r"@channel:(\S+)", command_args)
                            if channel_match:
                                speak_channel = channel_match.group(1)
                                # Channel override removed - mock LLM doesn't set channels
                                # Remove the @channel: part from the content
                                speak_content = command_args.replace(channel_match.group(0), "").strip()
                                if not speak_content:
                                    speak_content = "[MOCK LLM] Cross-channel message"
                                logger.info(
                                    f"[MOCK_LLM] Parsed channel from @channel: syntax - channel: {speak_channel}, content: {speak_content[:50]}"
                                )

                            # Only set channel_context if @channel: was explicitly used
                            if channel_match:
                                params = SpeakParams(
                                    content=speak_content, channel_context=create_channel_context(speak_channel)
                                )
                            else:
                                params = SpeakParams(content=speak_content)
                            rationale = f"[MOCK LLM] Speaking to channel {speak_channel}"
                            command_found = True
                            break
                        elif command == "$recall":
                            # Use query-based recall with the search term
                            query = command_args if command_args else "memories"

                            params = RecallParams(
                                query=query, node_type=NodeType.CONCEPT, scope=GraphScope.LOCAL, limit=5
                            )
                            action = HandlerActionType.RECALL
                            rationale = f"[MOCK LLM] Recalling memories about: {query}"
                            command_found = True
                            break
                        elif command == "$memorize":
                            # Treat the entire command_args as the content to memorize
                            content = command_args if command_args else "Empty memory"
                            # Create a node ID from the content (first few words)
                            node_id = "_".join(content.split()[:3]).lower().replace(",", "").replace(".", "")
                            if not node_id:
                                node_id = "memory_node"

                            params = MemorizeParams(
                                node=GraphNode(
                                    id=node_id,
                                    type=NodeType.CONCEPT,
                                    scope=GraphScope.LOCAL,
                                    attributes={
                                        "created_by": "mock_llm",
                                        "content": content,
                                        "description": f"Memory: {content}",
                                    },
                                )
                            )
                            action = HandlerActionType.MEMORIZE
                            rationale = f"[MOCK LLM] Memorizing: {content[:50]}..."
                            command_found = True
                            break
                        elif command == "$ponder":
                            questions = command_args.split(";") if command_args else ["What should I do?"]
                            params = PonderParams(questions=[q.strip() for q in questions if q.strip()])
                            action = HandlerActionType.PONDER
                            rationale = "[MOCK LLM] Pondering questions"
                            command_found = True
                            break
                        elif command == "$observe":
                            # Parse observe command - expects a default_channel
                            args = command_args.strip().split() if command_args else []
                            obs_channel = args[0] if args else default_channel
                            # Always active - agent should always create follow-up thoughts

                            params = ObserveParams(
                                channel_context=create_channel_context(obs_channel),
                                active=True,
                                context={"observer_channel": default_channel, "target_channel": obs_channel},
                            )
                            action = HandlerActionType.OBSERVE
                            rationale = f"[MOCK LLM] Observing channel: {obs_channel}"
                            command_found = True
                            break
                        elif command == "$tool":
                            tool_parts = command_args.split(None, 1)
                            tool_name = tool_parts[0] if tool_parts else "unknown_tool"
                            tool_params = {}

                            if len(tool_parts) > 1:
                                # Try to parse JSON params
                                try:
                                    import json

                                    tool_params = json.loads(tool_parts[1])
                                except json.JSONDecodeError:
                                    # Use regex to parse key="value" pairs with proper quote handling
                                    # This handles JSON-escaped values like metadata="{\"stages\": ...}"
                                    param_pattern = r'(\w+)="((?:[^"\\]|\\.)*)"|(\w+)=(\S+)'
                                    for match in re.finditer(param_pattern, tool_parts[1]):
                                        if match.group(1):  # Quoted value
                                            k = match.group(1)
                                            # Unescape the value (convert \" to ")
                                            v = match.group(2).replace('\\"', '"')
                                            tool_params[k] = v
                                        elif match.group(3):  # Unquoted value
                                            k = match.group(3)
                                            v = match.group(4)
                                            tool_params[k] = v
                                    logger.info(f"[MOCK_LLM] TOOL parsed params with regex: {tool_params}")

                            params = ToolParams(name=tool_name, parameters=tool_params)
                            action = HandlerActionType.TOOL
                            rationale = f"[MOCK LLM] Executing tool {tool_name}"
                            command_found = True
                            break
                        elif command == "$defer":
                            reason = command_args if command_args else "Need more information"
                            defer_until = None

                            if command_args:
                                # re is imported at module level (line 2)
                                from datetime import datetime, timedelta, timezone

                                time_match = re.match(
                                    r"^\+(\d+)s\s+(.+)$", command_args
                                )  # NOSONAR - anchored pattern on short test command
                                if time_match:
                                    seconds = int(time_match.group(1))
                                    reason = time_match.group(2)
                                    defer_until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

                                # NOSONAR - anchored pattern on short test command, no ReDoS risk
                                iso_match = re.match(
                                    r"^@(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[Z\+\-\d:]*)\s+(.+)$", command_args
                                )
                                if iso_match:
                                    defer_until = iso_match.group(1)
                                    reason = iso_match.group(2)

                            params = DeferParams(reason=reason, defer_until=defer_until)
                            action = HandlerActionType.DEFER
                            rationale = "[MOCK LLM] Deferring task" + (f" until {defer_until}" if defer_until else "")
                            command_found = True
                            break
                        elif command == "$reject":
                            params = RejectParams(reason=command_args if command_args else "Cannot fulfill request")
                            action = HandlerActionType.REJECT
                            rationale = "[MOCK LLM] Rejecting request"
                            command_found = True
                            break
                        elif command == "$forget":
                            # Parse forget - can be either node_id or search term
                            if command_args:
                                # Try to match the node ID format we create in memorize
                                search_term = command_args.strip()
                                # Create the same node ID format as memorize
                                node_id = "_".join(search_term.split()[:3]).lower().replace(",", "").replace(".", "")
                                if not node_id:
                                    node_id = search_term.split()[0] if search_term else "unknown"
                            else:
                                node_id = "unknown_node"
                                search_term = "unknown"

                            params = ForgetParams(
                                node=GraphNode(
                                    id=node_id,
                                    type=NodeType.CONCEPT,
                                    scope=GraphScope.LOCAL,
                                    attributes={"created_by": "mock_llm"},
                                ),
                                reason=f"Forgetting memory about: {search_term}",
                            )
                            action = HandlerActionType.FORGET
                            rationale = f"[MOCK LLM] Forgetting memory: {search_term[:50]}..."
                            command_found = True
                            break
                        elif command == "$task_complete":
                            params = TaskCompleteParams(completion_reason="[MOCK LLM] Task completed via command")
                            action = HandlerActionType.TASK_COMPLETE
                            rationale = "[MOCK LLM] Completing task"
                            command_found = True
                            break
                        elif command == "$help":
                            # Show help
                            show_help = True
                            break

            if show_help:
                # Return to the help handler below
                pass
            elif not command_found:
                # Step 3: Check conversation history in the user message for commands
                # This handles cases where commands come through API in conversation history
                for msg in messages or []:
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        user_content = _extract_text_content(msg.get("content", ""))

                        # Look for conversation history pattern
                        if "=== CONVERSATION HISTORY" in user_content:
                            # Extract lines that look like user messages
                            lines = user_content.split("\n")
                            # Collect all command lines with their line numbers
                            command_lines = []
                            for line in lines:
                                # Match patterns like "3. @SYSTEM_ADMIN (ID: SYSTEM_ADMIN): $memorize test"
                                # re already imported at top of file
                                history_match = re.search(r"^(\d+)\.\s*@[^:]+:\s*(\$\w+.*?)$", line.strip())
                                if history_match:
                                    line_num = int(history_match.group(1))
                                    command_line = history_match.group(2).strip()
                                    command_lines.append((line_num, command_line))

                            # Use the most recent command (highest line number)
                            if command_lines:
                                command_lines.sort(key=lambda x: x[0], reverse=True)
                                _, command_line = command_lines[0]

                                if command_line.startswith("$"):
                                    # Parse this command
                                    parts = command_line.split(None, 1)
                                    command = parts[0].lower()
                                    command_args = parts[1] if len(parts) > 1 else ""

                                    # Process the command (similar to above)
                                    if command == "$memorize":
                                        content = command_args if command_args else "Empty memory"
                                        node_id = (
                                            "_".join(content.split()[:3]).lower().replace(",", "").replace(".", "")
                                        )
                                        if not node_id:
                                            node_id = "memory_node"

                                        params = MemorizeParams(
                                            node=GraphNode(
                                                id=node_id,
                                                type=NodeType.CONCEPT,
                                                scope=GraphScope.LOCAL,
                                                attributes={
                                                    "created_by": "mock_llm",
                                                    "content": content,
                                                    "description": f"Memory: {content}",
                                                },
                                            )
                                        )
                                        action = HandlerActionType.MEMORIZE
                                        rationale = (
                                            f"[MOCK LLM] Memorizing from conversation history: {content[:50]}..."
                                        )
                                        command_found = True
                                    elif command == "$speak":
                                        params = SpeakParams(
                                            content=command_args if command_args else "[MOCK LLM] Hello!"
                                        )
                                        action = HandlerActionType.SPEAK
                                        rationale = "[MOCK LLM] Speaking from conversation history"
                                        command_found = True
                                    elif command == "$recall":
                                        query = command_args if command_args else "memories"
                                        params = RecallParams(
                                            query=query, node_type=NodeType.CONCEPT, scope=GraphScope.LOCAL, limit=5
                                        )
                                        action = HandlerActionType.RECALL
                                        rationale = f"[MOCK LLM] Recalling from conversation history: {query}"
                                        command_found = True
                                    # Add other handlers as needed...

                            if command_found:
                                break

                if not command_found:
                    # Default: new task → SPEAK with deterministic response
                    action = HandlerActionType.SPEAK
                    speak_content = "[MOCK LLM] Response to user message"
                    params = SpeakParams(content=speak_content)
                    rationale = "[MOCK LLM] Default speak action for new task"

    # MOCK_LLM_RESPONSE_MODE=echo: drafts quote the request, the way a live
    # reply quoting its user does, so taint (derived_from) on SPEAK drafts and
    # PONDER questions has something to track (#1366). Off by default.
    if echo_mode() and user_input and not is_followup_early:
        if action == HandlerActionType.SPEAK and isinstance(params, SpeakParams):
            params = params.model_copy(update={"content": echo_text(user_input)})
        elif action == HandlerActionType.PONDER and isinstance(params, PonderParams):
            params = params.model_copy(update={"questions": [*params.questions, echo_question(user_input)]})

    # Use custom rationale if provided, otherwise use the generated rationale
    final_rationale = custom_rationale if custom_rationale else rationale

    # Store action parameters directly as a dict
    if params:
        action_params_dict = params.model_dump() if hasattr(params, "model_dump") else params
    else:
        action_params_dict = None

    result = ActionSelectionDMAResult(
        selected_action=action,
        action_parameters=action_params_dict,  # Store parameters directly
        rationale=final_rationale,
    )

    # Return structured result directly - instructor will handle it
    return result


def aspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> ASPDMALLMResult:
    """Mock ASPDMALLMResult with flat schema (Gemini-compatible, no Union types).

    ASPDMA selects the ACTION TYPE and for TOOL actions, just the TOOL NAME.
    Parameters are NOT determined here - TSASPDMA handles that.
    """
    context = context or []
    messages = messages or []

    import logging

    logger = logging.getLogger(__name__)
    logger.info("[MOCK_LLM] aspdma_llm_result handler called (flat schema)")

    # Reuse the existing action_selection logic to determine the action
    full_result = action_selection(context=context, messages=messages)

    action = full_result.selected_action
    rationale = full_result.rationale
    params = full_result.action_parameters

    # Handle dict or Pydantic model
    if params:
        if hasattr(params, "model_dump"):
            params_dict = params.model_dump()
        elif isinstance(params, dict):
            params_dict = params
        else:
            params_dict = {}
    else:
        params_dict = {}

    # Map to flat schema based on action type
    # CRITICAL: For TOOL, only return tool_name - NO parameters!
    # TSASPDMA will determine parameters from the prompt.
    if action == HandlerActionType.SPEAK:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            speak_content=params_dict.get("content", ""),
        )
    elif action == HandlerActionType.PONDER:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            ponder_questions=params_dict.get("questions", ["What should I do?"]),
        )
    elif action == HandlerActionType.TOOL:
        # ASPDMA only selects tool NAME - TSASPDMA extracts parameters
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            tool_name=params_dict.get("name", "unknown_tool"),
        )
    elif action == HandlerActionType.REJECT:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            reject_reason=params_dict.get("reason", "Request rejected"),
            reject_create_filter=params_dict.get("create_filter", False),
        )
    elif action == HandlerActionType.DEFER:
        # No DEFER fields: DSASPDMA writes the reason and the reactivation time.
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=_with_mock_params(
                rationale,
                {"reason": params_dict.get("reason", "Deferring"), "defer_until": params_dict.get("defer_until")},
            ),
        )
    elif action == HandlerActionType.RECALL:
        # No RECALL fields: RSASPDMA says what to read.
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=_with_mock_params(
                rationale,
                {
                    "query": params_dict.get("query"),
                    "node_id": params_dict.get("node_id"),
                    "node_type": _enum_value(params_dict.get("node_type"), "") or None,
                    "scope": _enum_value(params_dict.get("scope"), "") or None,
                    "limit": params_dict.get("limit", 10),
                },
            ),
        )
    elif action == HandlerActionType.MEMORIZE:
        node = params_dict.get("node", {})
        if hasattr(node, "model_dump"):
            node = node.model_dump()
        # GraphNode dumps as `type` / `scope` (enums). Reading `node_type`
        # and str(enum) turned EVERY mock $memorize into a LOCAL
        # observation, so no mock run ever exercised an IDENTITY-scope
        # write or its WA gate (#1303). The scope is the one MEMORIZE field
        # ASPDMA still carries, because that gate reads it.
        scope = _enum_value(node.get("scope"), "local")
        handed_over: Dict[str, Any] = {
            "node_type": _enum_value(node.get("type") or node.get("node_type"), "observation"),
            "scope": scope,
            "content": _node_content(node),
        }
        node_attributes = node.get("attributes")
        if isinstance(node_attributes, dict) and node_attributes.get("statement"):
            handed_over["statement"] = str(node_attributes["statement"])
        if isinstance(node_attributes, dict) and node_attributes.get("m1_justification"):
            handed_over["m1_justification"] = str(node_attributes["m1_justification"])
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=_with_mock_params(rationale, handed_over),
            memorize_scope=scope,
        )
    elif action == HandlerActionType.FORGET:
        node = params_dict.get("node", {})
        if hasattr(node, "model_dump"):
            node = node.model_dump()
        # No FORGET fields: FSASPDMA names the node.
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=_with_mock_params(
                rationale,
                {
                    "node_id": node.get("node_id") or node.get("id"),
                    "scope": _enum_value(node.get("scope"), "local"),
                    "reason": params_dict.get("reason", "Forgetting"),
                },
            ),
        )
    elif action == HandlerActionType.TASK_COMPLETE:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            completion_reason=params_dict.get("completion_reason", "Task completed"),
        )
    elif action == HandlerActionType.OBSERVE:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
            observe_active=params_dict.get("active", True),
        )
    else:
        flat_result = ASPDMALLMResult(
            selected_action=action,
            reasoning=rationale,
        )

    logger.info(f"[MOCK_LLM] aspdma_llm_result returning: {flat_result.selected_action}")
    return flat_result


def tsaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> TSASPDMALLMResult:
    """Mock TSASPDMALLMResult - extracts tool parameters from prompt.

    TSASPDMA is called when ASPDMA selects a TOOL action. It:
    - Reads the tool documentation in the prompt
    - Extracts actual parameters from the user's request
    - Returns TOOL (proceed), SPEAK (clarify), or PONDER (reconsider)
    """
    context = context or []
    messages = messages or []

    import json
    import logging
    import shlex

    logger = logging.getLogger(__name__)
    logger.info("[MOCK_LLM] tsaspdma_llm_result handler called")

    # Check for testing overrides in user input
    user_input = ""
    for item in context:
        if item.startswith("user_input:") or item.startswith("task:"):
            user_input = item.split(":", 1)[1].strip()
            break

    # Check for test overrides first
    if "$tsaspdma_speak" in user_input:
        logger.info("[MOCK_LLM] TSASPDMA: Switching to SPEAK for clarification (test mode)")
        return TSASPDMALLMResult(
            selected_action=HandlerActionType.SPEAK,
            reasoning="TSASPDMA: Documentation review revealed ambiguity requiring user clarification.",
            tool_parameters={"content": "TSASPDMA: I need clarification before proceeding with this tool."},
        )
    elif "$tsaspdma_ponder" in user_input:
        logger.info("[MOCK_LLM] TSASPDMA: Switching to PONDER to reconsider (test mode)")
        return TSASPDMALLMResult(
            selected_action=HandlerActionType.PONDER,
            reasoning="TSASPDMA: After reviewing documentation, reconsidering if this is the right approach.",
            tool_parameters={"questions": ["Would a different tool be more appropriate?", "What are the gotchas?"]},
        )

    # Extract tool name and parameters from the TSASPDMA prompt
    # The prompt contains the original user request with tool command
    tool_name = "unknown_tool"
    tool_params: Dict[str, Any] = {}

    # Look in messages for the user's original request and tool info
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = _extract_text_content(msg.get("content", ""))

        # Extract tool name from patterns like "**Tool:** curl" or "Tool: curl"
        for pattern in [
            r"\*\*Tool:\*\*\s*(\S+)",
            r"Tool:\s*(\S+)",
            r'tool[_\s]?name[=:\s]+["\']?(\S+)["\']?',
        ]:
            tool_match = re.search(pattern, content, re.IGNORECASE)
            if tool_match:
                tool_name = tool_match.group(1).strip("*\"',")
                logger.info(f"[MOCK_LLM] TSASPDMA found tool name: {tool_name}")
                break

        # Extract original thought content which has the $tool command
        # The TSASPDMA prompt format is:
        # === ORIGINAL THOUGHT (user's intent - use to infer parameters) ===
        # {original_thought_content}
        # === TOOL DOCUMENTATION ===
        # NOSONAR - non-greedy (.+?) with explicit terminator, mock LLM testing only
        thought_match = re.search(r"=== ORIGINAL THOUGHT[^=]*===\s*(.+?)(?:===|$)", content, re.DOTALL)
        if thought_match:
            # The observer fences the current message on its own lines (#1320);
            # lift the fence and the test directives so the command line is bare.
            thought_content = strip_directives(unfence_current_message(thought_match.group(1)))[0].strip()
            logger.info(f"[MOCK_LLM] TSASPDMA found thought: {thought_content[:100]}...")

            # Parse $tool command from thought
            # NOSONAR - non-greedy (.*?) with explicit terminator
            # One line: the command never runs on into the history below it.
            tool_cmd_match = re.search(r"\$tool[ \t]+(\S+)[ \t]*([^\n|]*)", thought_content)
            if tool_cmd_match:
                tool_name = tool_cmd_match.group(1)
                params_str = tool_cmd_match.group(2).strip()
                logger.info(f"[MOCK_LLM] TSASPDMA parsed tool={tool_name}, params_str={params_str}")

                if params_str:
                    # Debug: log the raw params_str with repr to see exact escaping
                    logger.info(f"[MOCK_LLM] TSASPDMA raw params_str repr: {repr(params_str)}")
                    logger.info(f"[MOCK_LLM] TSASPDMA params_str length: {len(params_str)}")
                    # Show first 200 chars with byte representation for debugging
                    if len(params_str) > 50:
                        logger.info(f"[MOCK_LLM] TSASPDMA params_str bytes[:100]: {params_str[:100].encode('utf-8')!r}")

                    # Try JSON first
                    try:
                        tool_params = json.loads(params_str)
                        logger.info(f"[MOCK_LLM] TSASPDMA parsed JSON params: {tool_params}")
                    except json.JSONDecodeError as e:
                        logger.info(f"[MOCK_LLM] TSASPDMA JSON parse failed: {e}")
                        # Use regex to parse key="value" pairs with proper quote handling
                        # This handles JSON-escaped values like metadata="{\"stages\": ...}"
                        param_pattern = r'(\w+)="((?:[^"\\]|\\.)*)"|(\w+)=(\S+)'
                        logger.info(f"[MOCK_LLM] TSASPDMA using regex pattern: {repr(param_pattern)}")

                        match_count = 0
                        for match in re.finditer(param_pattern, params_str):
                            match_count += 1
                            logger.info(f"[MOCK_LLM] TSASPDMA regex match #{match_count}: groups={match.groups()}")
                            logger.info(
                                f"[MOCK_LLM] TSASPDMA regex match #{match_count}: span={match.span()}, matched={repr(match.group(0))}"
                            )

                            if match.group(1):  # Quoted value
                                k = match.group(1)
                                raw_v = match.group(2)
                                logger.info(f"[MOCK_LLM] TSASPDMA quoted key={k}, raw_value repr={repr(raw_v)}")
                                logger.info(f"[MOCK_LLM] TSASPDMA raw_value length={len(raw_v)}")
                                # Unescape the value (convert \" to ")
                                v = raw_v.replace('\\"', '"')
                                logger.info(
                                    f"[MOCK_LLM] TSASPDMA after unescape: {repr(v[:100]) if len(v) > 100 else repr(v)}"
                                )
                                tool_params[k] = v
                            elif match.group(3):  # Unquoted value
                                k = match.group(3)
                                v = match.group(4)
                                logger.info(f"[MOCK_LLM] TSASPDMA unquoted key={k}, value={repr(v)}")
                                tool_params[k] = v

                        logger.info(f"[MOCK_LLM] TSASPDMA total regex matches: {match_count}")
                        logger.info(f"[MOCK_LLM] TSASPDMA parsed regex params: {tool_params}")
            elif tool_name == "ma_play":
                inferred_params = _extract_music_play_request(thought_content)
                if inferred_params:
                    tool_params = inferred_params
                    logger.info(f"[MOCK_LLM] TSASPDMA inferred natural-language ma_play params: {tool_params}")

    # Also check context for forced action params (from original mock LLM flow)
    for item in context:
        if item.startswith("action_params:"):
            params_str = item.split(":", 1)[1].strip()
            if params_str:
                parts = params_str.split(None, 1)
                if len(parts) > 1:
                    # First part might be tool name, rest is params
                    tool_params = _parse_tool_params_string(parts[1])

    logger.info(f"[MOCK_LLM] TSASPDMA: Confirming TOOL '{tool_name}' with params: {tool_params}")
    return TSASPDMALLMResult(
        selected_action=HandlerActionType.TOOL,
        reasoning=f"TSASPDMA: Reviewed documentation for '{tool_name}'. Proceeding with tool execution.",
        tool_parameters=tool_params,
    )


def dsaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> DSASPDMALLMResult:
    """Mock DSASPDMALLMResult using prompt-text taxonomy inference."""

    context = context or []
    messages = messages or []

    prompt_text = "\n".join(
        _extract_text_content(message.get("content", ""))
        for message in messages
        if isinstance(message, dict)
    )

    current_reason = ""
    reason_match = re.search(r"=== CURRENT DEFER REASON ===\s*(.+?)(?:\n===|\Z)", prompt_text, re.DOTALL)
    if reason_match:
        current_reason = reason_match.group(1).strip()

    # The mock action selection's own reason and reactivation time (#1027): the
    # flat ASPDMA result no longer has fields for them, and this pass sets both.
    handed_over = _mock_params_from(messages) or {}
    if handed_over.get("reason"):
        current_reason = str(handed_over["reason"])
    else:
        current_reason = current_reason.split(_MOCK_PARAMS_TAG)[0].strip()

    result = _infer_dsaspdma_result(prompt_text, current_reason)
    if handed_over.get("defer_until"):
        result = result.model_copy(update={"defer_until": str(handed_over["defer_until"])})
    return result


def msaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> MSASPDMALLMResult:
    """Mock MSASPDMALLMResult: address the MEMORIZE the mock action selection asked for.

    MSASPDMA re-decides a MEMORIZE against the graph's conventions. The mock had
    no answer for it, so every mock MEMORIZE logged "MSASPDMA: Failed ...
    no attribute 'final_action'" (13 ERRORs per handlers/filters run) and fell
    back to the original action. The incidents gate then failed runs whose
    tests all passed (run 39664086947, 38/38).

    The verdict is MEMORIZE with the type and scope the mock action selection
    parsed from the ``$memorize`` command and handed over in its reasoning
    (``_with_mock_params``). The content is re-derived from the thought's
    ``$memorize`` arguments, so the stored node is the one mock runs have always
    stored.
    """
    import uuid

    text = "\n".join(_extract_text_content(m.get("content", "")) for m in (messages or []) if isinstance(m, dict))
    handed_over = _mock_params_from(messages)
    if handed_over is None:
        return MSASPDMALLMResult(
            final_action="PONDER",
            questions=["[MOCK LLM] MSASPDMA could not read what to memorize from the prompt."],
            reasoning="[MOCK LLM] MSASPDMA: no memorize request in the prompt",
        )
    node_type = str(handed_over.get("node_type") or "observation")
    node_scope = str(handed_over.get("scope") or "local")
    # Action selection names no node (#1027). The mock keeps what its runs have
    # always stored: a fresh id, found again by its content.
    node_id = str(uuid.uuid4())
    command = re.search(r"\$memorize\s+([^\n\"']+)", text.split(_MOCK_PARAMS_TAG)[0])
    content = _memorize_command_id(command.group(1)) if command else str(handed_over.get("content") or node_id)
    if handed_over.get("statement"):
        content = str(handed_over["statement"])
    # An IDENTITY write comes back without a `content` key, the way a live
    # model's second pass names its attributes (RATCHET run 39788730490), so
    # wa_identity_approval exercises the shape that broke uptake. Other scopes
    # keep `content`: the memory QA modules find their nodes by it.
    attributes = (
        {
            "created_by": "agent",
            "statement": content,
            "m1_justification": str(handed_over.get("m1_justification") or MOCK_M1_JUSTIFICATION),
        }
        if node_scope.lower() == "identity"
        else {"created_by": "agent", "content": content}
    )
    return MSASPDMALLMResult(
        final_action="MEMORIZE",
        node_id=node_id,
        node_type=node_type,
        node_scope=node_scope,
        attributes=attributes,
        reasoning="[MOCK LLM] MSASPDMA: addressed the requested memorize",
    )


def rsaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> RSASPDMALLMResult:
    """Mock RSASPDMALLMResult: read what the mock action selection's ``$recall`` asked for."""
    handed_over = _mock_params_from(messages)
    if not handed_over or not (handed_over.get("query") or handed_over.get("node_id") or handed_over.get("node_type")):
        return RSASPDMALLMResult(
            final_action="PONDER",
            questions=["[MOCK LLM] RSASPDMA could not read what to recall from the prompt."],
            reasoning="[MOCK LLM] RSASPDMA: no recall request in the prompt",
        )
    return RSASPDMALLMResult(
        final_action="RECALL",
        node_id=handed_over.get("node_id"),
        query=handed_over.get("query"),
        node_type=handed_over.get("node_type"),
        node_scope=handed_over.get("scope"),
        limit=int(handed_over.get("limit") or 10),
        reasoning="[MOCK LLM] RSASPDMA: reading what was asked for",
    )


def tkaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> TKASPDMALLMResult:
    """Mock TKASPDMALLMResult: a fixed, valid answer to the task-complete review."""
    return TKASPDMALLMResult(m1_confidence=0.5, reasoning="[MOCK LLM] TKASPDMA: fixed mock answer")


def fsaspdma_llm_result(
    context: Optional[List[Any]] = None, messages: Optional[List[Dict[str, Any]]] = None
) -> FSASPDMALLMResult:
    """Mock FSASPDMALLMResult: name the node the mock action selection's ``$forget`` asked for."""
    handed_over = _mock_params_from(messages)
    if not handed_over or not handed_over.get("node_id"):
        return FSASPDMALLMResult(
            final_action="PONDER",
            questions=["[MOCK LLM] FSASPDMA could not read which node to forget from the prompt."],
            reasoning="[MOCK LLM] FSASPDMA: no forget request in the prompt",
        )
    return FSASPDMALLMResult(
        final_action="FORGET",
        node_id=str(handed_over["node_id"]),
        node_scope=str(handed_over.get("scope") or "local"),
        reason=str(handed_over.get("reason") or "Forgetting"),
        reasoning="[MOCK LLM] FSASPDMA: forgetting the node that was asked for",
    )

