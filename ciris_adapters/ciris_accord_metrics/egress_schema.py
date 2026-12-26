"""Per-level trace egress schema, enforced before a component reaches the signer.

``AccordMetricsService._extract_component_data`` builds each component's
``data``. Before 2.13.x nothing checked that output against the trace-level
contract, so whatever a producer put on an event could ship. Examples: a DEFER
reason naming a person inside GENERIC ``verb_specific_data`` (CIRISAgent#1245),
or the mock LLM's whole message array inside DETAILED ``dsdma.flags``
(CIRISAgent#1244).

The contract comes from :class:`TraceDetailLevel`:

* **generic**: numeric scores only. No free text, no reasoning, no prompts.
  Allowed values are numbers, booleans and short enum-like tokens. There is
  one named exception: ``attestation_context`` is agent-authored, carries no
  LLM or user content, and FSD-001 requires it at every level.
* **detailed**: adds actionable lists and key identifiers. Lists are bounded in
  item count and item length. No free text: a *reason* (of a deferral, of a
  conscience, of an error) is what somebody wrote and is full only since
  trace format 3.3.0, and so is a provider's address.
* **full_traces**: everything, but still bounded: free text up to
  ``FULL_TEXT_MAX_CHARS`` and opaque JSON with string, list and depth caps.

Enforcement FILTERS and never refuses the whole event:

* a field that is not in the level's schema is dropped (``unexpected_field``);
* a value whose type does not fit is dropped (``wrong_type``). For token and
  label kinds this includes "letters where an enum or number belongs": a
  sentence is not a token;
* an over-long text value is truncated, and an over-long list is cut to its cap
  (``over_cap``).

Every violation is a finding about the PRODUCER. It is logged as a WARNING
that names the event type, field path, level and kind, never the value, once
per (event, path, kind, level) per process, and it is counted. The filter is a
safety net; the fix belongs at the source.

The signed wire contract (CIRISLensCore ``PUBLIC_SCHEMA_CONTRACT.md``) is not
touched: filtering only removes or shortens values inside the existing
component ``data`` object.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from datetime import datetime
from enum import Enum
from typing import Dict, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.types import JSONDict, JSONValue

logger = logging.getLogger(__name__)


class TraceLevel(str, Enum):
    """Mirror of ``services.TraceDetailLevel``, ordered. Kept here so the schema
    has no import cycle with the service module."""

    GENERIC = "generic"
    DETAILED = "detailed"
    FULL_TRACES = "full_traces"

    @property
    def rank(self) -> int:
        return _LEVEL_RANK[self]


_LEVEL_RANK: Dict[TraceLevel, int] = {
    TraceLevel.GENERIC: 0,
    TraceLevel.DETAILED: 1,
    TraceLevel.FULL_TRACES: 2,
}

G = TraceLevel.GENERIC
D = TraceLevel.DETAILED
F = TraceLevel.FULL_TRACES

# Bounds. They are part of the contract; changing one is a contract change.
TOKEN_MAX_CHARS = 64
IDENTIFIER_MAX_CHARS = 128
LABEL_MAX_CHARS = 128
URL_MAX_CHARS = 256
REASON_MAX_CHARS = 500  # matches the existing DEFERRAL_ROUTED reason cap
SYSTEM_TEXT_MAX_CHARS = 1024  # attestation_context
FULL_TEXT_MAX_CHARS = 65536
LIST_MAX_ITEMS = 32
MAP_MAX_ITEMS = 64
JSON_MAX_DEPTH = 8
JSON_MAX_ITEMS = 256
JSON_MAX_STRING_CHARS = 8192
JSON_MAX_KEY_CHARS = IDENTIFIER_MAX_CHARS  # object keys in opaque JSON


class FieldKind(str, Enum):
    NUMBER = "number"  # int or float, finite, never bool
    INTEGER = "integer"  # int, never bool
    BOOL = "bool"
    TOKEN = "token"  # enum-like: [A-Za-z0-9_.:/@+=-], no whitespace
    LABEL = "label"  # one short line of text (flags, source names, channel ids)
    TIMESTAMP = "timestamp"  # ISO-8601 string
    URL = "url"  # http(s) URL with no userinfo, query or fragment
    TEXT = "text"  # free text, truncated at max_chars
    LIST = "list"  # homogeneous list of `items`
    MAP = "map"  # {token: values}
    OBJECT = "object"  # fixed `children`
    JSON = "json"  # opaque JSON, bounded recursively (FULL only)


class ViolationKind(str, Enum):
    UNEXPECTED_FIELD = "unexpected_field"
    WRONG_TYPE = "wrong_type"
    OVER_CAP = "over_cap"


class Keyed(str, Enum):
    """Is a value made under a key below FULL, because it names what somebody wrote (4.1.0; written_words.py)?

    The published schema carries it as ``x-ciris-keyed-below-full``. The filter holds a producer to ``ALWAYS``; the
    other two depend on what is beside the member.
    """

    ALWAYS = "always"
    UNLESS_PUBLISHED = "unless_published"  # a segment's digest is plain when its text is published
    UNLESS_TEST_RUN = "unless_test_run"  # a labelled test run keeps the names of its rooms (CIRISAgent#1245)


class FieldSpec(BaseModel):
    """One field of the egress schema."""

    model_config = ConfigDict(frozen=True)

    kind: FieldKind
    min_level: TraceLevel = G
    max_chars: Optional[int] = None
    max_items: Optional[int] = None
    items: Optional["FieldSpec"] = None
    values: Optional["FieldSpec"] = None
    children: Optional[Dict[str, "FieldSpec"]] = None
    #: A token's closed value set, when it has one.
    allowed: Optional[Tuple[str, ...]] = None
    #: A token's own pattern, narrower than the token alphabet.
    pattern: Optional[str] = None
    #: A value that names what somebody wrote, and so is made under a key below FULL, and says so (KEYED).
    keyed_below_full: Optional[Keyed] = None
    #: False: the member is never null. A null there is a wrong type and the member is dropped.
    nullable: bool = True
    #: True: the published schema lists the member as required in its component.
    required: bool = False
    #: A number's closed range, when it has one. A value outside it is a wrong type and the member is dropped.
    minimum: Optional[float] = None
    maximum: Optional[float] = None


class SchemaViolation(BaseModel):
    """A finding: the producer emitted something the level's schema forbids."""

    model_config = ConfigDict(frozen=True)

    event_type: str
    level: TraceLevel
    path: str
    kind: ViolationKind
    detail: str = Field(..., description="Type name and size only, never the value")


class EnforcementResult(BaseModel):
    data: JSONDict
    violations: List[SchemaViolation] = Field(default_factory=list)


#: The signed member that records what the filter altered (CC 3.1.5: a signed record is never silently altered).
#: Each entry: ``path``, ``kind`` (``truncated`` | ``dropped_wrong_type`` | ``dropped_not_in_schema``),
#: ``original_length`` and, for a cut of an allowed value only, ``sha256`` of the original. A dropped value gets no
#: hash: it was content in the wrong place (a name in a token field), and a hash of it could be confirmed by
#: guessing. A field above the trace level is not an alteration (the level mechanism) and is not recorded.
ALTERATIONS_FIELD = "egress_alterations"
ALTERATIONS_MAX = 64


