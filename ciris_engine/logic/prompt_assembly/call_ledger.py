"""Which call wrote what: the calls a task has sent, by id (RATCHET crc-v1e section 8.0 and 8.1).

Two things live here.

``call_identity`` is the ``call_id`` of a call. The assembler names a call it has built from the stage, the task,
the thought, the retry index and the digest of the messages; the LLM bus adds the ordinal of the call among the
calls the thought has sent when it sends it. A stage asked again with the same messages (a judge re-asked about an
unchanged draft) so gets its own id. ``thought_id`` is in the hash, so the id is unique in the task; a thought that
restarts counts from zero again, and that is sound because a thought with no ACTION_RESULT sealed nothing.

``CallLedger`` holds, in memory, the calls each thought has sent: enough to say whose output a later call is shown.
A manifest segment of kind ``dma_output``, ``draft`` or ``conscience_feedback`` names the earlier calls of the task
whose model output it holds (``output_of``). The ledger answers "the latest call of stage S in this thought that
returned", which is exact for the stages that run one after another in a thought (the two evaluators, the drafter,
the second pass). A judge's objection is not read from here: several rule checks run at once, so the conscience
passes the ids of the calls that objected along with the veto (``VetoObjection.call_ids``).

The ledger is bounded and is not persisted. After a restart, or when another occurrence ran the earlier thought, a
lookup finds nothing and the segment's ``output_of`` is the word ``unknown`` (output_of.py). It never guesses.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import Iterable, List, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.context.prompt_provenance import PromptStage

#: The stages whose answer is the draft the judges read: the drafter, and the second pass that completes it.
DRAFTER_STAGE = PromptStage.ASPDMA
SECOND_PASS_STAGES = frozenset(
    {
        PromptStage.TSASPDMA,
        PromptStage.DSASPDMA,
        PromptStage.MSASPDMA,
        PromptStage.FSASPDMA,
        PromptStage.RSASPDMA,
    }
)
#: The judging stages (crc-v1e section 8.3).
JUDGING_STAGES = frozenset({PromptStage.VOICE, PromptStage.FIDELITY, PromptStage.GOVRULE, PromptStage.GOVRECORD})

#: Thoughts the ledger holds; the oldest is dropped first.
LEDGER_MAX_THOUGHTS = 4096


def call_identity(
    stage: PromptStage,
    task_id: Optional[str],
    thought_id: Optional[str],
    retry_index: int,
    messages_digest: str,
    ordinal: Optional[int] = None,
) -> str:
    """The ``call_id``: a hash of the call's identity and messages, and of its ordinal once it is sent.

    ``ordinal`` is the call's place among the calls its thought has sent, from 0. None: the call is built and not
    sent (a composed prompt, a dump), and the id is the one the assembler has always given it.
    """
    fields = [stage.value, task_id or "", thought_id or "", str(retry_index), messages_digest]
    if ordinal is not None:
        fields.append(str(ordinal))
    return hashlib.sha256("|".join(fields).encode("utf-8")).hexdigest()[:32]


class SentCall(BaseModel):
    """One call a thought sent, as the ledger keeps it."""

    call_id: str = Field(..., min_length=1)
    stage: PromptStage
    task_id: Optional[str] = None
    thought_id: Optional[str] = None
    retry_index: int = Field(0, ge=0)
    ordinal: int = Field(..., ge=0, description="Its place among the calls the thought has sent, from 0")
    returned: bool = Field(..., description="The call returned an answer (a failed attempt holds no output)")

    model_config = ConfigDict(extra="forbid", frozen=True)


class SentCalls:
    """The calls sent inside one ``prompt_manifest_scope``: a stage reads the id of the call that answered it."""

    def __init__(self) -> None:
        self.calls: List[SentCall] = []

    @property
    def call_id(self) -> Optional[str]:
        """The id of the call that returned the stage's answer: the last one that returned; None if none did."""
        for call in reversed(self.calls):
            if call.returned:
                return call.call_id
        return None


class CallLedger:
    """The calls each thought has sent, newest thoughts kept (see the module docstring)."""

    def __init__(self, max_thoughts: int = LEDGER_MAX_THOUGHTS) -> None:
        self._max = max_thoughts
        self._lock = threading.Lock()
        self._ordinals: "OrderedDict[str, int]" = OrderedDict()
        self._calls: "OrderedDict[str, List[SentCall]]" = OrderedDict()

    def next_ordinal(self, thought_id: Optional[str]) -> int:
        """The ordinal for the next call of this thought (every sent call takes one, with a manifest or without)."""
        key = thought_id or ""
        with self._lock:
            ordinal = self._ordinals.get(key, 0)
            self._ordinals[key] = ordinal + 1
            self._ordinals.move_to_end(key)
            while len(self._ordinals) > self._max:
                self._ordinals.popitem(last=False)
            return ordinal

    def record(self, call: SentCall) -> None:
        key = call.thought_id or ""
        with self._lock:
            self._calls.setdefault(key, []).append(call)
            self._calls.move_to_end(key)
            while len(self._calls) > self._max:
                self._calls.popitem(last=False)

    def calls_of(self, thought_id: Optional[str]) -> List[SentCall]:
        with self._lock:
            return list(self._calls.get(thought_id or "", []))

    def latest(self, thought_id: Optional[str], stages: Iterable[PromptStage]) -> Optional[SentCall]:
        """The last call of one of ``stages`` this thought sent that returned, or None."""
        wanted = set(stages)
        for call in reversed(self.calls_of(thought_id)):
            if call.returned and call.stage in wanted:
                return call
        return None

    def clear(self) -> None:
        with self._lock:
            self._ordinals.clear()
            self._calls.clear()


#: The process's ledger. The LLM bus writes it (manifest_scope.mark_sent); the assembler reads it.
LEDGER = CallLedger()


def draft_writers(thought_id: Optional[str], ledger: Optional[CallLedger] = None) -> List[str]:
    """The calls whose output a thought's draft holds: the drafter, then the second pass that completed it.

    The second pass is named only when it ran after the drafter's latest call: one from an earlier retry round
    completed a draft that was since replaced.
    """
    held = ledger or LEDGER
    drafter = held.latest(thought_id, [DRAFTER_STAGE])
    if drafter is None:
        return []
    second = held.latest(thought_id, SECOND_PASS_STAGES)
    if second is not None and second.ordinal > drafter.ordinal:
        return [drafter.call_id, second.call_id]
    return [drafter.call_id]


def stage_writer(thought_id: Optional[str], stages: Sequence[PromptStage], ledger: Optional[CallLedger] = None) -> List[str]:
    """The latest returned call of one of ``stages`` in this thought, as a one-entry list ([] when none)."""
    call = (ledger or LEDGER).latest(thought_id, stages)
    return [call.call_id] if call is not None else []


__all__ = [
    "CallLedger",
    "DRAFTER_STAGE",
    "JUDGING_STAGES",
    "LEDGER",
    "LEDGER_MAX_THOUGHTS",
    "SECOND_PASS_STAGES",
    "SentCall",
    "SentCalls",
    "call_identity",
    "draft_writers",
    "stage_writer",
]
