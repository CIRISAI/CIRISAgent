"""Below ``full_traces`` no plain digest of what people or the agent wrote leaves (CC 3.1.5).

A trace names text by digest, and two kinds of text are treated apart:

* **The published texts a call was shown**: the document, the identity, the instructions, the guidance, the standing
  rules, the policy and the manifests. Their digests are plain at every level, because a reader must be able to check
  which one it was.
* **What people and the agent wrote**: a message, a draft, a tool's answer, and every call or act that holds one. A
  short text can be found from its plain digest by trying, so that one is in a trace only where the text is too, at
  ``full_traces``.

What stands below ``full_traces`` in its place depends on the trace format:

``4.1.0``: the digest under the key of its task::

    task key = HMAC-SHA256(the agent's secret, "ciris.trace.task/1|" + task_id)
    digest   = "hmac:" + HMAC-SHA256(task key, d) in lowercase hex; d is the plain digest in lowercase hex

Digests that are equal in one task are equal here, so an action can be followed from its selection to its dispatch and
a message through the calls that were shown it. Across tasks and agents they say nothing. A ``full_traces`` trace
carries the key of its task (``digest_key``), so whoever holds the words can check them against the other levels.
The mark tells the two forms apart by sight; the egress schema drops a plain one, and a node can refuse it.

``4.0.0``: nothing. That format says SHA-256 of these members, so a keyed value would be a wrong one.

A ``call_id`` is derived from the call's messages. Below ``full_traces`` a trace names the call by an id made from it
under a key, the same wherever the trace names that call. A room is named by a keyed reference. Both bear the mark in
``4.1.0``. Without the agent's secret all of these are left out, never plain.

Three digests are at ``full_traces`` only, by the egress schema itself: ``prompt_hash`` (``messages_sha256`` says it), a
stub's ``digest`` (the first 12 characters of ``withheld_sha256``) and an alteration's ``sha256``.

``call_manifest_digests`` and the digests above them are taken over the manifest as the trace's own level carries it,
so whoever holds a trace can recompute them.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Tuple

from ciris_adapters.ciris_accord_metrics.context_manifest import CONTEXT_MANIFEST_FIELD, SubjectPseudonymizer
from ciris_adapters.ciris_accord_metrics.egress_schema import KEYED, OUTPUT_OF_WORDS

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

#: Members of an event's data that are the digest of an act.
DIGESTS_OF_ACTS: FrozenSet[str] = frozenset(
    {"selected_action_sha256", "final_action_sha256", "judged_action_sha256", "executed_action_sha256"}
)
#: The digests a segment carries of its own text.
DIGESTS_OF_A_SEGMENT: FrozenSet[str] = frozenset({"sha256", "withheld_sha256"})


class Names:
    """What a trace below ``full_traces`` calls a call, a room and a written text. None: the secret cannot be read.

    ``marked``: the format is ``4.1.0``, in which a value made under a key begins with ``hmac:``.
    """

    def __init__(self, pseudonymizer: SubjectPseudonymizer, task_id: str, *, marked: bool) -> None:
        self._pseudonymizer = pseudonymizer
        self._task_id = task_id
        self.marked = marked

    def _under(self, key: Optional[bytes], text: Any, hex_chars: int = 64) -> Optional[str]:
        if key is None or not isinstance(text, str) or not text:
            return None
        made = hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()[:hex_chars]
        return KEYED + made if self.marked else made

    def task_key(self) -> Optional[bytes]:
        secret = self._pseudonymizer.key()
        if secret is None:
            return None
        return hmac.new(secret, f"ciris.trace.task/1|{self._task_id}".encode("utf-8"), hashlib.sha256).digest()

    def digest(self, plain: Any) -> Optional[str]:
        """The digest under the key of its task. None in ``4.0.0``, which says SHA-256 of these members."""
        return self._under(self.task_key(), plain) if self.marked else None

    def call(self, call_id: Any) -> Optional[str]:
        """The call, under the key of its task: whoever is given ``digest_key`` can follow it across levels."""
        return self._under(self.task_key(), f"call|{call_id}" if call_id else None, 32)

    def room(self, channel_id: Any) -> Optional[str]:
        """The room, under the agent's secret: one name for it in all of this agent's traces."""
        return self._under(self._pseudonymizer.key(), f"ciris.trace.room/1|{channel_id}" if channel_id else None, 32)


def is_published(segment: Dict[str, Any]) -> bool:
    """Is this segment's text a published one, whose digest stays?

    The node asks the same before it shares a trace, and refuses one that says more (CIRISPersist,
    ``trace_plain_digest_of_written_text``): a kind that becomes published here has to become so there first.
    """
    if segment.get("segment_id") in ABOUT_SOMEBODY or segment.get("derived_from"):
        return False
    return segment.get("kind") in PUBLISHED_KINDS or (segment.get("kind"), segment.get("provenance")) == STANDING_RULE


def _dicts(value: Any) -> Iterator[Dict[str, Any]]:
    yield from (item for item in (value if isinstance(value, list) else []) if isinstance(item, dict))


def _in_manifest(manifest: Dict[str, Any]) -> Iterator[Tuple[Dict[str, Any], str]]:
    """Every digest of written text in a context manifest: its holder and its name."""
    yield manifest, "messages_sha256"
    for segment in _dicts(manifest.get("segments")):
        if is_published(segment):
            continue
        for name in DIGESTS_OF_A_SEGMENT:
            yield segment, name
        grant = segment.get("authz")
        if isinstance(grant, dict):
            yield grant, "approved_sha256"
            yield grant, "text_sha256"


def _in_data(data: Dict[str, Any]) -> Iterator[Tuple[Dict[str, Any], str]]:
    """Every digest of written text in an event's data, its context manifest aside."""
    for name in DIGESTS_OF_ACTS:
        yield data, name
    for effect in _dicts(data.get("effect_refs")):
        yield effect, "handed_sha256"