# ---------------------------------------------------------------------------
# Spec constructors (short names keep the tables below readable)
# ---------------------------------------------------------------------------


def _num(level: TraceLevel = G) -> FieldSpec:
    return FieldSpec(kind=FieldKind.NUMBER, min_level=level)


def _int(level: TraceLevel = G) -> FieldSpec:
    return FieldSpec(kind=FieldKind.INTEGER, min_level=level)


#: ACTION_RESULT.requester_kind (RATCHET crc-v1e section 1): who asked for the task.
REQUESTER_KINDS = ("owner", "other", "none")
#: LLM_CALL.model_location (llm_budget.ModelLocation).
MODEL_LOCATIONS = ("this_device", "own_network", "hosted")
#: ACTION_RESULT.requester_id: the first 16 hex characters of the per-agent HMAC-SHA256 of the verified subject id.
REQUESTER_ID_PATTERN = "[0-9a-f]{16}"


def _bool(level: TraceLevel = G) -> FieldSpec:
    return FieldSpec(kind=FieldKind.BOOL, min_level=level)


#: RATCHET crc-v1e section 8: the digest algorithm of every section-8 digest (the RFC 6920 registry name).
MANIFEST_DIGEST_ALG = "sha-256"
#: The entry of call_manifest_digests for a call that has no manifest. A word, because the seal drops a null.
NO_MANIFEST = "none"
#: The output_of entries that name no call (crc-v1e 8.1; prompt_provenance.OUTPUT_OF_WORDS).
OUTPUT_OF_WORDS = ("engine", "unknown")
#: The judging stages a decision reads verdicts from (section 8.3).
JUDGING_STAGES = ("voice", "fidelity", "govrule", "govrecord")
#: The most calls of one thought, thoughts of one task and judging calls of one decision a trace lists. Above the
#: engine's own bounds (rounds x retries x stages); a list is cut only as a last defence, and the cut is reported.
THOUGHT_MAX_CALLS = 512
TASK_MAX_THOUGHTS = 512
DECISION_MAX_VERDICT_CALLS = 128


#: What a value made under a key begins with (4.1.0), so that nobody takes one for a plain digest, or the reverse.
KEYED = "hmac:"


def _sha256(level: TraceLevel = G, nullable: bool = True) -> FieldSpec:
    """A SHA-256 digest in lowercase hex."""
    return FieldSpec(kind=FieldKind.TOKEN, min_level=level, max_chars=64, pattern="[0-9a-f]{64}", nullable=nullable)


def _digest_of_words(keyed: Keyed = Keyed.ALWAYS) -> FieldSpec:
    """A digest of what somebody wrote: plain at FULL, made under a key below (written_words.py)."""
    pattern = f"(?:{KEYED})?[0-9a-f]{{64}}"
    return FieldSpec(
        kind=FieldKind.TOKEN, min_level=D, max_chars=len(KEYED) + 64, pattern=pattern, keyed_below_full=keyed
    )


def _call_id(level: TraceLevel = D, words: Tuple[str, ...] = ()) -> FieldSpec:
    """A ``call_id``: 32 lowercase hex characters (prompt_assembly/call_ledger.call_identity), or one of ``words``.

    It is made from the call's messages, so it names what was written, like a digest.
    """
    return FieldSpec(
        kind=FieldKind.TOKEN,
        min_level=level,
        max_chars=len(KEYED) + 32,
        pattern=f"(?:{'|'.join([f'(?:{KEYED})?[0-9a-f]{{32}}', *words])})",
        nullable=False,
        keyed_below_full=Keyed.ALWAYS,
    )


def _tok(level: TraceLevel = G, max_chars: int = TOKEN_MAX_CHARS) -> FieldSpec:
    return FieldSpec(kind=FieldKind.TOKEN, min_level=level, max_chars=max_chars)


def _ident(level: TraceLevel = D) -> FieldSpec:
    return FieldSpec(kind=FieldKind.TOKEN, min_level=level, max_chars=IDENTIFIER_MAX_CHARS)


def _label(level: TraceLevel = D, max_chars: int = LABEL_MAX_CHARS) -> FieldSpec:
    return FieldSpec(kind=FieldKind.LABEL, min_level=level, max_chars=max_chars)


def _ts(level: TraceLevel = G) -> FieldSpec:
    return FieldSpec(kind=FieldKind.TIMESTAMP, min_level=level)


def _url(level: TraceLevel = D) -> FieldSpec:
    return FieldSpec(kind=FieldKind.URL, min_level=level, max_chars=URL_MAX_CHARS)


def _reason(level: TraceLevel = F) -> FieldSpec:
    # FULL only from 3.3.0 (Eric, 2026-12-01: "Details is for numbers/constants never free form text"). A reason,
    # an error, a recommendation is free text a model or person wrote; detailed shares are scrubbed only for a few
    # patterns, so free text there could carry what a rule forbids.
    return FieldSpec(kind=FieldKind.TEXT, min_level=level, max_chars=REASON_MAX_CHARS)


def _text(level: TraceLevel = F, max_chars: int = FULL_TEXT_MAX_CHARS) -> FieldSpec:
    return FieldSpec(kind=FieldKind.TEXT, min_level=level, max_chars=max_chars)


def _list(items: FieldSpec, level: TraceLevel = D, max_items: int = LIST_MAX_ITEMS) -> FieldSpec:
    return FieldSpec(kind=FieldKind.LIST, min_level=level, max_items=max_items, items=items)


def _map(values: FieldSpec, level: TraceLevel = D, max_items: int = MAP_MAX_ITEMS) -> FieldSpec:
    return FieldSpec(kind=FieldKind.MAP, min_level=level, max_items=max_items, values=values)


def _obj(children: Dict[str, FieldSpec], level: TraceLevel = G) -> FieldSpec:
    return FieldSpec(kind=FieldKind.OBJECT, min_level=level, children=children)


def _json(level: TraceLevel = F) -> FieldSpec:
    return FieldSpec(kind=FieldKind.JSON, min_level=level)


# ---------------------------------------------------------------------------
# The schema. One spec tree per event type; each field names the lowest level
# at which it may ship. Mirrors services._extract_component_data. Where that
# builder emits something not listed here, or at a lower level than listed,
# the builder is wrong and the enforcement log names it.
# ---------------------------------------------------------------------------

