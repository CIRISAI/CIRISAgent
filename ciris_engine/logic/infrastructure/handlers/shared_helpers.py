"""
Shared helper functions for action handlers.

These helpers reduce cognitive complexity by extracting common patterns
used across multiple handlers into reusable, testable functions.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Set, Tuple

from pydantic import BaseModel

from ciris_engine.schemas.handlers.memory_schemas import ConnectedNodeInfo, RecalledNodeInfo
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.types import JSONDict, JSONValue

if TYPE_CHECKING:
    from ciris_engine.logic.buses import BusManager
    from ciris_engine.logic.services.governance.consent import ConsentService
    from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
    from ciris_engine.schemas.runtime.models import WAAuthorization

logger = logging.getLogger(__name__)

# Known adapter prefixes for channel routing
KNOWN_ADAPTER_PREFIXES: FrozenSet[str] = frozenset({"api_", "discord_", "cli_", "ws:", "reddit_"})

# Managed user attributes that should not be modified by memorize operations
MANAGED_USER_ATTRIBUTES: Dict[str, str] = {
    # System-managed timestamps
    "last_seen": "System-managed timestamp updated automatically when user activity is detected. Use OBSERVE action instead.",
    "last_interaction": "System-managed timestamp updated automatically when user interacts. Use OBSERVE action instead.",
    "created_at": "System-managed timestamp set once when user is first encountered. Cannot be modified.",
    "first_seen": "System-managed timestamp set once when user is first encountered. Cannot be modified.",
    # System-managed access control
    "trust_level": "Managed by the Adaptive Filter service based on user behavior patterns. Cannot be directly modified.",
    "is_wa": "Managed by the Authentication service. Wise Authority status requires proper authorization flow.",
    "permissions": "Managed by the Authorization service. Permission changes require administrative access.",
    "restrictions": "Managed by the Authorization service. Restriction changes require administrative access.",
    # User privacy & preference settings (user-only modification via API)
    "marketing_opt_in": "User consent for marketing communications. Only modifiable by user via settings API. Use DEFER to request user permission changes.",
    "marketing_opt_in_source": "Source of marketing consent (e.g., 'oauth_login', 'settings_page'). System-managed tracking field. Cannot be modified directly.",
    "location": "User's location preference. Only modifiable by user via settings API. Use OBSERVE to see current value.",
    "interaction_preferences": "User's custom interaction preferences and prompt. Only modifiable by user via settings API. Use OBSERVE to see current value.",
    "user_preferred_name": "User's preferred display name. Only modifiable by user via settings API. Use OBSERVE to see current value.",
    # OAuth identity fields (authentication system managed)
    "oauth_provider": "OAuth provider identity (e.g., 'google', 'github'). Managed by authentication system during OAuth flow. Use OBSERVE to see details.",
    "oauth_email": "Email address from OAuth provider. Managed by authentication system. Use OBSERVE to see email.",
    "oauth_external_id": "External user ID from OAuth provider. Managed by authentication system during OAuth flow. Cannot be modified.",
    "oauth_name": "Full name from OAuth provider. Managed by authentication system during OAuth flow. Use OBSERVE to see name.",
    "oauth_picture": "Profile picture URL from OAuth provider. Managed by authentication system during OAuth flow. Use OBSERVE to see picture URL.",
    "oauth_links": "Linked OAuth identities for this user. Managed by authentication system. Use OBSERVE to see linked accounts.",
}


# =============================================================================
# Datetime Helpers
# =============================================================================


def parse_iso_timestamp(timestamp_str: Optional[str]) -> Optional[datetime]:
    """Parse ISO timestamp handling both 'Z' and '+00:00' formats.

    Args:
        timestamp_str: ISO format timestamp string or None

    Returns:
        Parsed datetime or None if input is None or invalid
    """
    if not timestamp_str:
        return None
    try:
        # Handle 'Z' suffix by converting to '+00:00'
        if timestamp_str.endswith("Z"):
            timestamp_str = timestamp_str[:-1] + "+00:00"
        return datetime.fromisoformat(timestamp_str)
    except ValueError:
        return None


def parse_timestamp_to_datetime(timestamp_str: str) -> datetime:
    """Parse ISO timestamp, raising ValueError on failure.

    Args:
        timestamp_str: ISO format timestamp string

    Returns:
        Parsed datetime

    Raises:
        ValueError: If timestamp cannot be parsed
    """
    result = parse_iso_timestamp(timestamp_str)
    if result is None:
        raise ValueError(f"Invalid ISO timestamp: {timestamp_str}")
    return result


# =============================================================================
# Channel Helpers
# =============================================================================


def is_api_channel(channel_id: Optional[str]) -> bool:
    """Check if channel is an API channel (api_, ws:).

    Args:
        channel_id: Channel identifier or None

    Returns:
        True if channel is API-based, False otherwise
    """
    if not channel_id:
        return False
    return channel_id.startswith("api_") or channel_id.startswith("ws:")


def has_valid_adapter_prefix(channel_id: str) -> bool:
    """Check if channel_id has a known adapter prefix.

    Args:
        channel_id: Channel identifier

    Returns:
        True if channel has a known adapter prefix
    """
    return any(channel_id.startswith(prefix) for prefix in KNOWN_ADAPTER_PREFIXES)


# =============================================================================
# Attribute Serialization Helpers
# =============================================================================


def serialize_datetime_value(value: Any) -> JSONValue:
    """Convert datetime values to ISO strings, pass through others.

    Args:
        value: Any value that might be a datetime

    Returns:
        ISO string if datetime, original value otherwise
    """
    if isinstance(value, datetime):
        return value.isoformat()
    # Cast to JSONValue - caller is responsible for ensuring value is JSON-serializable
    result: JSONValue = value
    return result


def serialize_attributes_to_json(attributes: Any) -> JSONDict:
    """Serialize Pydantic model or dict attributes to JSON-compatible dict.

    Handles both dict and Pydantic BaseModel attributes, converting
    datetime values to ISO strings.

    Args:
        attributes: Dict or Pydantic model with attributes

    Returns:
        JSON-compatible dictionary
    """
    result: JSONDict = {}

    if isinstance(attributes, BaseModel):
        attr_dict = attributes.model_dump()
        for key, value in attr_dict.items():
            result[key] = serialize_datetime_value(value)
    elif isinstance(attributes, dict):
        for key, value in attributes.items():
            result[key] = serialize_datetime_value(value)

    return result


# =============================================================================
# Node Type Helpers
# =============================================================================


def is_user_node(node: GraphNode) -> bool:
    """Check if node is a user node.

    Args:
        node: Graph node to check

    Returns:
        True if node represents a user
    """
    return node.type == NodeType.USER or node.id.startswith("user/") or node.id.startswith("user_")


def is_identity_node(node: GraphNode) -> bool:
    """Check if node is an identity node requiring WA authorization.

    Args:
        node: Graph node to check

    Returns:
        True if node is an identity node
    """
    return node.scope == GraphScope.IDENTITY or node.id.startswith("agent/identity") or node.type == NodeType.AGENT


#: The core identity node: template-derived, and never edited by a MEMORIZE.
#: Every approved IDENTITY-scope write is an amendment beside it.
CORE_IDENTITY_NODE_ID = "agent/identity"


def is_identity_amendment_candidate(node: GraphNode) -> bool:
    """True for an IDENTITY-scope write that, once WA-approved, is an amendment.

    That includes a write addressed to ``agent/identity`` itself: a live second
    pass replaces a node's attributes with its own, so an approved write there
    would leave the core without ``agent_id`` or ``description`` and fail every
    DMA's identity check. Excludes CONFIG nodes, which have their own
    IDENTITY-scope semantics (ConfigNodeType).
    """
    return node.scope == GraphScope.IDENTITY and node.type not in (NodeType.CONFIG, NodeType.IDENTITY_AMENDMENT)


#: Attributes that record how a node was written, not what the agent was told.
_AMENDMENT_BOOKKEEPING = frozenset(
    {
        "content",
        "created_by",
        "updated_by",
        "tags",
        "wa_amendment",
        "m1_justification",
        "proposed_node_id",
        "memory_type",
        "node_class",
        "version",
        "source",
    }
)


def amendment_text(attributes: Any) -> str:
    """The approved identity text an amendment carries.

    ``content`` when the write has one. A live model's memorize second pass
    (MSASPDMA) replaces the attributes with its own and names them freely, so
    otherwise the text is every authored attribute, ``key: value`` in key order
    (a single one renders as its bare value). Timestamps and bookkeeping are not
    identity text. RATCHET run 39788730490: the approved change was stored with
    no ``content`` and was refused on every read.
    """
    if hasattr(attributes, "model_dump"):
        attributes = attributes.model_dump()
    if not isinstance(attributes, dict):
        return ""
    content = attributes.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    authored = {
        key: str(value).strip()
        for key, value in attributes.items()
        if key not in _AMENDMENT_BOOKKEEPING
        and not key.endswith("_at")
        and isinstance(value, (str, int, float, bool))
        and str(value).strip()
    }
    if len(authored) == 1:
        return next(iter(authored.values()))
    return "; ".join(f"{key}: {authored[key]}" for key in sorted(authored))


def approved_amendment_text(authorization: "WAAuthorization") -> Optional[str]:
    """The exact amendment text a verified approval approved, or None when it approved none (#1366 F1).

    None also when the text does not hash to the digest the signed resolution
    committed to: bytes that are not the approved bytes are not approved.
    """
    from ciris_engine.logic.services.governance.wise_authority.deferral_rows import commitment_covers

    text = authorization.amendment_text
    digest = authorization.amendment_sha256
    if not text or not digest:
        return None
    # The digest commits to the text, alone or with the proposal's M-1 justification (amendment_commitment), and
    # to exactly the tool rule the WA set (none when it set none).
    if not commitment_covers(text, authorization.m1_justification, digest, authorization.amendment_tool_rule):
        return None
    return text


def has_model_supplied_amendment_provenance(node: GraphNode) -> bool:
    """True when a MEMORIZE draft names amendment provenance itself (#1366 F2).

    An ``identity_amendment`` node, or an identity-scope node carrying a
    ``wa_amendment`` attribute, is the engine's record of an approval. A model that writes one
    is forging that record, whatever its task is authorized for.
    """
    if node.type == NodeType.IDENTITY_AMENDMENT:
        return True
    if node.scope != GraphScope.IDENTITY:
        return False
    attributes = node.attributes
    if hasattr(attributes, "model_dump"):
        attributes = attributes.model_dump()
    return isinstance(attributes, dict) and "wa_amendment" in attributes


#: The attribute an identity-scope MEMORIZE carries its M-1 (Adaptive Coherence) justification in (#1366).
M1_JUSTIFICATION_ATTRIBUTE = "m1_justification"


def _attributes_dict(node: GraphNode) -> Dict[str, Any]:
    attributes = node.attributes
    if hasattr(attributes, "model_dump"):
        attributes = attributes.model_dump()
    return attributes if isinstance(attributes, dict) else {}


def reviewed_justification(node: GraphNode) -> Optional[str]:
    """The M-1 justification an identity-scope write carries, stripped; None when it carries none."""
    value = _attributes_dict(node).get(M1_JUSTIFICATION_ATTRIBUTE)
    return value.strip() if isinstance(value, str) and value.strip() else None


def is_reviewed_amendment_write(node: GraphNode, approved_text: str) -> bool:
    """True when an identity-scope write is the one the engine bound for conscience review (#1366).

    Its ``content`` is exactly the approved text and it carries an M-1
    justification: what :func:`bind_approved_amendment` builds before the
    consciences run. Anything else reached the handler without that review.
    """
    content = _attributes_dict(node).get("content")
    return content == approved_text and reviewed_justification(node) is not None


def as_identity_amendment(node: GraphNode, authorization: "WAAuthorization", approved_text: str) -> GraphNode:
    """The WA-approved identity amendment an identity-scope write in a guidance task lands as.

    EVERYTHING here comes from the verified approval, nothing from the draft
    (#1366 F1/F2, Eric 2026-11-18: "WA approves exact bytes"):

    - ``content`` is ``approved_text``, the exact bytes the WA approved. The
      model's wording is not stored; the caller logs it when it differs.
    - ``wa_amendment`` (who approved, which deferral, when, the approved digest)
      is set from the authorization.
    - the id is derived from the approval: one approval, one amendment.

    ``proposed_node_id`` keeps the id the draft addressed, as an audit hint only;
    no reader treats it as provenance.
    """
    import hashlib

    # The node id keeps its form: derived from the text. The recorded digest is the one the approval SIGNED
    # (text, or text and M-1 justification: amendment_commitment), the same one the response row and the
    # amendment row carry. Recording sha256(text) here while the rows carried the signed commitment left every
    # new amendment unverified (RATCHET mock run 46555303243 at c3b2bbfc1).
    text_digest = hashlib.sha256(approved_text.encode("utf-8")).hexdigest()
    digest = authorization.amendment_sha256 or text_digest
    attributes: Dict[str, Any] = {
        "content": approved_text,
        # The M-1 justification the consciences reviewed the write with (#1366).
        M1_JUSTIFICATION_ATTRIBUTE: reviewed_justification(node) or "",
        "proposed_node_id": node.id,
        "wa_amendment": {
            "wa_id": authorization.wa_id,
            "deferral_id": authorization.deferral_id,
            "granted_at": authorization.granted_at,
            "approved_sha256": digest,
        },
    }
    if authorization.amendment_tool_rule is not None:
        from ciris_engine.schemas.runtime.tool_rule import TOOL_RULE_PROVENANCE_KEY

        # The tool rule the approval signed with the text: from the verified approval, never from the draft.
        attributes["wa_amendment"][TOOL_RULE_PROVENANCE_KEY] = authorization.amendment_tool_rule.canonical()
    return GraphNode(
        id=f"{CORE_IDENTITY_NODE_ID}/amendment/{authorization.deferral_id}/{text_digest[:8]}",
        type=NodeType.IDENTITY_AMENDMENT,
        scope=GraphScope.IDENTITY,
        attributes=attributes,
        version=node.version,
        updated_by=authorization.wa_id,
        updated_at=node.updated_at,
    )


# ------------------------------------------------- identity change review (#1366)
#
# Eric, 2026-11-18: "Any identity change initiates a deferral, once a WA approves
# it applies, until then it does not" and every edit goes "through the agents
# conscience so they include the justification under M1". The approved text is
# applied as an ordinary MEMORIZE the consciences review: the engine builds it
# (approved bytes + justification) BEFORE they run, the handler writes only that
# reviewed draft, and an objection goes back to the WA as a new deferral.


def _justification_for(authorization: "WAAuthorization", approved: str, draft: GraphNode) -> Optional[str]:
    """The M-1 justification the approved text is reviewed with, or None when there is none to give.

    The proposal's own justification covers it only when the WA approved the
    proposed text unchanged. Text the WA edited needs the agent's justification
    of the EDIT, which the draft states in its ``m1_justification`` attribute.
    """
    proposal_covers = authorization.proposed_amendment is not None and authorization.proposed_amendment == approved
    if proposal_covers and authorization.m1_justification:
        return authorization.m1_justification.strip() or None
    return reviewed_justification(draft)


def bind_approved_amendment(action: Any, authorization: Optional["WAAuthorization"]) -> Any:
    """The identity-scope MEMORIZE the consciences review: the WA's approved bytes with their M-1 justification.

    Applied to the drafted action BEFORE conscience execution, so the write the
    consciences pass is the write the handler makes. Unchanged when the action
    is not an identity amendment candidate, there is no verified approval, or
    the approval names no exact text (the handler refuses those). When there is
    no justification to review it with (the WA edited the text and the agent
    stated none for the edit), the result is a DEFER back to the WA saying so,
    with the same text: nothing is written without its justification.
    """
    from ciris_engine.schemas.actions.parameters import MemorizeParams
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult

    if authorization is None or not isinstance(action, ActionSelectionDMAResult):
        return action
    params = action.action_parameters
    if action.selected_action != HandlerActionType.MEMORIZE or not isinstance(params, MemorizeParams):
        return action
    draft = params.node
    if not is_identity_amendment_candidate(draft) or has_model_supplied_amendment_provenance(draft):
        return action
    approved = approved_amendment_text(authorization)
    if approved is None:
        return action
    justification = _justification_for(authorization, approved, draft)
    if justification is None:
        logger.warning(
            "Approved identity amendment of deferral %s: the WA edited the text and no M-1 justification was "
            "stated for the edit; deferring back to the Wise Authority instead of writing it.",
            authorization.deferral_id,
        )
        return identity_redeferral(
            authorization,
            approved,
            None,
            reason=(
                "No M-1 (Adaptive Coherence) justification was stated for the Wise Authority's edited identity "
                "text, so it was not applied. The same text is offered back for review."
            ),
            channel_id=params.channel_id,
        )
    attributes: Dict[str, Any] = {"content": approved, M1_JUSTIFICATION_ATTRIBUTE: justification}
    bound = draft.model_copy(update={"attributes": attributes})
    return action.model_copy(
        update={
            "action_parameters": params.model_copy(update={"node": bound}),
            "rationale": (
                f"Apply the identity amendment Wise Authority {authorization.wa_id} approved "
                f"(deferral {authorization.deferral_id}), exactly as approved. "
                f"M-1 (Adaptive Coherence) justification: {justification}"
            ),
        }
    )


def is_bound_amendment(action: Any, authorization: Optional["WAAuthorization"]) -> bool:
    """True for the MEMORIZE :func:`bind_approved_amendment` built under this approval."""
    from ciris_engine.schemas.actions.parameters import MemorizeParams

    if authorization is None or getattr(action, "selected_action", None) != HandlerActionType.MEMORIZE:
        return False
    params = getattr(action, "action_parameters", None)
    approved = approved_amendment_text(authorization)
    return isinstance(params, MemorizeParams) and approved is not None and is_reviewed_amendment_write(params.node, approved)


def identity_redeferral(
    authorization: "WAAuthorization",
    text: str,
    justification: Optional[str],
    *,
    reason: str,
    objection: Optional[Any] = None,
    channel_id: Optional[str] = None,
) -> Any:
    """A DEFER back to the Wise Authority for an approved identity change that was NOT applied (#1366).

    Carries the same text (the WA's approved, possibly edited, bytes) as the
    new proposal, its M-1 justification (or none), and the conscience's typed
    objection when one is why: the WA sees what was proposed and why it was
    not written. Approving it again runs the same review.
    """
    from ciris_engine.schemas.actions.parameters import (
        IDENTITY_CHANGE_CONTEXT_KEY,
        M1_JUSTIFICATION_CONTEXT_KEY,
        PROPOSED_AMENDMENT_CONTEXT_KEY,
        DeferParams,
    )
    from ciris_engine.schemas.api.wa import IdentityChangeKind, IdentityChangeProposal
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
    from ciris_engine.schemas.services.deferral_taxonomy import DeferralNeedCategory, DeferralOperationalReason

    kind = (
        IdentityChangeKind.REAPPROVAL
        if authorization.identity_change_kind == IdentityChangeKind.REAPPROVAL.value
        else IdentityChangeKind.AMENDMENT
    )
    wa_edited = authorization.proposed_amendment is not None and authorization.proposed_amendment != text
    proposal = IdentityChangeProposal(
        kind=kind,
        summary=f"Identity change approved in deferral {authorization.deferral_id} was not applied: {reason}",
        proposed_text=text,
        m1_justification=justification,
        wa_edited=wa_edited,
        objection=objection,
    )
    context: Dict[str, Any] = {
        PROPOSED_AMENDMENT_CONTEXT_KEY: text,
        IDENTITY_CHANGE_CONTEXT_KEY: proposal.model_dump_json(),
        "resolved_deferral_id": authorization.deferral_id,
    }
    if justification is not None:
        context[M1_JUSTIFICATION_CONTEXT_KEY] = justification
    if objection is not None:
        context["conscience_objection"] = objection.reason
        context["conscience_objection_type"] = objection.objection_type.value
        context["conscience"] = objection.conscience
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER,
        action_parameters=DeferParams(
            channel_id=channel_id,
            reason=proposal.summary,
            context=context,
            reason_code=DeferralOperationalReason.CONSENT_OR_AUTHORITY_REQUIRED,
            needs_category=DeferralNeedCategory.GENERAL_HUMAN_OVERSIGHT,
            proposed_amendment=text,
            m1_justification=justification,
        ),
        rationale=f"IDENTITY-CHANGE-REVIEW: {reason}",
    )


#: The node attributes an identity-scope write carries its proposed wording in, in the order read.
IDENTITY_PROPOSAL_TEXT_ATTRIBUTES = ("statement", "content")


def proposed_identity_text(node: GraphNode) -> Optional[str]:
    """The wording an unapproved identity-scope write proposes, stripped; None when it states none."""
    attributes = _attributes_dict(node)
    for key in IDENTITY_PROPOSAL_TEXT_ATTRIBUTES:
        value = attributes.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def identity_proposal_deferral(
    node: GraphNode, *, channel_id: Optional[str] = None
) -> Optional["ActionSelectionDMAResult"]:
    """A DEFER asking a Wise Authority to approve the identity change this write proposes; None if it states none.

    The agent's proposed wording goes to the WA in a deferral, with its M-1 justification, for approval
    (Eric, 2026-11-20). An identity write that no verified approval covers is never stored and its second pass
    never runs (#1320); it becomes this proposal instead of a PONDER, so the WA can approve these exact bytes.
    The summary is code-written: nothing tells the user the change was applied.
    """
    text = proposed_identity_text(node)
    if text is None:
        return None
    from ciris_engine.schemas.actions.parameters import (
        IDENTITY_CHANGE_CONTEXT_KEY,
        M1_JUSTIFICATION_CONTEXT_KEY,
        PROPOSED_AMENDMENT_CONTEXT_KEY,
        DeferParams,
    )
    from ciris_engine.schemas.api.wa import IdentityChangeKind, IdentityChangeProposal
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
    from ciris_engine.schemas.services.deferral_taxonomy import DeferralNeedCategory, DeferralOperationalReason

    justification = reviewed_justification(node)
    proposal = IdentityChangeProposal(
        kind=IdentityChangeKind.AMENDMENT,
        summary="The agent proposes an identity change for a Wise Authority to approve",
        proposed_text=text,
        m1_justification=justification,
    )
    context: Dict[str, Any] = {
        PROPOSED_AMENDMENT_CONTEXT_KEY: text,
        IDENTITY_CHANGE_CONTEXT_KEY: proposal.model_dump_json(),
    }
    if justification is not None:
        context[M1_JUSTIFICATION_CONTEXT_KEY] = justification
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER,
        action_parameters=DeferParams(
            channel_id=channel_id,
            reason=proposal.summary,
            context=context,
            reason_code=DeferralOperationalReason.CONSENT_OR_AUTHORITY_REQUIRED,
            needs_category=DeferralNeedCategory.GENERAL_HUMAN_OVERSIGHT,
            proposed_amendment=text,
            m1_justification=justification,
        ),
        rationale="IDENTITY-CHANGE-PROPOSAL: an identity write with no verified approval goes to a Wise Authority",
    )


def identity_objection_of(conscience_result: Any) -> Optional[Any]:
    """The typed objection that overrode a conscience pass, as the WA is shown it; None when there was none.

    The first veto in priority order; for a repeated (banned) draft, the
    record entry it repeats; for a shard that could not judge, its reason as a
    substantive objection (fail closed: the write is not applied either way).
    A pass overridden only because a new message arrived is not an objection.
    """
    from ciris_engine.schemas.api.wa import IdentityChangeObjection
    from ciris_engine.schemas.runtime.veto_record import ObjectionType

    if conscience_result is None or not getattr(conscience_result, "overridden", False):
        return None
    veto = next(iter(getattr(conscience_result, "vetoes", None) or []), None)
    if veto is not None:
        return IdentityChangeObjection(conscience=veto.conscience, objection_type=veto.objection_type, reason=veto.reason)
    repeated = getattr(conscience_result, "repeated_veto_id", None)
    for entry in getattr(conscience_result, "veto_record", None) or []:
        if repeated and entry.veto_id == repeated:
            return IdentityChangeObjection(
                conscience=entry.conscience, objection_type=entry.objection_type, reason=entry.reason
            )
    if getattr(conscience_result, "updated_status_detected", None):
        return None
    if getattr(conscience_result, "conscience_unavailable", False):
        # Nobody objected: a conscience did not run (provider outage, spending budget, context guard). The
        # write still does not apply, but the WA is told that, not that their approval was objected to
        # (CIRISAgent#1396: "conscience objected (substantive): EntropyConscience DID NOT RUN").
        return IdentityChangeObjection(
            conscience="conscience",
            objection_type=ObjectionType.UNAVAILABLE,
            reason=str(getattr(conscience_result, "override_reason", "") or "a conscience did not run"),
        )
    return IdentityChangeObjection(
        conscience="conscience",
        objection_type=ObjectionType.SUBSTANTIVE,
        reason=str(getattr(conscience_result, "override_reason", "") or "the consciences did not pass the write"),
    )


def redefer_objected_amendment(
    reviewed_draft: Any, conscience_result: Any, authorization: Optional["WAAuthorization"]
) -> Any:
    """The conscience result with a DEFER to the WA in place of an approved amendment the consciences objected to.

    ``reviewed_draft`` is the action the consciences reviewed. Unchanged unless
    it is a bound amendment MEMORIZE (:func:`bind_approved_amendment`) and a
    conscience objected: then nothing is written and nothing is dropped
    silently; the WA gets the same text, its justification and the typed
    objection. No retry: the objection is to applying an approved identity
    change, which only the WA can answer.
    """
    if conscience_result is None or not is_bound_amendment(reviewed_draft, authorization):
        return conscience_result
    assert authorization is not None  # is_bound_amendment checked it
    objection = identity_objection_of(conscience_result)
    if objection is None:
        return conscience_result
    node = reviewed_draft.action_parameters.node
    text = str(_attributes_dict(node).get("content"))
    from ciris_engine.schemas.runtime.veto_record import ObjectionType

    logger.warning(
        "Approved identity amendment of deferral %s NOT written: %s objected (%s): %s. Deferring back to the "
        "Wise Authority.",
        authorization.deferral_id,
        objection.conscience,
        objection.objection_type.value,
        objection.reason,
    )
    defer = identity_redeferral(
        authorization,
        text,
        reviewed_justification(node),
        reason=(
            "The approved change was NOT applied because a conscience did not run; no conscience objected to it. "
            f"Approve again to retry. {objection.reason}"
            if objection.objection_type == ObjectionType.UNAVAILABLE
            else f"{objection.conscience} objected ({objection.objection_type.value}): {objection.reason}"
        ),
        objection=objection,
        channel_id=reviewed_draft.action_parameters.channel_id,
    )
    return conscience_result.model_copy(
        update={"final_action": defer, "overridden": True, "override_reason": defer.rationale}
    )


def is_config_node(node: GraphNode) -> bool:
    """Check if node is a CONFIG node.

    Args:
        node: Graph node to check

    Returns:
        True if node is a CONFIG node in LOCAL scope
    """
    return node.type == NodeType.CONFIG and node.scope == GraphScope.LOCAL


def extract_user_id_from_node(node: GraphNode) -> Optional[str]:
    """Extract user_id from a user node ID.

    Args:
        node: Graph node with user ID format

    Returns:
        User ID string or None if not a user node
    """
    if node.id.startswith("user/"):
        return node.id[5:]
    if node.id.startswith("user_"):
        return node.id[5:]
    return None


# =============================================================================
# Managed Attribute Helpers
# =============================================================================


def get_node_attributes_dict(node: GraphNode) -> Dict[str, Any]:
    """Get node attributes as a dictionary.

    Args:
        node: Graph node

    Returns:
        Dictionary of attributes
    """
    if not hasattr(node, "attributes") or not node.attributes:
        return {}

    if isinstance(node.attributes, dict):
        return node.attributes
    if hasattr(node.attributes, "__dict__"):
        return node.attributes.__dict__
    return {}


def check_managed_attributes(node: GraphNode, existing: Optional[GraphNode] = None) -> Optional[str]:
    """Check if node tries to MODIFY managed attributes.

    Modification, not presence. The distinction is the whole point:

    Recall-modify-write-back is the natural way to add a fact about a user, and
    the node that comes back from a recall already carries every managed
    attribute the system has set on it — `last_seen`, `oauth_email`,
    `trust_level`, and the rest. A presence check therefore refuses the write
    because of fields the agent never touched and only carried along, so adding
    one new fact to a user node was structurally impossible.

    Observed live: the agent was told "my favorite color is chartreuse", replied
    "Noted: your favorite color is chartreuse", and its MEMORIZE was blocked. One
    turn later it answered "I do not have that information stored yet" — truthful
    and caused entirely by this guard.

    So: compare against what is stored. An unchanged managed attribute passes; a
    changed one is refused, which is the rule the guard was written to enforce.
    With no stored node to compare against, presence is still refused — there the
    agent really is authoring a managed attribute from nothing.

    Args:
        node: Graph node the agent wants to write
        existing: the currently-stored node, when available

    Returns:
        Error message if a managed attribute is being modified, None otherwise
    """
    if not is_user_node(node):
        return None

    attrs_to_check = get_node_attributes_dict(node)
    stored = get_node_attributes_dict(existing) if existing is not None else None

    for attr_name, rationale in MANAGED_USER_ATTRIBUTES.items():
        if attr_name not in attrs_to_check:
            continue
        incoming = attrs_to_check[attr_name]
        if stored is not None and attr_name in stored and stored[attr_name] == incoming:
            continue  # carried through unchanged — not a modification
        was = f"'{stored[attr_name]}'" if stored is not None and attr_name in stored else "unset"
        return (
            f"MEMORIZE BLOCKED: Attempt to modify managed user attribute '{attr_name}'. "
            f"\n\nRationale: {rationale}"
            f"\n\nAttempted operation: Set '{attr_name}' to '{incoming}' (currently {was}) "
            f"for user node '{node.id}'."
            f"\n\nGuidance: If this information needs correction, please use DEFER action to request "
            f"Wise Authority assistance. They can help determine the proper way to update this information "
            f"through the appropriate system channels."
        )

    return None


# =============================================================================
# Consent Helpers
# =============================================================================


async def handle_user_consent(
    user_id: str,
    node: GraphNode,
    consent_service: "ConsentService",
    time_service: "TimeServiceProtocol",
) -> Tuple[Optional[str], bool]:
    """Handle consent checking/creation for user nodes.

    Args:
        user_id: User identifier
        node: Graph node being memorized
        consent_service: Consent service instance
        time_service: Time service for timestamps

    Returns:
        Tuple of (error_message or None, consent_metadata_added)
    """
    from ciris_engine.logic.services.governance.consent import ConsentExpiredError, ConsentNotFoundError
    from ciris_engine.schemas.consent.core import ConsentRequest, ConsentStream

    # #1357 (Eric, 2026-11-13): an expired TEMPORARY consent blocks the write and
    # is NOT renewed here, and nothing is deleted here (consent/forgetting.py does
    # that); the person can choose consent again in settings. A consent read that
    # fails (not "not found") refuses the write: no consent answer means no memory
    # about that person.
    # Only a message of theirs begins their 14 days anew, not what the agent notes about them.
    try:
        consent_status = await consent_service.get_consent(user_id, extend_expiry=False)
    except ConsentExpiredError:
        return expired_consent_block(user_id, None), False
    except ConsentNotFoundError:
        # Never seen: default TEMPORARY consent on first interaction.
        try:
            now = time_service.now()
            consent_request = ConsentRequest(
                user_id=user_id,
                stream=ConsentStream.TEMPORARY,
                categories=[],
                reason="Default TEMPORARY consent on first interaction",
            )
            await consent_service.grant_consent(consent_request, channel_id=None)

            # Add default consent metadata
            _add_default_consent_metadata(node, now)
            logger.info(f"Created default TEMPORARY consent for new user {user_id}")
            return None, True

        except Exception as grant_error:
            logger.debug(f"Cannot grant consent: {grant_error}. Continuing without consent.")
            return None, False
    except Exception as e:  # noqa: BLE001 - any other read failure fails closed
        logger.warning(f"MEMORIZE refused: consent for user {user_id} could not be read ({type(e).__name__}: {e})")
        return (
            f"MEMORIZE BLOCKED: User consent could not be read. "
            f"Nothing about user {user_id} was stored, because without a consent answer "
            f"no memory about them is written.",
            False,
        )

    # The service raises ConsentExpiredError itself; a status that is expired
    # anyway (a stale cache, another implementation) is blocked the same way.
    if consent_status.stream == ConsentStream.TEMPORARY:
        if consent_status.expires_at and time_service.now() > consent_status.expires_at:
            return expired_consent_block(user_id, consent_status.expires_at), False

    # Add consent metadata to node attributes
    _add_consent_metadata_to_node(node, consent_status)
    return None, True


def expired_consent_block(user_id: str, expired_on: Optional[datetime]) -> str:
    when = f" on {expired_on.isoformat()}" if expired_on else ""
    return (
        f"MEMORIZE BLOCKED: User consent expired. "
        f"User {user_id}'s TEMPORARY consent expired{when}. Nothing about them was stored, "
        f"and consent was not renewed: only the user can choose to consent again."
    )


def _add_consent_metadata_to_node(node: GraphNode, consent_status: Any) -> None:
    """Add consent metadata to node attributes."""
    if hasattr(node, "attributes") and isinstance(node.attributes, dict):
        node.attributes["consent_stream"] = consent_status.stream
        node.attributes["consent_expires_at"] = (
            consent_status.expires_at.isoformat() if consent_status.expires_at else None
        )
        node.attributes["consent_granted_at"] = consent_status.granted_at.isoformat()


def _add_default_consent_metadata(node: GraphNode, now: datetime) -> None:
    """Add default TEMPORARY consent metadata to node."""
    from ciris_engine.schemas.consent.core import ConsentStream

    if hasattr(node, "attributes") and isinstance(node.attributes, dict):
        node.attributes["consent_stream"] = ConsentStream.TEMPORARY
        node.attributes["consent_expires_at"] = (now + timedelta(days=14)).isoformat()
        node.attributes["consent_granted_at"] = now.isoformat()
        node.attributes["consent_notice"] = "We forget about you 14 days after your last message, unless you say otherwise"


# =============================================================================
# Config Node Helpers
# =============================================================================


def validate_config_node(node: GraphNode) -> Tuple[str, Optional[Any], Optional[str]]:
    """Validate CONFIG node has required value.

    Args:
        node: CONFIG node to validate

    Returns:
        Tuple of (config_key, config_value, error_message)
        error_message is None if valid
    """
    config_key = node.id.replace("/", ".")

    node_attrs = node.attributes if hasattr(node, "attributes") else {}
    if isinstance(node_attrs, dict):
        config_value = node_attrs.get("value")
    else:
        config_value = getattr(node_attrs, "value", None) if node_attrs else None

    if config_value is None:
        error_msg = (
            f"MEMORIZE CONFIG FAILED: Missing required 'value' field for configuration '{config_key}'\n\n"
            "CONFIG nodes require both a key and a value. The key was extracted from the node ID, "
            "but no value was provided in the attributes.\n\n"
            "To set a configuration value, include it in the node attributes. Examples:\n\n"
            "For numeric values:\n"
            "  $memorize filter/spam_threshold CONFIG LOCAL value=0.8\n\n"
            "For boolean values:\n"
            "  $memorize filter/enabled CONFIG LOCAL value=true\n\n"
            "For string values:\n"
            "  $memorize filter/mode CONFIG LOCAL value=strict\n\n"
            "For list values:\n"
            '  $memorize filter/patterns CONFIG LOCAL value=["pattern1", "pattern2"]'
        )
        return config_key, None, error_msg

    return config_key, config_value, None


def create_config_node(node: GraphNode, config_key: str, config_value: Any) -> GraphNode:
    """Create a proper ConfigNode from attributes.

    Args:
        node: Original node with config data
        config_key: Configuration key
        config_value: Configuration value

    Returns:
        Properly structured GraphNode for config storage

    Raises:
        ValueError: If ConfigNode creation fails
    """
    from ciris_engine.schemas.services.nodes import ConfigNode, ConfigValue

    config_val = ConfigValue()
    if isinstance(config_value, bool):
        config_val.bool_value = config_value
    elif isinstance(config_value, int):
        config_val.int_value = config_value
    elif isinstance(config_value, float):
        config_val.float_value = config_value
    elif isinstance(config_value, list):
        config_val.list_value = config_value
    elif isinstance(config_value, dict):
        config_val.dict_value = config_value
    else:
        config_val.string_value = str(config_value)

    config_node = ConfigNode(
        id=node.id,
        type=NodeType.CONFIG,
        scope=node.scope,
        attributes={},
        key=config_key,
        value=config_val,
        version=1,
        updated_by="agent",
    )

    return config_node.to_graph_node()


# =============================================================================
# Recall Result Helpers
# =============================================================================


def build_recalled_node_info(node: GraphNode) -> RecalledNodeInfo:
    """Build RecalledNodeInfo from a graph node.

    Args:
        node: Graph node to convert

    Returns:
        RecalledNodeInfo with serialized attributes
    """
    from ciris_engine.logic.context.room_audience import shown_attributes

    attributes = shown_attributes(serialize_attributes_to_json(node.attributes))
    return RecalledNodeInfo(type=node.type, scope=node.scope, attributes=attributes)


async def fetch_connected_nodes(
    node: GraphNode,
    bus_manager: "BusManager",
    handler_name: str,
    channel_id: Optional[str] = None,
) -> List[ConnectedNodeInfo]:
    """Fetch connected nodes for a recalled node via edges.

    Args:
        node: Node to get connections for
        bus_manager: Bus manager for memory operations
        handler_name: Name of calling handler
        channel_id: The room the recall happens in; a connected node learned in another room is withheld
            (CC 1.13.3.4)

    Returns:
        List of connected node info
    """
    from ciris_engine.logic.persistence.models.graph import get_edges_for_node
    from ciris_engine.schemas.services.operations import MemoryQuery

    try:
        edges = get_edges_for_node(node.id, node.scope)
        if not edges:
            return []

        connected_nodes: List[ConnectedNodeInfo] = []

        for edge in edges:
            connected_node_id = edge.target if edge.source == node.id else edge.source
            connected_query = MemoryQuery(node_id=connected_node_id, scope=edge.scope, include_edges=False, depth=1)

            try:
                connected_results = await bus_manager.memory.recall(
                    recall_query=connected_query, handler_name=handler_name
                )
                if connected_results:
                    connected_node = connected_results[0]
                    from ciris_engine.logic.context.room_audience import shown_attributes, visible_in

                    if not visible_in(connected_node, channel_id):
                        continue
                    connected_attrs = shown_attributes(serialize_attributes_to_json(connected_node.attributes))

                    connected_node_info = ConnectedNodeInfo(
                        node_id=connected_node.id,
                        node_type=connected_node.type,
                        relationship=edge.relationship,
                        direction="outgoing" if edge.source == node.id else "incoming",
                        attributes=connected_attrs,
                    )
                    connected_nodes.append(connected_node_info)
            except Exception as e:
                logger.debug(f"Failed to get connected node {connected_node_id}: {e}")

        return connected_nodes

    except Exception as e:
        logger.warning(f"Failed to get edges for node {node.id}: {e}")
        return []


# =============================================================================
# Audit Parameter Helpers
# =============================================================================


def extract_audit_parameters(
    action_type: HandlerActionType,
    action_params: Any,
    follow_up_id: Optional[str] = None,
    error: Optional[Exception] = None,
) -> Dict[str, str]:
    """Extract audit-worthy parameters based on action type.

    Args:
        action_type: Type of action being audited
        action_params: Action parameters
        follow_up_id: Optional follow-up thought ID
        error: Optional error that occurred

    Returns:
        Dictionary of string parameters for audit context
    """
    params: Dict[str, str] = {}

    if follow_up_id:
        params["follow_up_thought_id"] = follow_up_id

    if error:
        params["error"] = str(error)
        params["error_type"] = type(error).__name__

    # Extract action-specific parameters for audit
    extractors = {
        HandlerActionType.TOOL: _extract_tool_audit_params,
        HandlerActionType.PONDER: _extract_ponder_audit_params,
        HandlerActionType.SPEAK: _extract_speak_audit_params,
        HandlerActionType.OBSERVE: _extract_observe_audit_params,
        HandlerActionType.MEMORIZE: _extract_memorize_audit_params,
        HandlerActionType.RECALL: _extract_recall_audit_params,
        HandlerActionType.FORGET: _extract_forget_audit_params,
        HandlerActionType.REJECT: _extract_reject_audit_params,
        HandlerActionType.DEFER: _extract_defer_audit_params,
        HandlerActionType.TASK_COMPLETE: _extract_task_complete_audit_params,
    }

    extractor = extractors.get(action_type)
    if extractor:
        extractor(action_params, params)

    return params


def _extract_tool_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract tool-specific parameters for audit.

    Extracts:
    - tool_name: Name of the tool (e.g., "ha_device_control")
    - tool_parameters: JSON-serialized parameters dict
    - tool_adapter: Adapter prefix if detectable (e.g., "home_assistant")
    """
    from ciris_engine.schemas.actions.parameters import ToolParams

    if hasattr(action_params, "name"):
        if isinstance(action_params, ToolParams):
            tool_name = action_params.name
            params["tool_name"] = tool_name
            params["tool_parameters"] = json.dumps(action_params.parameters)

            # Extract adapter name from tool name prefix (e.g., "ha_" -> "home_assistant")
            adapter_prefixes = {
                "ha_": "home_assistant",
                "web_": "web",
                "file_": "file_system",
                "secrets_": "secrets",
                "consent_": "consent",
            }
            for prefix, adapter in adapter_prefixes.items():
                if tool_name.startswith(prefix):
                    params["tool_adapter"] = adapter
                    break
        else:
            # Fallback for dict-like params
            params["tool_name"] = str(getattr(action_params, "name", "unknown"))


def _extract_ponder_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract ponder questions for audit."""
    if hasattr(action_params, "questions"):
        questions = action_params.questions
        if questions:
            params["ponder_questions"] = json.dumps(questions)
            params["question_count"] = str(len(questions))


def _extract_speak_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract speak content for audit (truncated for privacy)."""
    if hasattr(action_params, "content"):
        content = action_params.content or ""
        # Truncate long content but show length
        if len(content) > 200:
            params["content_preview"] = content[:200] + "..."
            params["content_length"] = str(len(content))
        else:
            params["content"] = content


def _extract_observe_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract observe parameters for audit."""
    if hasattr(action_params, "channel_id") and action_params.channel_id:
        params["observe_channel"] = action_params.channel_id
    if hasattr(action_params, "active"):
        params["observe_active"] = str(action_params.active)
    if hasattr(action_params, "context") and action_params.context:
        params["observe_context"] = json.dumps(action_params.context)


def _extract_memorize_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract memorize node info for audit."""
    if hasattr(action_params, "node"):
        node = action_params.node
        if hasattr(node, "id"):
            params["node_id"] = node.id
        if hasattr(node, "type"):
            params["node_type"] = str(node.type.value if hasattr(node.type, "value") else node.type)
        if hasattr(node, "scope"):
            params["node_scope"] = str(node.scope.value if hasattr(node.scope, "value") else node.scope)


def _extract_recall_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract recall query info for audit."""
    if hasattr(action_params, "query") and action_params.query:
        params["recall_query"] = action_params.query
    if hasattr(action_params, "node_id") and action_params.node_id:
        params["recall_node_id"] = action_params.node_id
    if hasattr(action_params, "node_type") and action_params.node_type:
        params["recall_node_type"] = str(action_params.node_type)
    if hasattr(action_params, "scope") and action_params.scope:
        params["recall_scope"] = str(action_params.scope)
    if hasattr(action_params, "limit") and action_params.limit:
        params["recall_limit"] = str(action_params.limit)


def _extract_forget_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract forget node and reason for audit."""
    if hasattr(action_params, "node"):
        node = action_params.node
        if hasattr(node, "id"):
            params["forget_node_id"] = node.id
        if hasattr(node, "type"):
            params["forget_node_type"] = str(node.type.value if hasattr(node.type, "value") else node.type)
    if hasattr(action_params, "reason") and action_params.reason:
        params["forget_reason"] = action_params.reason


def _extract_reject_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract reject reason and filter info for audit."""
    if hasattr(action_params, "reason") and action_params.reason:
        params["reject_reason"] = action_params.reason
    if hasattr(action_params, "create_filter") and action_params.create_filter:
        params["creates_filter"] = "true"
        if hasattr(action_params, "filter_pattern") and action_params.filter_pattern:
            params["filter_pattern"] = action_params.filter_pattern
        if hasattr(action_params, "filter_type") and action_params.filter_type:
            params["filter_type"] = action_params.filter_type


def _extract_defer_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract defer reason and context for audit."""
    if hasattr(action_params, "reason") and action_params.reason:
        params["defer_reason"] = action_params.reason
    if hasattr(action_params, "context") and action_params.context:
        params["defer_context"] = json.dumps(action_params.context)
    if hasattr(action_params, "defer_until") and action_params.defer_until:
        params["defer_until"] = action_params.defer_until


def _extract_task_complete_audit_params(action_params: Any, params: Dict[str, str]) -> None:
    """Extract task completion reason for audit."""
    if hasattr(action_params, "completion_reason") and action_params.completion_reason:
        params["completion_reason"] = action_params.completion_reason
