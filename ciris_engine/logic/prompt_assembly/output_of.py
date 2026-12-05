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

Nothing is guessed. When the ledger does not hold the call (a restart, another occurrence, an output the engine
cannot trace to a call: the legacy faculty insights, ponder notes carried on a thought), the segment is sent
without ``output_of`` and the miss is logged: by the format that is an error in the trace, and it is the true
statement. The drafter's ponder slot with no notes on the thought is the engine's own line and is not sent as a
carrier at all (action_selection_pdma).
"""

from __future__ import annotations

import logging
from typing import List, Optional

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


def _from_ledger(
    stage: PromptStage, segment: PromptSegment, task_id: Optional[str], thought_id: Optional[str], ledger: CallLedger
) -> List[str]:
    if segment.kind == SegmentKind.DRAFT:
        if stage in JUDGING_STAGES:
            return draft_writers(thought_id, ledger)
        return stage_writer(thought_id, [DRAFTER_STAGE], ledger)
    if segment.kind == SegmentKind.DMA_OUTPUT:
        if stage == DRAFTER_STAGE:
            writer = _DRAFTER_SLOT_WRITERS.get(segment.segment_id)
            if writer is not None:
                return stage_writer(thought_id, [writer], ledger)
            return []
        if stage == PromptStage.FIDELITY:
            if segment.segment_id in _FIDELITY_IDMA_SEGMENTS:
                return stage_writer(thought_id, [PromptStage.IDMA], ledger)
            return []
        return stage_writer(thought_id, [DRAFTER_STAGE], ledger)
    return []  # conscience_feedback: only the conscience knows which of its calls objected


def output_of_for(
    stage: PromptStage,
    segment: PromptSegment,
    task_id: Optional[str],
    thought_id: Optional[str],
    ledger: Optional[CallLedger] = None,
) -> List[str]:
    """The ``output_of`` of one segment as sent: [] on a kind that carries no stage's output."""
    if segment.kind not in OUTPUT_CARRIER_KINDS:
        return []
    if segment.output_of:
        return list(segment.output_of)
    found = _from_ledger(stage, segment, task_id, thought_id, ledger or LEDGER)
    if not found:
        # A thought that has sent calls and cannot name the writer is a gap in the trace; one that has sent none is a
        # prompt composed outside a run (a dump, a test), where there is nothing to name.
        held = ledger or LEDGER
        log = logger.warning if held.calls_of(thought_id) else logger.debug
        log(
            "[OUTPUT-OF] stage=%s task=%s thought=%s: no earlier call is known for the %s segment %s; it is sent "
            "without output_of",
            stage.value,
            task_id,
            thought_id,
            segment.kind.value,
            segment.segment_id,
        )
    return found


__all__ = ["output_of_for"]