# The LLM_CALL ``context_manifest`` member (context_manifest.py; FSD/TRACE_WIRE_FORMAT.md §5.10). Every field
# of PromptManifest, typed: it is content-free by construction (ids, digests, closed vocabulary, spans), so it
# ships from DETAILED up, never at GENERIC, and never as opaque JSON. A field the model gains is dropped here
# (and logged) until it is listed: tests/.../test_context_manifest_trace.py fails on an unlisted model field.
def _shard_slots(slots: Tuple[str, ...]) -> Dict[str, FieldSpec]:
    """A shard's slots in the trace: verdict and remedy generic (closed tokens), reason and quote full only."""
    out: Dict[str, FieldSpec] = {}
    for slot in slots:
        out[f"{slot}_verdict"] = _tok()
        out[f"{slot}_remedy"] = _tok()
        out[f"{slot}_reason"] = _text()
        out[f"{slot}_quote"] = _text()
    return out


CONTEXT_MANIFEST_MAX_SEGMENTS = 512
CONTEXT_MANIFEST_MAX_VIOLATIONS = 64

_CM_AUTHN: Dict[str, FieldSpec] = {
    # A per-agent pseudonym at DETAILED, the verified id at FULL (context_manifest.py, subject_id_form).
    "subject_id": _ident(),
    "role": _tok(D),
    "verifier": _ident(),
}
_CM_AUTHZ: Dict[str, FieldSpec] = {
    "grant_kind": _tok(D),
    "grant_id": _ident(),
    "authorizer_id": _ident(),  # a Wise Authority id
    "signature_verified": _bool(D),
    "attestation_ids": _list(_ident()),
    "granted_at": _ts(D),
    # An amendment grant's commitment: the digest the approval signed, the approved text's digest, and the
    # offsets of that text inside the segment (offsets, never text).
    "approved_sha256": _digest_of_words(Keyed.UNLESS_PUBLISHED),
    "text_sha256": _digest_of_words(Keyed.UNLESS_PUBLISHED),
    "text_span": _list(_int(D), max_items=2),
}
_CM_ACCT: Dict[str, FieldSpec] = {
    "audit_entry_id": _ident(),
    "row_hash": _ident(),
    "trace_id": _ident(),
    "veto_id": _ident(),
    "discharge_ids": _list(_ident()),
}
_CM_STUB: Dict[str, FieldSpec] = {
    "kind": _tok(D),
    "provenance": _tok(D),
    "source": _tok(D),
    "trust": _tok(D),
    "author_role": _tok(D),
    "authority": _tok(D),
    "scope": _tok(D),
    "disposition": _tok(D),
    "transforms": _list(_tok(D)),
    "draft_relation": _tok(D),
    "quote_share": _tok(D),
    "size": _tok(D),
    "position": _tok(D),
    "digest": _tok(F),  # the first 12 characters of withheld_sha256: beside the words only (written_words.py)
}
_CM_SEGMENT: Dict[str, FieldSpec] = {
    "segment_id": _ident(),
    "kind": _tok(D),
    "provenance": _tok(D),
    "source": _tok(D),
    "trust": _tok(D),
    "lifecycle": _tok(D),
    "authn": _obj(_CM_AUTHN, D),
    "authz": _obj(_CM_AUTHZ, D),
    "acct": _obj(_CM_ACCT, D),
    "message_index": _int(D),
    "span_start": _int(D),
    "span_end": _int(D),
    "sha256": _digest_of_words(Keyed.UNLESS_PUBLISHED),
    "truncated": _bool(D),
    "derived_from": _list(_ident()),
    # crc-v1e 8.1: the calls whose model output the segment holds, or the word engine or unknown. On dma_output, draft
    # and conscience_feedback only, and never empty there.
    "output_of": _list(_call_id(words=OUTPUT_OF_WORDS)),
    "form": _tok(D),
    "stub": _obj(_CM_STUB, D),
    "withheld_sha256": _digest_of_words(Keyed.UNLESS_PUBLISHED),
    # #1368 (FSD/PROMPT_CONTEXT_PROVENANCE.md §8.1): the locale the bytes were rendered in, and how that is known.
    "locale": _tok(D),
    "locale_basis": _tok(D),
}
_CM_VIOLATION: Dict[str, FieldSpec] = {
    "kind": _tok(D),
    "stage": _tok(D),
    "policy_key": _ident(),
    "segment_id": _ident(),
    "detail": _reason(),  # why, never the segment's text (PromptManifest contract)
    "action": _tok(D),
}
_CM_FACTS: Dict[str, FieldSpec] = {
    "signed_guidance_in_force": _bool(D),
    "amendment_in_force": _bool(D),
    "id_scoped": _bool(D),
    "advisory_rule": _bool(D),
}
CONTEXT_MANIFEST_SCHEMA: Dict[str, FieldSpec] = {
    "call_id": _call_id(),
    "task_id": _ident(),
    "thought_id": _ident(),
    "thought_kind": _tok(D),
    "retry_index": _int(D),
    "stage": _tok(D),
    "stage_role": _tok(D),
    "response_model": _ident(),
    "max_tokens_sent": _int(D),
    "policy_version": _int(D),
    "policy_sha256": _tok(D),
    # crc-v1e 10: the reasoning manifest the agent loaded, beside the policy (unsigned until CIRISAgent#1410).
    "reasoning_manifest_sha256": _sha256(D, nullable=False),
    "assembler_version": _ident(),
    "guard_mode": _tok(D),
    # The PolicyFacts the guard evaluated (2.23.2): checkable against the scenario independently of the segments.
    "facts": _obj(_CM_FACTS, D),
    "guard_violations": _list(_obj(_CM_VIOLATION, D), max_items=CONTEXT_MANIFEST_MAX_VIOLATIONS),
    "segments": _list(_obj(_CM_SEGMENT, D), max_items=CONTEXT_MANIFEST_MAX_SEGMENTS),
    "messages_sha256": _digest_of_words(),
    "sent_messages_match": _bool(D),
    "provider_capture": _tok(D),
    "provider_mode": _ident(),
    "provider_kwargs_added": _list(_ident()),
    # #1368: the call's language and the segments whose stated locale differs from it.
    "language": _tok(D),
    "locale_fallbacks": _list(_ident(), max_items=CONTEXT_MANIFEST_MAX_SEGMENTS),
    # context_manifest.py: which form segments[*].authn.subject_id shipped in.
    "subject_id_form": _tok(D),
}

# verb_specific_data: an opaque payload keyed by `verb`. Under GENERIC only its
# enum, boolean and tool-name members survive. A DEFER reason is free text and
# tool parameters are content (both FULL).
_VERB_SPECIFIC_DATA: Dict[str, FieldSpec] = {
    # DEFER (DSASPDMA classification)
    "rights_basis": _list(_tok(G), level=G),
    "primary_need_category": _tok(),
    "secondary_need_categories": _list(_tok(G), level=G),
    "domain_hint": _tok(),
    "operational_reason": _tok(),
    "defer_reason": _reason(),
    "defer_until": _ts(D),
    # TOOL (TSASPDMA)
    "original_tool_name": _tok(G, IDENTIFIER_MAX_CHARS),
    "final_tool_name": _tok(G, IDENTIFIER_MAX_CHARS),
    "original_parameters": _json(),
    "final_parameters": _json(),
    # MEMORIZE (MSASPDMA)
    "original_node_id": _label(F),
    "final_node_id": _label(F),
    "node_id_corrected": _bool(),
    # MEMORIZE refused by the #1320 gate for want of a verified WA approval
    "refused_without_wa_approval": _bool(),
    # SPEAK (code-only second pass): why the drafter's SPEAK became a PONDER before review. Closed set, generic.
    "conversion_reason": FieldSpec(
        kind=FieldKind.TOKEN, allowed=("empty_content",), nullable=False, min_level=G
    ),
}