def _replace(holder: Dict[str, Any], name: str, value: Optional[str]) -> None:
    if holder.get(name) is None:
        return
    if value is None:
        holder.pop(name)
    else:
        holder[name] = value


def shape_manifest(manifest: Dict[str, Any], names: Names) -> None:
    """A context manifest as a level below ``full_traces`` may carry it. Changed in place."""
    for holder, name in list(_in_manifest(manifest)):
        _replace(holder, name, names.digest(holder.get(name)))
    _replace(manifest, "call_id", names.call(manifest.get("call_id")))
    for segment in _dicts(manifest.get("segments")):
        writers = segment.get("output_of")
        if isinstance(writers, list):
            segment["output_of"] = [w if w in OUTPUT_OF_WORDS else names.call(w) or "unknown" for w in writers]


def shape(data: Dict[str, Any], names: Names, *, name_the_room: bool = False) -> Dict[str, Any]:
    """An event's data as a level below ``full_traces`` may carry it. Changed in place, and returned.

    ``name_the_room``: a labelled test run, whose rows say by their room which question they answer
    (CIRISAgent#1245). Nobody lives there.
    """
    for holder, name in list(_in_data(data)):
        _replace(holder, name, names.digest(holder.get(name)))
    if not name_the_room:
        _replace(data, "channel_id", names.room(data.get("channel_id")))
    if isinstance(data.get("verdict_read_calls"), list):
        calls: List[Optional[str]] = [names.call(call_id) for call_id in data["verdict_read_calls"]]
        if None in calls:  # a stage without its call says nothing
            data.pop("verdict_read_calls")
            data.pop("verdict_read_stages", None)
        else:
            data["verdict_read_calls"] = calls
    manifest = data.get(CONTEXT_MANIFEST_FIELD)
    if isinstance(manifest, dict):
        shape_manifest(manifest, names)
    return data


__all__ = [
    "DIGESTS_OF_ACTS",
    "DIGESTS_OF_A_SEGMENT",
    "Names",
    "PUBLISHED_KINDS",
    "is_published",
    "shape",
    "shape_manifest",
]
