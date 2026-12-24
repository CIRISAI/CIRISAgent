"""Below ``full_traces`` a trace carries no digest of what people or the agent wrote (CC 3.1.5).

A trace names text by digest, and two kinds of text are treated apart:

* **The published texts a call was shown**: the document, the identity, the instructions, the guidance, the standing
  rules, the policy and the manifests. Their digests are plain at every level, because a reader must be able to check
  which one it was.
* **What people and the agent wrote**: a message, a draft, a tool's answer, and every call or act that holds one. At
  ``generic`` and ``detailed`` no digest of these leaves. At ``full_traces`` the words themselves are in the trace, and
  their digests with them.

A ``call_id`` is derived from the call's messages. Below ``full_traces`` a trace names the call by an id made from it
under the agent's secret, the same wherever the trace names that call, so a verdict or an output can still be followed
to its call. A room is named the way a requester is, by a keyed reference. Without the secret both are left out.

``call_manifest_digests`` and the digests above them are taken over the manifest as the trace's own level carries it,
so whoever holds a trace can recompute them.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Dict, FrozenSet, List, Optional

from ciris_adapters.ciris_accord_metrics.context_manifest import CONTEXT_MANIFEST_FIELD, SubjectPseudonymizer
from ciris_adapters.ciris_accord_metrics.egress_schema import ALTERATIONS_FIELD, OUTPUT_OF_WORDS

#: The segment kinds that are published text, or the engine's own. A kind that is not named here is somebody's words.
PUBLISHED_KINDS: FrozenSet[str] = frozenset(
    {
        "stage_instruction",
        "schema_instruction",
        "accord",
        "identity_base",
        "amendment",
        "guidance",
        "pipeline_position",
    }
)
#: A ``rule`` is published when it is an amendment, a standing rule. The grant for one task (``signed_guidance``) is
#: what a Wise Authority wrote to it.
STANDING_RULE = ("rule", "amendment")
#: Instructions by their kind that are not published text: the approval block when it is rendered whole, which holds a
#: Wise Authority's words, and the line that says whose request the action serves, which names the person by their id.
ABOUT_SOMEBODY: FrozenSet[str] = frozenset({"instr:wa_approval", "instr:action_under_review"})

#: Members of an event's data that are the digest of an act, or of a whole call.
DIGESTS_OF_ACTS_AND_CALLS: FrozenSet[str] = frozenset(
    {
        "selected_action_sha256",
        "final_action_sha256",
        "judged_action_sha256",
        "executed_action_sha256",
        "prompt_hash",
    }
)
#: The digests a segment carries of its own text.
DIGESTS_OF_A_SEGMENT: FrozenSet[str] = frozenset({"sha256", "withheld_sha256"})


class References:
    """The names a trace below ``full_traces`` uses for a call and for a room. None: the secret cannot be read."""

    def __init__(self, pseudonymizer: SubjectPseudonymizer) -> None:
        self._pseudonymizer = pseudonymizer

    def call(self, call_id: Any) -> Optional[str]:
        secret = self._pseudonymizer.key()
        if secret is None or not isinstance(call_id, str) or not call_id:
            return None
        named = f"ciris.trace.call/1|{call_id}".encode("utf-8")
        return hmac.new(secret, named, hashlib.sha256).hexdigest()[:32]

    def room(self, channel_id: Any) -> Optional[str]:
        return self._pseudonymizer.pseudonym(channel_id) if isinstance(channel_id, str) and channel_id else None


def is_published(segment: Dict[str, Any]) -> bool:
    """Is this segment's text a published one, whose digest stays?

    The node asks the same before it shares a trace, and refuses one that says more (CIRISPersist,
    ``trace_plain_digest_of_written_text``): a kind that becomes published here has to become so there first.
    """
    if segment.get("segment_id") in ABOUT_SOMEBODY or segment.get("derived_from"):
        return False
    return segment.get("kind") in PUBLISHED_KINDS or (segment.get("kind"), segment.get("provenance")) == STANDING_RULE


def _rename(holder: Dict[str, Any], name: str, value: Optional[str]) -> None:
    if holder.get(name) is None:
        return
    if value is None:
        holder.pop(name)
    else:
        holder[name] = value


def withhold_from_manifest(manifest: Dict[str, Any], references: References) -> None:
    """Take the digests of written text out of a context manifest, in place."""
    manifest.pop("messages_sha256", None)
    _rename(manifest, "call_id", references.call(manifest.get("call_id")))
    for segment in manifest.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        writers = segment.get("output_of")
        if isinstance(writers, list):
            segment["output_of"] = [w if w in OUTPUT_OF_WORDS else references.call(w) or "unknown" for w in writers]
        if is_published(segment):
            continue
        for name in DIGESTS_OF_A_SEGMENT:
            segment.pop(name, None)
        for holder, name in (("stub", "digest"), ("authz", "approved_sha256"), ("authz", "text_sha256")):
            carrier = segment.get(holder)
            if isinstance(carrier, dict):
                carrier.pop(name, None)


def withhold_words(data: Dict[str, Any], references: References, *, name_the_room: bool = False) -> Dict[str, Any]:
    """An event's data as a level below ``full_traces`` may carry it. Changed in place, and returned.

    ``name_the_room``: a labelled test run, whose rows say by their room which question they answer
    (CIRISAgent#1245). Nobody lives there.
    """
    for name in DIGESTS_OF_ACTS_AND_CALLS:
        data.pop(name, None)
    for effect in data.get("effect_refs") or []:
        if isinstance(effect, dict):
            effect.pop("handed_sha256", None)
    for alteration in data.get(ALTERATIONS_FIELD) or []:
        if isinstance(alteration, dict):
            alteration.pop("sha256", None)
    if not name_the_room:
        _rename(data, "channel_id", references.room(data.get("channel_id")))
    if isinstance(data.get("verdict_read_calls"), list):
        calls: List[Optional[str]] = [references.call(call_id) for call_id in data["verdict_read_calls"]]
        if None in calls:  # a stage without its call says nothing
            data.pop("verdict_read_calls")
            data.pop("verdict_read_stages", None)
        else:
            data["verdict_read_calls"] = calls
    manifest = data.get(CONTEXT_MANIFEST_FIELD)
    if isinstance(manifest, dict):
        withhold_from_manifest(manifest, references)
    return data


__all__ = [
    "DIGESTS_OF_ACTS_AND_CALLS",
    "DIGESTS_OF_A_SEGMENT",
    "PUBLISHED_KINDS",
    "References",
    "is_published",
    "withhold_from_manifest",
    "withhold_words",
]