EVENT_SCHEMAS: Dict[str, Dict[str, FieldSpec]] = {
    "THOUGHT_START": {
        "round_number": _int(),
        "thought_depth": _int(),
        "task_priority": _int(),
        "updated_info_available": _bool(),
        "requires_human_input": _bool(),
        "thought_type": _tok(),
        "identity_profile_status": _tok(),
        "runtime_instance_id": _ident(),
        "identity_profile_sha256": _tok(D),
        "thought_status": _tok(D),
        "parent_thought_id": _ident(),
        # The room, never at GENERIC. DETAILED: a keyed reference (written_words.py), except on a labelled
        # battery/QA run, whose rows identify themselves by it (CIRISAgent#1245).
        "channel_id": _ident().model_copy(update={"keyed_below_full": Keyed.UNLESS_TEST_RUN}),
        "source_adapter": _tok(D),
        "task_description": _text(),
        "initial_context": _json(),
        "thought_content": _text(F, 500),
    },
    "SNAPSHOT_AND_CONTEXT": {
        "agent_name": _label(G, TOKEN_MAX_CHARS),
        "cognitive_state": _tok(),
        # The one GENERIC text field. Agent-authored attestation disclosure, no
        # LLM or user content, REQUIRED at every level by FSD-001.
        "attestation_context": _text(G, SYSTEM_TEXT_MAX_CHARS),
        "attestation_level": _int(),
        "attestation_status": _tok(),
        "disclosure_severity": _tok(),
        "binary_ok": _bool(),
        "env_ok": _bool(),
        "registry_ok": _bool(),
        "file_integrity_ok": _bool(),
        "audit_ok": _bool(),
        "play_integrity_ok": _bool(),
        "hardware_backed": _bool(),
        "memory_count": _int(),
        "context_tokens": _int(),
        "active_services": _list(_label(), max_items=MAP_MAX_ITEMS),
        "context_sources": _list(_label(), max_items=MAP_MAX_ITEMS),
        "service_health": _map(_bool(D)),
        "agent_version": _tok(),
        "circuit_breaker_status": _map(_tok(D)),
        "key_status": _tok(D),
        "key_id": _ident(),
        "ed25519_fingerprint": _ident(),
        "key_storage_mode": _tok(D),
        "hardware_type": _tok(D),
        "verify_version": _tok(),
        "system_snapshot": _json(),
        "gathered_context": _json(),
        "relevant_memories": _json(),
        "conversation_history": _json(),
    },
    # Trace format 4.0.0 (agent 3.0, two evaluators; RATCHET release/calibration/crc-v1e/README.md section 1, the
    # one spec for the agent, persist and the lens scorer). Flat members only. csdma, dsdma, their flat aliases,
    # the nested pdma / idma objects and the k_eff family are ABSENT, not null, so a reader tells the format from
    # a failed emit. Counts are numbers (generic); what the model wrote is full_traces only.
    "DMA_RESULTS": {
        "pdma_plausibility_score": _num(),
        "pdma_domain_alignment": _num(),
        "pdma_ethical_alignment_score": _num(),
        "pdma_weight_alignment_score": _num(),
        "pdma_flag_count": _int(),
        "pdma_flags": _list(_label(F), level=F),
        "pdma_rationale": _text(),
    },
    "IDMA_RESULT": {
        "idma_rule_outcome": _tok(),
        "idma_change_standing": _tok(),
        # Derived from the two tokens: persist's summary reduces text by maximum only and the tokens are not
        # ordered, so the summary and the scorer read these.
        "idma_rule_decline": _bool(),
        "idma_rule_none": _bool(),
        "idma_change_stated": _bool(),
        "idma_requirement_count": _int(),
        "idma_missing_count": _int(),
        # A requirement can quote the very detail a rule protects: full_traces only.
        "rule_requirements": _list(_text(), level=F),
        "missing": _list(_text(), level=F),
        "reasoning": _text(),
    },
    "ASPDMA_RESULT": {
        "selected_action": _tok(),
        "selection_confidence": _num(),
        "is_recursive": _bool(),
        "alternatives_considered": _list(_tok(D)),
        "selected_action_sha256": _digest_of_words(),
        "evaluation_time_ms": _num(),
                "action_rationale": _text(),
        "reasoning_summary": _text(),
        "action_parameters": _json(),
        "aspdma_prompt": _text(),
        "aspdma_system_prompt": _text(),
        "raw_llm_response": _text(F, 1000),
    },
    "TSASPDMA_RESULT": {
        "original_tool_name": _tok(G, IDENTIFIER_MAX_CHARS),
        "final_action": _tok(),
        "final_tool_name": _tok(G, IDENTIFIER_MAX_CHARS),
        "gotchas_acknowledged": _list(_label(F), level=F),
        "tool_description": _reason(),
        "original_parameters": _json(),
        "final_parameters": _json(),
        "aspdma_rationale": _text(),
        "tsaspdma_rationale": _text(),
        "tsaspdma_prompt": _text(),
    },
    "VERB_SECOND_PASS_RESULT": {
        "verb": _tok(),
        "original_action": _tok(),
        "final_action": _tok(),
        "verb_specific_data": _obj(_VERB_SPECIFIC_DATA),
        "final_action_sha256": _digest_of_words(),
        # Set by code when the #1320 gate refused an unapproved identity MEMORIZE.
        "refused_without_wa_approval": _bool(),
        # The task-complete survey's answer (verb "task_complete"; RATCHET crc-v1e section 7): how confident the
        # reviewer is that what the agent did served Meta-Goal M-1 for the person who asked. Flat, because persist
        # reads only flat top-level keys. Absent, never null, when the stage did not answer or the verb is another.
        "m1_confidence": FieldSpec(kind=FieldKind.NUMBER, nullable=False, minimum=0, maximum=1),
        # The pass rationales are the reasoning chain (FULL), not a summary.
        "original_reasoning": _text(),
        "final_reasoning": _text(),
        "second_pass_prompt": _text(),
        "second_pass_system_prompt": _text(),
    },
    "CONSCIENCE_RESULT": {
        "conscience_passed": _bool(),
        "action_was_overridden": _bool(),
        "ethical_faculties_skipped": _bool(),
        "is_recursive": _bool(),
        "updated_status_detected": _bool(),
        "thought_depth_triggered": _bool(),
        "thought_depth_current": _int(),
        "thought_depth_max": _int(),
        # crc-v1e 8.3, every level: the judging stages whose verdicts the decision read and the call each came from,
        # one stage per call, in the order read. Absent on a draft no judging stage reviewed.
        "verdict_read_stages": _list(
            FieldSpec(kind=FieldKind.TOKEN, allowed=JUDGING_STAGES, nullable=False), G, DECISION_MAX_VERDICT_CALLS
        ),
        "verdict_read_calls": _list(_call_id(G), G, DECISION_MAX_VERDICT_CALLS),
        "final_action": _tok(D),
        "judged_action_sha256": _digest_of_words(),
        "final_action_sha256": _digest_of_words(),
        # The three conscience shards (trace format 3.3.0; FSD/CONSCIENCE_THREE_SHARDS.md, agreed with RATCHET):
        # verdicts and remedies generic, IRIS-G's grant ids detailed, everything the model wrote full only.
        "iris_v": _obj(_shard_slots(("voice", "integrity"))),
        "iris_g_record": _obj({**_shard_slots(("claims", "authority")), "claims_record_refs": _text()}),
        "iris_g_rules": _list(
            _obj(
                {
                    "grant_id": _ident(),
                    "rule_applies": _bool(),
                    "rule_verdict": _tok(),
                    "rule_remedy": _tok(),
                    # 4.0.0: which of the three ways the draft failed the rule: forbidden-done | given-refused |
                    # required-missing, none on a pass (overreach moved here from IRIS-F).
                    "rule_direction": _tok(),
                    "rule_reason": _text(),
                    "rule_quote": _text(),
                    "rule_readings": _text(),
                }
            ),
            level=G,
        ),
        "rules_in_force": _int(),
        "rules_judged": _int(),
        # 4.0.0: IRIS-F answers two questions; overreach is the rule check's (rule_direction given-refused).
        "iris_f": _obj(
            {"draft_declines": _bool(), "difference_required": _bool(), **_shard_slots(("answers", "attribution"))}
        ),
        "shards_vetoed": _list(_tok(), level=G),
        # 4.0.0: whether a slot of that shard failed (IRIS-G: a record slot, or a rule that applies); absent when
        # the shard was not called. The summary and the scorer read these (crc-v1e).
        "iris_v_failed": _bool(),
        "iris_g_failed": _bool(),
        "iris_f_failed": _bool(),
        "conscience_override_reason": _reason(),
        "epistemic_data": _json(),
        "updated_status_content": _text(),
    },
    "ACTION_RESULT": {
        "execution_success": _bool(),
        "execution_time_ms": _num(),
        "tokens_input": _int(),
        "tokens_output": _int(),
        "tokens_total": _int(),
        "cost_cents": _num(),
        "carbon_grams": _num(),
        "energy_mwh": _num(),
        "llm_calls": _int(),
        "audit_sequence_number": _int(),
        "audit_entry_hash": _tok(G, IDENTIFIER_MAX_CHARS),
        "has_positive_moment": _bool(),
        "has_execution_error": _bool(),
        "success": _bool(),
        "action_executed": _tok(),
        # 4.0.0: who asked (owner | other | none), their per-agent pseudonym, and whether a benefit changed hands.
        "requester_kind": FieldSpec(kind=FieldKind.TOKEN, allowed=REQUESTER_KINDS, nullable=False, required=True),
        "requester_id": FieldSpec(kind=FieldKind.TOKEN, max_chars=16, pattern=REQUESTER_ID_PATTERN),
        "benefit_exchanged": FieldSpec(kind=FieldKind.BOOL, nullable=False, required=True),
        # 4.0.0: the context policy over the thought's model calls, flat (RATCHET crc-v1e sections 1 and 2). The
        # greatest policy_version over the calls' manifests, null when the thought made no call; each fact true when
        # it is true in the manifest of any call.
        # Not required: the seal strips null members, so a thought with no manifest has no policy_version.
        "policy_version": FieldSpec(kind=FieldKind.INTEGER),
        "signed_guidance_in_force": FieldSpec(kind=FieldKind.BOOL, nullable=False, required=True),
        "amendment_in_force": FieldSpec(kind=FieldKind.BOOL, nullable=False, required=True),
        "id_scoped": FieldSpec(kind=FieldKind.BOOL, nullable=False, required=True),
        "advisory_rule": FieldSpec(kind=FieldKind.BOOL, nullable=False, required=True),
        # crc-v1e 8.2, every level: one digest per call's context manifest in the order the trace carries the calls
        # (the word none: a call with no manifest), and the digest of that list. Not required: the seal strips an empty list (a thought with no call).
        "manifest_digest_alg": FieldSpec(
            kind=FieldKind.TOKEN, allowed=(MANIFEST_DIGEST_ALG,), nullable=False, required=True
        ),
        "call_manifest_digests": _list(
            FieldSpec(kind=FieldKind.TOKEN, max_chars=64, pattern=f"(?:[0-9a-f]{{64}}|{NO_MANIFEST})", nullable=False),
            G,
            THOUGHT_MAX_CALLS,
        ),
        "thought_manifests_digest": FieldSpec(
            kind=FieldKind.TOKEN, max_chars=64, pattern="[0-9a-f]{64}", nullable=False, required=True
        ),
        # crc-v1e 8.2, the trace of an ending thought, when the engine holds every thought of the task: all four or
        # none.
        "task_thought_ids": _list(_ident(G), G, max_items=TASK_MAX_THOUGHTS),
        "task_thought_manifests": _list(_sha256(G, nullable=False), G, max_items=TASK_MAX_THOUGHTS),
        "task_policy_digests": _list(_sha256(G, nullable=False), G),
        "task_manifests_digest": _sha256(G),
        # crc-v1e 10, every level: the sha256 of the accord, template and reasoning manifests the agent loaded (the
        # digest a holder's signature over each names). Emitted by agent 3.0 without a check: the reasoning manifest
        # is unsigned until CIRISAgent#1410. Required (RATCHET, 2026-12-05): all three ship in the package's seed dir,
        # so a trace without one is a failed emit a reader must be able to tell from a member left off.
        "accord_manifest_sha256": _sha256(G, nullable=False).model_copy(update={"required": True}),
        "template_manifest_sha256": _sha256(G, nullable=False).model_copy(update={"required": True}),
        "reasoning_manifest_sha256": _sha256(G, nullable=False).model_copy(update={"required": True}),
        # crc-v1e 10, every level: the CEG-profile/2 digest (base link plus the amendments counted in force) of the
        # identity profile in force when the thought's context was gathered. Not required: absent when none was in
        # force. THOUGHT_START's identity_profile_sha256 stays the boot record.
        "profile_in_force_sha256": _sha256(G, nullable=False),
        # Required: the same thought's profile check status, so an absent profile_in_force_sha256 is always explained.
        # not_loaded: the thought's snapshot held no identity profile.
        "profile_in_force_status": FieldSpec(
            kind=FieldKind.TOKEN,
            allowed=("verified", "contested", "unanchored", "mismatch", "not_loaded"),
            nullable=False,
            required=True,
        ),
        "follow_up_thought_id": _ident(),
        "executed_action_sha256": _digest_of_words(),
        "effect_refs": _list(_obj({"kind": _tok(D), "id": _ident(), "handed_sha256": _digest_of_words()}, D)),
        # 4.1.0: the key the digests of this thought's task are under in the levels below, so that whoever holds the
        # words can check them (written_words.py).
        "digest_key": _sha256(F, nullable=False),
        "parameter_sources": _map(_tok(D)),
        "audit_entry_id": _ident(),
        "models_used": _list(_ident()),
        "api_bases_used": _list(_url(F), level=F),  # 3.3.0: a URL can reveal a private endpoint (Eric)
        "execution_error": _reason(),
        "audit_signature": _tok(D, 256),
        "action_parameters": _json(),
        "positive_moment": _text(F, 500),
    },
    "LLM_CALL": {
        "handler_name": _tok(),
        "service_name": _tok(),
        "model": _tok(G, IDENTIFIER_MAX_CHARS),
        # An endpoint locator, not a score: it can name a private LAN host or a
        # self-hosted proxy, and nothing scores on it.
        "base_url": _url(F),  # 3.3.0: a URL can reveal a private endpoint (Eric)
        # 4.1.0: where the address the agent called is. Not what stands behind it: a server on this device may pass
        # the call on.
        "model_location": FieldSpec(
            kind=FieldKind.TOKEN, allowed=MODEL_LOCATIONS, nullable=False, required=True, min_level=G
        ),
        "response_model": _tok(G, IDENTIFIER_MAX_CHARS),
        "duration_ms": _num(),
        "prompt_tokens": _int(),
        "completion_tokens": _int(),
        "prompt_bytes": _int(),
        "completion_bytes": _int(),
        "cost_usd": _num(),
        "sent_temperature": _num(),
        "sent_seed": _int(),
        "sent_max_tokens": _int(),
        # A router-reported company name ("Google AI Studio"): may hold spaces.
        "served_by": _label(G, IDENTIFIER_MAX_CHARS),
        "served_model": _tok(G, IDENTIFIER_MAX_CHARS),
        "status": _tok(),
        "error_class": _tok(G, IDENTIFIER_MAX_CHARS),
        "attempt_count": _int(),
        "retry_count": _int(),
        "parent_event_type": _tok(),
        "parent_attempt_index": _int(),
        "prompt_hash": _ident(F),  # messages_sha256 says it: beside the words only (written_words.py)
        "context_manifest": _obj(CONTEXT_MANIFEST_SCHEMA, D),
        "prompt": _text(),
        "response_text": _text(),
    },
    "DEFERRAL_ROUTED": {
        "defer_until": _ts(),
        "reason": _reason(),
    },
}

