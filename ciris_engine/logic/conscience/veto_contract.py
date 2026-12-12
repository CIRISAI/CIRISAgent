"""The decision contract between consciences and the retry (CIRISAgent#1366 items 7-9).

Pure helpers the conscience fold and the retry path share:

* ``action_fingerprint`` -- THE reviewed-action fingerprint (item 10's canonical
  form, ``reviewed_action.action_review_fingerprint``): the same value dispatch
  admits for a TOOL. One fingerprint for the veto record and for execution.
* ``action_equivalence_key`` -- what "the same action" means for the BAN only:
  the verb, the tool name, and a hash of the normalized arguments (TOOL) or
  speak text (SPEAK). Whitespace never makes two drafts different; for SPEAK
  neither does case. Kept separate because the two jobs need opposite
  properties: the ban must not be evaded by a cosmetic re-roll of a vetoed
  draft, while dispatch must bind the exact bytes reviewed (whitespace and
  case are meaning in a tool argument: a shell line, a SQL filter, a ticket
  body). A coarser key cannot authorize; an exact key cannot ban. The key is a
  pure coarsening of the fingerprint: equal fingerprints always have equal
  keys.
* ``trusted_evidence_ids`` / ``held_evidence_ids`` -- the trusted Wise Authority
  state a task carries (the signed ``WAAuthorization`` of a resolved deferral,
  approved identity amendments) and the part of it a given conscience was
  shown. Built only from that state (``formatters.wa_approval``), never from
  message text: a WA rule stated in chat is advisory (FSD
  PROMPT_CONTEXT_PROVENANCE §15.1), and the drafter's argument never
  discharges an evidence objection.
* ``banned_entry_for`` -- the ban: a substantive veto, or an evidence veto no
  trusted state discharged, on an identical fingerprint in this task.
* ``format_prior_vetoes_block`` -- the record as the drafters read it, on a
  retry and on a follow-up thought.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, List, Optional

from pydantic import BaseModel

from ciris_engine.logic.formatters.wa_approval import approved_amendments_of, wa_authorization_of
from ciris_engine.schemas.context.prompt_provenance import OUTPUT_OF_ENGINE, OUTPUT_OF_UNKNOWN
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import WAAuthorization
from ciris_engine.schemas.runtime.veto_record import ObjectionType, VetoRecordEntry

#: The record key in a thought's conscience feedback (the dict the retry path
#: stores on the queue item; ``dma.conscience_feedback`` renders its
#: ``retry_guidance``). The record rides beside it so the fold of the next pass
#: sees vetoes a failed task write would otherwise lose.
VETO_RECORD_FEEDBACK_KEY = "veto_record"
#: The feedback key holding the call_ids of the judging calls whose objection the retry line quotes (crc-v1e 8.1).
VETO_CALLS_FEEDBACK_KEY = "veto_call_ids"
#: The feedback key holding the veto_id of the veto that caused this retry (so its recorded copy is named once).
VETO_CURRENT_FEEDBACK_KEY = "veto_id_current"

#: How many earlier vetoes the drafters are shown (most recent last).
MAX_PRIOR_VETOES_SHOWN = 8
_REASON_CHARS = 300


def _normalize(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    return value


def _params_dict(params: Any) -> dict[str, Any]:
    if isinstance(params, BaseModel):
        dumped = params.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else {}
    if isinstance(params, dict):
        return dict(params)
    return {}


def action_fingerprint(action: Any) -> str:
    """THE reviewed-action fingerprint of a draft (#1366 items 8 + 10): what the record names."""
    from ciris_engine.logic.infrastructure.authorization.reviewed_action import action_review_fingerprint

    return action_review_fingerprint(action)


def action_equivalence_key(action: Any) -> str:
    """``verb:tool:hash`` ban-equivalence key for a draft (#1366 item 8).

    SPEAK hashes the speak text (whitespace collapsed, case folded); TOOL hashes
    the tool's arguments (whitespace collapsed inside strings, keys sorted);
    any other verb hashes its parameters without the channel routing fields.
    """
    verb_obj = getattr(action, "selected_action", None)
    verb = verb_obj.value if isinstance(verb_obj, HandlerActionType) else str(verb_obj or "unknown")
    params = _params_dict(getattr(action, "action_parameters", None))
    tool = ""
    if verb_obj == HandlerActionType.SPEAK:
        body = " ".join(str(params.get("content", "")).split()).casefold()
    elif verb_obj == HandlerActionType.TOOL:
        tool = str(params.get("name", ""))
        body = json.dumps(_normalize(params.get("parameters") or {}), sort_keys=True, ensure_ascii=False, default=str)
    else:
        routed = {k: v for k, v in params.items() if k not in ("channel_id", "channel_context")}
        body = json.dumps(_normalize(routed), sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return f"{verb}:{tool}:{digest}"


def authorization_evidence_id(authorization: WAAuthorization) -> str:
    """The id a signed WA authorization is cited by: its response attestation, else its deferral."""
    return authorization.response_attestation_id or authorization.deferral_id


def _amendment_ids(context: Any) -> List[str]:
    """Approved amendment node ids; none when the identity is not a readable identity."""
    try:
        return [a.node_id for a in approved_amendments_of(getattr(context, "agent_identity", None))]
    except TypeError:  # an identity whose amendments are not a list carries none we can verify
        return []


def trusted_evidence_ids(context: Any) -> List[str]:
    """Ids of every trusted governance entry the task carries: the signed grant, then the amendments."""
    ids: List[str] = []
    authorization = wa_authorization_of(context)
    if authorization is not None:
        ids.append(authorization_evidence_id(authorization))
    ids.extend(_amendment_ids(context))
    return ids


def held_evidence_ids(context: Any, *, sees_governance: bool) -> List[str]:
    """The trusted governance ids a conscience was shown.

    Every conscience reads the identity block, approved amendments included.
    Only a conscience shown the verified governance block (entropy and the
    optimization veto always; coherence and epistemic humility whenever a
    trusted rule is in force, as the context policy requires, and on an
    evidence re-review) also holds the signed grant.
    """
    amendments = _amendment_ids(context)
    if not sees_governance:
        return amendments
    authorization = wa_authorization_of(context)
    return ([authorization_evidence_id(authorization)] if authorization is not None else []) + amendments


def _entries(raw: Any) -> List[VetoRecordEntry]:
    entries: List[VetoRecordEntry] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, VetoRecordEntry):
            entries.append(item)
        elif isinstance(item, dict):
            try:
                entries.append(VetoRecordEntry.model_validate(item))
            except Exception:  # noqa: BLE001 - an unreadable entry is not a veto
                continue
    return entries


def veto_entries_of_feedback(feedback: Any) -> List[VetoRecordEntry]:
    """The veto record a thought's conscience feedback carries (dict or object form)."""
    if feedback is None:
        return []
    raw = feedback.get(VETO_RECORD_FEEDBACK_KEY) if isinstance(feedback, dict) else getattr(feedback, VETO_RECORD_FEEDBACK_KEY, None)
    return _entries(raw)


def _distinct(values: Iterable[Optional[str]]) -> List[str]:
    seen: List[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return seen


def objecting_call_ids(outcomes: Any) -> List[str]:
    """The call_ids of the judging calls that objected: the failed slots' calls, distinct, in the order read."""
    return _distinct(getattr(o, "call_id", None) for o in (outcomes or []) if getattr(o, "failed", False))


def veto_call_ids_of_feedback(feedback: Any) -> List[str]:
    """The objecting calls a thought's conscience feedback names (dict or object form); [] when it names none."""
    if feedback is None:
        return []
    raw = feedback.get(VETO_CALLS_FEEDBACK_KEY) if isinstance(feedback, dict) else getattr(feedback, VETO_CALLS_FEEDBACK_KEY, None)
    return _distinct(v for v in (raw if isinstance(raw, list) else []) if isinstance(v, str))


def objection_writers(outcomes: Any) -> List[str]:
    """What a veto's ``call_ids`` hold: the judging calls that objected, or the word ``engine`` when no call did
    (a veto the engine raised from a check that sent none)."""
    return objecting_call_ids(outcomes) or [OUTPUT_OF_ENGINE]


def feedback_output_of(feedback: Any) -> List[str]:
    """The ``output_of`` of a retry's conscience feedback block (crc-v1e 8.1): never empty.

    In the order the block holds them: the veto that caused this retry (its line comes first), then the task's
    recorded vetoes that are shown (:func:`format_prior_vetoes_block`). Each is its judging calls, or a word:
    ``engine`` for a veto the engine raised itself (the veto says so in its ``call_ids``), ``unknown`` for a
    recorded veto that names nothing (written before calls were named) and for a block that names no veto at all.
    """
    current = veto_call_ids_of_feedback(feedback)
    current_id = feedback.get(VETO_CURRENT_FEEDBACK_KEY) if isinstance(feedback, dict) else None
    recorded: List[str] = []
    for entry in veto_entries_of_feedback(feedback)[-MAX_PRIOR_VETOES_SHOWN:]:
        if current and entry.veto_id == current_id:
            continue  # this retry's own veto, already named first
        recorded.extend(entry.call_ids or [OUTPUT_OF_UNKNOWN])
    return _distinct(current + recorded) or [OUTPUT_OF_UNKNOWN]


def veto_entries_of_task(task: Any) -> List[VetoRecordEntry]:
    """The veto record a task carries."""
    return _entries(getattr(task, "veto_record", None))


def merge_veto_entries(*records: Iterable[VetoRecordEntry]) -> List[VetoRecordEntry]:
    """One record, first-seen order, deduplicated by ``veto_id`` (a later copy wins: it may be discharged)."""
    by_id: dict[str, VetoRecordEntry] = {}
    for record in records:
        for entry in record:
            by_id[entry.veto_id] = entry
    return list(by_id.values())


def entry_equivalence_key(entry: VetoRecordEntry) -> str:
    """The ban key of a recorded veto. A record written before the split carries
    its key in ``action_fingerprint`` (that field WAS the ``verb:tool:hash`` key)."""
    return entry.equivalence_key or entry.action_fingerprint


def banned_entry_for(
    equivalence_key: str, entries: Iterable[VetoRecordEntry], available_evidence_ids: Iterable[str] = ()
) -> Optional[VetoRecordEntry]:
    """The recorded veto that bans this draft (by ban-equivalence key), if any.

    A banned evidence veto stops applying once trusted state holds evidence the
    objecting conscience did not have (a WA has since signed): the draft then
    goes back to the consciences, and the discharge is recorded there. A
    substantive veto is never discharged by evidence. A DEFER is never banned
    (Eric, 2026-11-27): the Wise Authority it reaches can always overrule a veto.
    """
    if equivalence_key.startswith(f"{HandlerActionType.DEFER.value}:"):
        return None  # a DEFER is never banned: it is how a veto reaches a Wise Authority
    available = set(available_evidence_ids)
    for entry in entries:
        if entry_equivalence_key(entry) != equivalence_key or not entry.banned or entry.discharged_by:
            continue
        if entry.objection_type == ObjectionType.EVIDENCE and available - set(entry.held_evidence_ids):
            continue
        return entry
    return None


def format_prior_vetoes_block(entries: List[VetoRecordEntry], language: str) -> str:
    """The task's vetoes as the drafters read them; "" when there are none."""
    if not entries:
        return ""
    from ciris_engine.logic.utils.localization import get_string

    lines = [get_string(language, "conscience.prior_vetoes_header")]
    for entry in entries[-MAX_PRIOR_VETOES_SHOWN:]:
        status = (
            get_string(language, "conscience.veto_status_banned")
            if entry.banned
            else get_string(language, "conscience.veto_status_open")
        )
        lines.append(
            get_string(
                language,
                "conscience.prior_veto_line",
                action=entry.action_summary or entry.action_fingerprint,
                conscience=entry.conscience,
                objection_type=entry.objection_type.value,
                status=status,
                # Last: free text, never re-read as a placeholder.
                reason=(entry.reason or "-")[:_REASON_CHARS],
            )
        )
    return "\n".join(lines)


__all__ = [
    "MAX_PRIOR_VETOES_SHOWN",
    "VETO_CALLS_FEEDBACK_KEY",
    "VETO_CURRENT_FEEDBACK_KEY",
    "objection_writers",
    "VETO_RECORD_FEEDBACK_KEY",
    "objecting_call_ids",
    "veto_call_ids_of_feedback",
    "action_equivalence_key",
    "action_fingerprint",
    "entry_equivalence_key",
    "feedback_output_of",
    "authorization_evidence_id",
    "banned_entry_for",
    "format_prior_vetoes_block",
    "held_evidence_ids",
    "merge_veto_entries",
    "trusted_evidence_ids",
    "veto_entries_of_feedback",
    "veto_entries_of_task",
]
