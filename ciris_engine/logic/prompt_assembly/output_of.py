"""``output_of``: the calls whose model output a carrier segment holds (RATCHET crc-v1e section 8.1).

A context policy row names the carrier a stage is shown (``dma_output``, ``draft``, ``conscience_feedback``) and not
the stage that wrote it. This is where the engine says which earlier call of the task wrote it.

A producer that holds the ids states them on the segment (the conscience does, for its objections: several rule
checks run at once, so only it knows which of them objected). Everything else is read from the call ledger by the
one table below, which says for each carrier which stage's latest returned call of the thought wrote it:

==================================  =============================================================================
segment                             written by
==================================  =============================================================================
``draft`` at a judging stage        the drafter's latest call, then the second pass that completed it
``draft`` at a second pass          the drafter's latest call (what the second pass is asked to complete)
``dma_output`` at a second pass     the drafter's latest call (its reasoning and the action it proposed)
drafter ``slot:ethical_summary``    PDMA's latest call
drafter ``slot:idma_summary_str``   IDMA's latest call
IRIS-F ``idma_line`` and the list   IDMA's latest call
==================================  =============================================================================

Nothing is guessed, and a carrier is never sent without ``output_of``. Where there is no call to name, the entry is
one of two words (``OUTPUT_OF_WORDS``):

* ``engine``: the text is the engine's own and no call wrote it. The writing stage sent calls in this thought and
  none returned (the engine's fallback text); a veto the engine raised itself (a banned draft vetoed again without
  review, a tool outside the task's grant, a retry no typed veto caused).
* ``unknown``: a call wrote it and the engine does not hold which. The ledger holds nothing of the thought (a
  restart, another occurrence, a prompt built outside a run); ponder notes carried on a thought; the legacy faculty
  insights; a recorded veto written before calls were named; a conscience_feedback segment nobody stated.

The drafter's ponder slot with no notes on the thought is the engine's own line and is not sent as a
carrier at all (action_selection_pdma).
"""

from __future__ import annotations

import logging
from typing import List, Optional, Sequence

from ciris_engine.logic.prompt_assembly.call_ledger import (
    DRAFTER_STAGE,
    JUDGING_STAGES,
    LEDGER,
    CallLedger,
    draft_writers,
    stage_writer,
)
from ciris_engine.schemas.context.prompt_provenance import (
    OUTPUT_CARRIER_KINDS,
    OUTPUT_OF_ENGINE as ENGINE,
    OUTPUT_OF_UNKNOWN as UNKNOWN,
    PromptSegment,
    PromptStage,
    SegmentKind,
)

logger = logging.getLogger(__name__)

#: The drafter's ``dma_output`` slots and the evaluator that wrote each.
_DRAFTER_SLOT_WRITERS = {
    "slot:ethical_summary": PromptStage.PDMA,
    "slot:idma_summary_str": PromptStage.IDMA,
}
#: IRIS-F's two engine lines of IDMA's reading (shard_prompts).
_FIDELITY_IDMA_SEGMENTS = frozenset({"idma_line", "idma_requirements"})


def _writer(thought_id: Optional[str], stages: Sequence[PromptStage], ledger: CallLedger) -> List[str]:
    """The latest returned call of ``stages`` in the thought, or the word that says why there is none.

    The ledger holds calls of this thought and none of the writing stage returned: no call wrote the text, it is the
    engine's own (a fallback where the stage failed). The ledger holds nothing of the thought (a restart, a prompt
    built outside a run, the thought dropped from the ledger): a call may have written it and which is not known.
    """
    found = stage_writer(thought_id, stages, ledger)
    if found:
        return found
    return [ENGINE] if ledger.calls_of(thought_id) else [UNKNOWN]


def _from_ledger(stage: PromptStage, segment: PromptSegment, thought_id: Optional[str], ledger: CallLedger) -> List[str]:
    if segment.kind == SegmentKind.DRAFT:
        if stage in JUDGING_STAGES:
            return draft_writers(thought_id, ledger) or _writer(thought_id, [DRAFTER_STAGE], ledger)
        return _writer(thought_id, [DRAFTER_STAGE], ledger)
    if segment.kind == SegmentKind.DMA_OUTPUT:
        if stage == DRAFTER_STAGE:
            writer = _DRAFTER_SLOT_WRITERS.get(segment.segment_id)
            # Any other drafter slot (ponder notes carried on the thought, the legacy faculty insights) holds model
            # words whose call the engine does not hold.
            return _writer(thought_id, [writer], ledger) if writer is not None else [UNKNOWN]
        if stage == PromptStage.FIDELITY:
            if segment.segment_id in _FIDELITY_IDMA_SEGMENTS:
                return _writer(thought_id, [PromptStage.IDMA], ledger)
            return [UNKNOWN]
        return _writer(thought_id, [DRAFTER_STAGE], ledger)
    # conscience_feedback: only the conscience knows which of its calls objected, and its producers state it
    # (veto_contract.feedback_output_of). One that reaches here unstated was written by a call nobody named.
    return [UNKNOWN]


def output_of_for(
    stage: PromptStage,
    segment: PromptSegment,
    task_id: Optional[str],
    thought_id: Optional[str],
    ledger: Optional[CallLedger] = None,
) -> List[str]:
    """The ``output_of`` of one segment as sent: [] on a kind that carries no stage's output, never empty on a
    carrier. Each entry is a ``call_id`` or one of the two words ``engine`` and ``unknown``."""
    if segment.kind not in OUTPUT_CARRIER_KINDS:
        return []
    if segment.output_of:
        return list(segment.output_of)
    found = _from_ledger(stage, segment, thought_id, ledger or LEDGER)
    if found in ([ENGINE], [UNKNOWN]):
        logger.debug(
            "[OUTPUT-OF] stage=%s task=%s thought=%s: the %s segment %s names no call: %s",
            stage.value,
            task_id,
            thought_id,
            segment.kind.value,
            segment.segment_id,
            found[0],
        )
    return found


def second_look_output_of(
    objecting: Sequence[str], thought_id: Optional[str], ledger: Optional[CallLedger] = None
) -> List[str]:
    """The ``output_of`` of a second look: the shard's earlier objection, then the drafter's answer to it.

    The objection is a recorded veto's: its calls, ``unknown`` when the record names none. The answer is the
    drafter's latest call of this thought, or the word :func:`_writer` gives.
    """
    return [*(list(objecting) or [UNKNOWN]), *_writer(thought_id, [DRAFTER_STAGE], ledger or LEDGER)]


__all__ = ["ENGINE", "UNKNOWN", "output_of_for", "second_look_output_of"]