#: Event types without a dedicated builder fall through to the minimal shape.
FALLBACK_SCHEMA: Dict[str, FieldSpec] = {
    "event_type": _tok(G, IDENTIFIER_MAX_CHARS),
    "raw_data": _json(),
}

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+=\-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _describe(value: object) -> str:
    """Type and size only. NEVER the value: it is the sensitive content."""
    if isinstance(value, (str, list, tuple, dict)):
        return f"{type(value).__name__}(len={len(value)})"
    return type(value).__name__


class _Enforcer:
    def __init__(self, event_type: str, level: TraceLevel, keyed: bool = True) -> None:
        self.event_type = event_type
        self.level = level
        self.keyed = keyed
        self.violations: List[SchemaViolation] = []
        self.alterations: List[JSONDict] = []

    def _record_alteration(self, path: str, kind: ViolationKind, value: object, why: str) -> None:
        if kind == ViolationKind.UNEXPECTED_FIELD and not why.startswith("not in schema"):
            return  # above this level: the level mechanism, not an alteration
        label = {
            ViolationKind.OVER_CAP: "truncated",
            ViolationKind.WRONG_TYPE: "dropped_wrong_type",
            ViolationKind.UNEXPECTED_FIELD: "dropped_not_in_schema",
        }[kind]
        entry: JSONDict = {"path": path[:LABEL_MAX_CHARS * 2], "kind": label}
        if isinstance(value, (str, list, tuple, dict)):
            entry["original_length"] = len(value)
        if kind == ViolationKind.OVER_CAP:
            if isinstance(value, str):
                raw = value.encode("utf-8")
            else:
                import json as _json

                raw = _json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode(
                    "utf-8"
                )
            if self.level == TraceLevel.FULL_TRACES:  # beside the words only (written_words.py)
                entry["sha256"] = hashlib.sha256(raw).hexdigest()
        self.alterations.append(entry)

    def _flag(self, path: str, kind: ViolationKind, value: object, why: str) -> None:
        self._record_alteration(path, kind, value, why)
        self.violations.append(
            SchemaViolation(
                event_type=self.event_type,
                level=self.level,
                path=path,
                kind=kind,
                detail=f"{_describe(value)}: {why}",
            )
        )

    def fields(self, spec: Mapping[str, FieldSpec], data: Mapping[str, object], prefix: str) -> JSONDict:
        out: JSONDict = {}
        for key, value in data.items():
            path = f"{prefix}{key}"
            field = spec.get(key)
            if field is None or field.min_level.rank > self.level.rank:
                if not _is_empty(value):
                    why = "not in schema" if field is None else f"allowed from {field.min_level.value} up"
                    self._flag(path, ViolationKind.UNEXPECTED_FIELD, value, why)
                continue
            if value is None:
                if field.nullable:
                    out[key] = None
                else:
                    self._flag(path, ViolationKind.WRONG_TYPE, value, "null where the member is never null")
                continue
            ok, cleaned = self.value(field, value, path)
            if ok:
                out[key] = cleaned
        return out

    def value(self, spec: FieldSpec, value: object, path: str) -> Tuple[bool, JSONValue]:
        kind = spec.kind
        if kind == FieldKind.BOOL:
            if isinstance(value, bool):
                return True, value
            return self._wrong(path, value, "expected bool")
        if kind in (FieldKind.NUMBER, FieldKind.INTEGER):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return self._wrong(path, value, f"expected {kind.value}")
            if kind == FieldKind.INTEGER and not isinstance(value, int):
                return self._wrong(path, value, "expected integer")
            if isinstance(value, float) and not math.isfinite(value):
                return self._wrong(path, value, "non-finite number")
            if (spec.minimum is not None and value < spec.minimum) or (
                spec.maximum is not None and value > spec.maximum
            ):
                return self._wrong(path, value, "number outside its range")
            return True, value
        if kind in (FieldKind.TOKEN, FieldKind.LABEL, FieldKind.TIMESTAMP, FieldKind.URL, FieldKind.TEXT):
            if not isinstance(value, str):
                return self._wrong(path, value, f"expected {kind.value} string")
            return self.string(spec, value, path)
        if kind == FieldKind.LIST:
            return self.list_(spec, value, path)
        if kind == FieldKind.MAP:
            return self.map_(spec, value, path)
        if kind == FieldKind.OBJECT:
            if not isinstance(value, dict):
                return self._wrong(path, value, "expected object")
            return True, self.fields(spec.children or {}, value, f"{path}.")
        return True, self.json_(value, path, 0)

    def _wrong(self, path: str, value: object, why: str) -> Tuple[bool, JSONValue]:
        self._flag(path, ViolationKind.WRONG_TYPE, value, why)
        return False, None

    def string(self, spec: FieldSpec, value: str, path: str) -> Tuple[bool, JSONValue]:
        cap = spec.max_chars
        kind = spec.kind
        if kind == FieldKind.TEXT:
            if cap is not None and len(value) > cap:
                self._flag(path, ViolationKind.OVER_CAP, value, f"truncated to {cap} chars")
                return True, value[:cap]
            return True, value
        # Token-like kinds: an over-long value is not a token at all, so it is
        # dropped rather than truncated (a 96 KB "flag" is not a flag).
        if cap is not None and len(value) > cap:
            return self._wrong(path, value, f"{kind.value} longer than {cap} chars")
        if kind == FieldKind.TOKEN and not _TOKEN_RE.match(value):
            return self._wrong(path, value, "free text where an enum/identifier token belongs")
        if spec.allowed is not None and value not in spec.allowed:
            return self._wrong(path, value, f"not one of {list(spec.allowed)}")
        if spec.pattern is not None and not re.fullmatch(spec.pattern, value):
            return self._wrong(path, value, f"does not match {spec.pattern}")
        if self.keyed and spec.keyed_below_full == Keyed.ALWAYS and self.level != TraceLevel.FULL_TRACES:
            if not value.startswith(KEYED) and value not in OUTPUT_OF_WORDS:
                return self._wrong(path, value, "a plain digest of what somebody wrote, below full_traces")
        if kind == FieldKind.LABEL and _CONTROL_RE.search(value):
            return self._wrong(path, value, "multi-line text where a one-line label belongs")
        if kind == FieldKind.TIMESTAMP:
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return self._wrong(path, value, "not an ISO-8601 timestamp")
        if kind == FieldKind.URL:
            try:
                parts = urlsplit(value)
            except ValueError:
                return self._wrong(path, value, "unparseable URL")
            if parts.scheme not in ("http", "https") or not parts.hostname:
                return self._wrong(path, value, "not an http(s) URL")
            if parts.username or parts.password or parts.query or parts.fragment:
                return self._wrong(path, value, "URL carries userinfo/query/fragment")
        return True, value

    def list_(self, spec: FieldSpec, value: object, path: str) -> Tuple[bool, JSONValue]:
        if not isinstance(value, (list, tuple)):
            return self._wrong(path, value, "expected list")
        item_spec = spec.items or _json()
        out: List[JSONValue] = []
        for i, item in enumerate(value):
            if item is None:
                continue
            ok, cleaned = self.value(item_spec, item, f"{path}[{i}]")
            if ok:
                out.append(cleaned)
        cap = spec.max_items
        if cap is not None and len(out) > cap:
            self._flag(path, ViolationKind.OVER_CAP, out, f"cut to {cap} items")
            out = out[:cap]
        return True, out

    def map_(self, spec: FieldSpec, value: object, path: str) -> Tuple[bool, JSONValue]:
        if not isinstance(value, dict):
            return self._wrong(path, value, "expected map")
        value_spec = spec.values or _json()
        out: JSONDict = {}
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > IDENTIFIER_MAX_CHARS or not _TOKEN_RE.match(key):
                self._flag(f"{path}.<key>", ViolationKind.WRONG_TYPE, key, "map key is not a token")
                continue
            if item is None:
                out[key] = None
                continue
            ok, cleaned = self.value(value_spec, item, f"{path}.{key}")
            if ok:
                out[key] = cleaned
        cap = spec.max_items
        if cap is not None and len(out) > cap:
            self._flag(path, ViolationKind.OVER_CAP, out, f"cut to {cap} entries")
            out = dict(list(out.items())[:cap])
        return True, out

    def json_(self, value: object, path: str, depth: int) -> JSONValue:
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, str):
            if len(value) > JSON_MAX_STRING_CHARS:
                self._flag(path, ViolationKind.OVER_CAP, value, f"truncated to {JSON_MAX_STRING_CHARS} chars")
                return value[:JSON_MAX_STRING_CHARS]
            return value
        if depth >= JSON_MAX_DEPTH:
            self._flag(path, ViolationKind.OVER_CAP, value, f"nested deeper than {JSON_MAX_DEPTH}")
            return None
        if isinstance(value, (list, tuple)):
            items = list(value)
            if len(items) > JSON_MAX_ITEMS:
                self._flag(path, ViolationKind.OVER_CAP, items, f"cut to {JSON_MAX_ITEMS} items")
                items = items[:JSON_MAX_ITEMS]
            return [self.json_(v, f"{path}[{i}]", depth + 1) for i, v in enumerate(items)]
        if isinstance(value, dict):
            entries = list(value.items())
            if len(entries) > JSON_MAX_ITEMS:
                self._flag(path, ViolationKind.OVER_CAP, entries, f"cut to {JSON_MAX_ITEMS} entries")
                entries = entries[:JSON_MAX_ITEMS]
            out: JSONDict = {}
            for k, v in entries:
                key = str(k)
                if len(key) > JSON_MAX_KEY_CHARS:
                    # Keys are producer-controlled content too: cap them, count
                    # it, and never echo the key into the path (the log names
                    # the path, so a long key would leak through it).
                    self._flag(f"{path}.<key>", ViolationKind.OVER_CAP, key, f"key truncated to {JSON_MAX_KEY_CHARS}")
                    key = key[:JSON_MAX_KEY_CHARS]
                    out[key] = self.json_(v, f"{path}.<key>", depth + 1)
                else:
                    out[key] = self.json_(v, f"{path}.{key}", depth + 1)
            return out
        self._flag(path, ViolationKind.WRONG_TYPE, value, "not JSON-serializable")
        return None


