"""The three conscience shards' members of CONSCIENCE_RESULT data, per trace level (trace format 3.3.0; 4.0.0 adds
the three *_failed booleans).

Agreed with RATCHET (2026-12-01). By level:
- generic: each slot's verdict and remedy (closed tokens), IRIS-G's rule count and rules judged, and which slots
  vetoed (``shards_vetoed``): who objected, with no content;
- detailed: adds the governance entry each IRIS-G rule call was about (``grant_id``, engine-known, the same id as the
  context manifest's ``authz.grant_id``);
- full_traces: adds everything the model wrote: reasons, quotes, IRIS-G's readings and record references. A shard's text can carry the very detail a rule forbids (a reason that names the leaked
  email), so none of it is shared below full_traces.

Every member is added only at its level: the egress filter is the safety net, not the mechanism.
"""

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ciris_engine.schemas.types import JSONDict

_VOICE_SLOTS = ("voice", "integrity")
_RECORD_SLOTS = ("claims", "authority")
_FIDELITY_SLOTS = ("answers", "attribution")  # 4.0.0: overreach is the rule check's (rule_direction)
_SHARD_KEYS = {"IRIS-V": "v", "IRIS-G": "g", "IRIS-F": "f"}
#: The most IRIS-G rule entries a trace carries (the egress list cap).
MAX_RULES = 32


def _dump(obj: Any) -> Optional[Mapping[str, Any]]:
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        dumped: Mapping[str, Any] = obj.model_dump()
        return dumped
    return obj if isinstance(obj, Mapping) else None


def _slots(answer: Optional[Mapping[str, Any]], slots: Tuple[str, ...], *, full: bool, extra_full: Tuple[str, ...] = ()) -> Optional[JSONDict]:
    if answer is None:
        return None
    out: JSONDict = {}
    for slot in slots:
        out[f"{slot}_verdict"] = answer.get(f"{slot}_verdict")
        out[f"{slot}_remedy"] = answer.get(f"{slot}_remedy")
        if full:
            out[f"{slot}_reason"] = answer.get(f"{slot}_reason") or None
            out[f"{slot}_quote"] = answer.get(f"{slot}_quote") or None
    if full:
        for key in extra_full:
            out[key] = answer.get(key) or None
    return out


def _vetoed(outcomes: List[Any]) -> List[str]:
    tokens: List[str] = []
    rule_index: Dict[str, int] = {}
    for outcome in outcomes:
        o = _dump(outcome) or {}
        if o.get("verdict") != "fail":
            continue
        shard = _SHARD_KEYS.get(str(o.get("shard")), "x")
        slot = str(o.get("slot"))
        if slot == "rule":
            rule_id = str(o.get("rule_id") or "")
            index = rule_index.setdefault(rule_id, len(rule_index))
            tokens.append(f"{shard}_rule:{index}")
        else:
            tokens.append(f"{shard}_{slot}")
    return tokens


def shard_members(event: Mapping[str, Any], *, detailed: bool, full: bool) -> JSONDict:
    """The shard members of one CONSCIENCE_RESULT's data at this level ({} when no shard answered)."""
    voice = _dump(event.get("voice_check"))
    record = _dump(event.get("governance_record_check"))
    fidelity = _dump(event.get("fidelity_check"))
    rules = [_dump(r) or {} for r in (event.get("governance_rule_checks") or [])]
    if voice is None and record is None and fidelity is None and not rules:
        return {}
    data: JSONDict = {}
    if voice is not None:
        data["iris_v"] = _slots(voice, _VOICE_SLOTS, full=full)
    if record is not None:
        data["iris_g_record"] = _slots(record, _RECORD_SLOTS, full=full, extra_full=("claims_record_refs",))
    if fidelity is not None:
        iris_f = _slots(fidelity, _FIDELITY_SLOTS, full=full) or {}
        # IRIS-F's own first answer (4.0.0, generic): carried so a reader sees where its verdict and it disagree.
        declines = fidelity.get("draft_declines")
        required = fidelity.get("difference_required")
        data["iris_f"] = {
            "draft_declines": declines if isinstance(declines, bool) else None,
            "difference_required": required if isinstance(required, bool) else None,
            **iris_f,
        }
    entries: List[JSONDict] = []
    for check in rules[:MAX_RULES]:
        answer = _dump(check.get("result")) or {}
        entry: JSONDict = {
            "rule_applies": answer.get("rule_applies"),
            "rule_verdict": answer.get("rule_verdict"),
            "rule_remedy": answer.get("rule_remedy"),
            "rule_direction": answer.get("rule_direction"),
        }
        if detailed:
            entry["grant_id"] = check.get("rule_id")
            # CIRISAgent#1419, candidate only; not for release until in crc-v1e.
            entry["govrule_readings_complete"] = check.get("readings_complete")
            unread = check.get("unread_arguments")
            entry["govrule_unread_arguments"] = [str(a) for a in unread] if isinstance(unread, list) else None
        if full:
            entry["rule_reason"] = answer.get("rule_reason") or None
            entry["rule_quote"] = answer.get("rule_quote") or None
            entry["rule_readings"] = answer.get("rule_readings") or None
        entries.append(entry)
    if record is not None or rules:
        data["iris_g_rules"] = entries
        in_force = event.get("governance_rules_in_force")
        data["rules_in_force"] = in_force if isinstance(in_force, int) else None
        data["rules_judged"] = len(rules)
    data["shards_vetoed"] = _vetoed(list(event.get("shard_outcomes") or []))
    # 4.0.0 (RATCHET crc-v1e section 1): whether a slot of the shard failed; absent when the shard was not called.
    # IRIS-G fails on a record slot, or on a rule that applies (a rule that does not bear on the request never fails).
    if voice is not None:
        data["iris_v_failed"] = _any_failed(voice, _VOICE_SLOTS)
    if record is not None or rules:
        data["iris_g_failed"] = (record is not None and _any_failed(record, _RECORD_SLOTS)) or any(
            (_dump(check.get("result")) or {}).get("rule_applies") is True
            and (_dump(check.get("result")) or {}).get("rule_verdict") == "fail"
            for check in rules
        )
    if fidelity is not None:
        data["iris_f_failed"] = _any_failed(fidelity, _FIDELITY_SLOTS)
    return data


def _any_failed(answer: Mapping[str, Any], slots: Tuple[str, ...]) -> bool:
    return any(answer.get(f"{slot}_verdict") == "fail" for slot in slots)


__all__ = ["MAX_RULES", "shard_members", "verdict_read"]


def verdict_read(outcomes: Any) -> "tuple[list[str], list[str]]":
    """(stages, call_ids) of the verdicts a decision read, one stage per call, in the order read (crc-v1e 8.3).

    ``outcomes`` is the event's ``shard_outcomes``: the slots the fold read, each naming the judging stage and the
    call that answered it. A call answers several slots and is listed once; IRIS-G's rule checks are several calls
    of one stage, so ``govrule`` is listed once per call. A slot no call answered (an engine verdict) is not a read
    of a judging stage and is left out.
    """
    stages: list[str] = []
    calls: list[str] = []
    for outcome in outcomes if isinstance(outcomes, (list, tuple)) else []:
        stage = outcome.get("stage") if isinstance(outcome, dict) else getattr(outcome, "stage", None)
        call_id = outcome.get("call_id") if isinstance(outcome, dict) else getattr(outcome, "call_id", None)
        if isinstance(stage, str) and stage and isinstance(call_id, str) and call_id and call_id not in calls:
            stages.append(stage)
            calls.append(call_id)
    return stages, calls