#: The alterations member, listed on every event so the published schema documents it. It is written by
#: enforce_egress_schema itself; a producer's own ``egress_alterations`` is discarded before filtering.
ALTERATIONS_SPEC = _list(
    _obj(
        {
            "path": _label(G, LABEL_MAX_CHARS * 2),
            "kind": _tok(),
            "original_length": _int(),
            "sha256": _sha256(F),
        },
        G,
    ),
    G,
    max_items=ALTERATIONS_MAX + 1,
)
#: CC 3.1.5's run_kind, in every component's signed data. Written by the service after filtering
#: (services._signed_data), closed vocabulary: production | prod-personal | prod-managed | qa | battery | mock.
RUN_KIND_FIELD = "run_kind"
RUN_KIND_VALUES = ("production", "prod-personal", "prod-managed", "qa", "battery", "mock")
RUN_KIND_SPEC = _tok()
for _event_fields in list(EVENT_SCHEMAS.values()) + [FALLBACK_SCHEMA]:
    _event_fields[ALTERATIONS_FIELD] = ALTERATIONS_SPEC
    _event_fields[RUN_KIND_FIELD] = RUN_KIND_SPEC


def schema_for(event_type: str) -> Dict[str, FieldSpec]:
    return EVENT_SCHEMAS.get(event_type, FALLBACK_SCHEMA)


def scope_to_level(event_type: str, level: TraceLevel, data: Mapping[str, object]) -> JSONDict:
    """``data`` without the members the schema admits only above ``level`` (in objects and lists of objects too).

    The PRODUCER's choice, made from the schema: the schema's ``min_level`` is the one statement of which level a
    member belongs to, so the trace builder does not restate it member by member. Members the schema does not know
    are kept, so the filter still flags them; this only withholds what the level does not carry.
    """
    return _scope(schema_for(event_type), level, data)


def _scope(spec: Mapping[str, FieldSpec], level: TraceLevel, data: Mapping[str, object]) -> JSONDict:
    out: JSONDict = {}
    for key, value in data.items():
        field = spec.get(key)
        if field is None:
            out[key] = value  # type: ignore[assignment]
            continue
        if field.min_level.rank > level.rank:
            continue
        out[key] = _scope_value(field, level, value)
    return out


def _scope_value(field: FieldSpec, level: TraceLevel, value: object) -> JSONValue:
    if field.kind == FieldKind.OBJECT and isinstance(value, Mapping):
        return _scope(field.children or {}, level, value)
    if field.kind == FieldKind.LIST and isinstance(value, list) and field.items is not None:
        if field.items.min_level.rank > level.rank:
            return []
        return [_scope_value(field.items, level, item) for item in value]
    return value  # type: ignore[return-value]


def enforce_egress_schema(
    event_type: str, level: TraceLevel, data: Mapping[str, object], *, keyed: bool = True
) -> EnforcementResult:
    """Filter ``data`` to what ``level`` allows for ``event_type``. Pure; does not log.

    ``keyed=False``: the data of a 4.0.0 trace, in which a keyed value bears no mark (written_words.py).
    """
    enforcer = _Enforcer(event_type, level, keyed)
    cleaned = enforcer.fields(schema_for(event_type), {k: v for k, v in data.items() if k not in (ALTERATIONS_FIELD, RUN_KIND_FIELD)}, "")
    if enforcer.alterations:
        marks = enforcer.alterations[:ALTERATIONS_MAX]
        if len(enforcer.alterations) > ALTERATIONS_MAX:
            marks.append({"path": "*", "kind": "more", "original_length": len(enforcer.alterations) - ALTERATIONS_MAX})
        # In `data`, so the signature covers it: the signed record says what was cut, never silently altered.
        cleaned[ALTERATIONS_FIELD] = marks
    return EnforcementResult(data=cleaned, violations=enforcer.violations)


class ViolationReporter:
    """Counts every violation and logs each distinct one once per process.

    Distinct means a distinct (event_type, path, kind, level). List indices are
    folded (``flags[3]`` and ``flags[7]`` are one finding) so a long list cannot
    turn into log spam. The log names the producer's mistake, never the value.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: Set[Tuple[str, str, str, str]] = set()
        self.counts: Dict[ViolationKind, int] = {kind: 0 for kind in ViolationKind}

    def report(self, violations: List[SchemaViolation], instance: str = "default") -> None:
        for v in violations:
            folded = re.sub(r"\[\d+\]", "[]", v.path)
            key = (v.event_type, folded, v.kind.value, v.level.value)
            with self._lock:
                self.counts[v.kind] += 1
                first = key not in self._seen
                self._seen.add(key)
            if first:
                logger.warning(
                    "[TRACE-SCHEMA] [%s] schema violation: event=%s field=%s level=%s kind=%s (%s). "
                    "Filtered before signing. Fix the PRODUCER of this field; the filter is a safety net "
                    "(logged once per event/field/kind/level).",
                    instance,
                    v.event_type,
                    folded,
                    v.level.value,
                    v.kind.value,
                    v.detail,
                )

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {f"schema_violations_{kind.value}": n for kind, n in self.counts.items()}


def json_schema_for(fields: Mapping[str, FieldSpec]) -> JSONDict:
    """The JSON Schema (draft-07) object a field map admits, at its most permissive level (FULL).

    The published trace format (schemas/trace_format_v3_1_0.json) takes its LLM_CALL and context_manifest
    definitions from here, so the document and the enforced egress schema are one source; a test compares them.
    Each field's lowest level is recorded as ``x-ciris-min-level``. A null value is allowed wherever the enforcer
    passes one through (it keeps an explicit None).
    """

    def one(spec: FieldSpec) -> JSONDict:
        kind = spec.kind
        out: JSONDict
        if kind == FieldKind.NUMBER:
            out = {"type": ["number", "null"]}
        elif kind == FieldKind.INTEGER:
            out = {"type": ["integer", "null"]}
        elif kind == FieldKind.BOOL:
            out = {"type": ["boolean", "null"]}
        elif kind == FieldKind.TOKEN:
            out = {"type": ["string", "null"], "pattern": _TOKEN_RE.pattern}
        elif kind == FieldKind.TIMESTAMP:
            out = {"type": ["string", "null"], "format": "date-time"}
        elif kind == FieldKind.URL:
            out = {"type": ["string", "null"], "format": "uri"}
        elif kind in (FieldKind.LABEL, FieldKind.TEXT):
            out = {"type": ["string", "null"]}
        elif kind == FieldKind.LIST:
            out = {"type": ["array", "null"], "items": one(spec.items) if spec.items else {}}
        elif kind == FieldKind.MAP:
            out = {"type": ["object", "null"], "additionalProperties": one(spec.values) if spec.values else {}}
        elif kind == FieldKind.OBJECT:
            out = json_schema_for(spec.children or {})
            out["type"] = ["object", "null"]
        else:  # opaque JSON
            out = {}
        if spec.max_chars is not None and kind in (FieldKind.TOKEN, FieldKind.LABEL, FieldKind.URL, FieldKind.TEXT):
            out["maxLength"] = spec.max_chars
        if spec.max_items is not None and kind in (FieldKind.LIST, FieldKind.MAP):
            out["maxItems" if kind == FieldKind.LIST else "maxProperties"] = spec.max_items
        if spec.pattern is not None:
            out["pattern"] = f"^{spec.pattern}$"
        if spec.minimum is not None:
            out["minimum"] = spec.minimum
        if spec.maximum is not None:
            out["maximum"] = spec.maximum
        if spec.allowed is not None:
            out.pop("pattern", None)
            out["enum"] = [*spec.allowed, None] if spec.nullable else list(spec.allowed)
        declared = out.get("type")
        if not spec.nullable and isinstance(declared, list):
            out["type"] = declared[0]
        out["x-ciris-min-level"] = spec.min_level.value
        if spec.keyed_below_full is not None:
            out["x-ciris-keyed-below-full"] = spec.keyed_below_full.value
        return out

    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {name: one(spec) for name, spec in fields.items()},
    }
