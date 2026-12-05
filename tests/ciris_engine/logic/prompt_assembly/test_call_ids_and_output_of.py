"""RATCHET crc-v1e section 8.0 and 8.1: one id per sent call, and whose output a carrier segment holds."""

import pytest
from pydantic import ValidationError

from ciris_engine.logic.prompt_assembly.call_ledger import CallLedger, SentCall, call_identity, draft_writers
from ciris_engine.logic.prompt_assembly.manifest_scope import mark_sent, prompt_manifest_scope
from ciris_engine.logic.prompt_assembly.output_of import output_of_for
from ciris_engine.schemas.context.prompt_provenance import (
    OUTPUT_CARRIER_KINDS,
    PromptSegment,
    PromptStage,
    SegmentKind,
    SegmentSource,
)


def _segment(segment_id: str, kind: SegmentKind, **extra) -> PromptSegment:
    return PromptSegment(segment_id=segment_id, kind=kind, source=SegmentSource.LLM_OUTPUT, text="x", **extra)


def _sent(ledger: CallLedger, stage: PromptStage, thought: str = "th", task: str = "task", returned: bool = True) -> str:
    ordinal = ledger.next_ordinal(thought)
    call_id = call_identity(stage, task, thought, 0, "d" * 64, ordinal)
    ledger.record(
        SentCall(call_id=call_id, stage=stage, task_id=task, thought_id=thought, ordinal=ordinal, returned=returned)
    )
    return call_id


def test_a_judge_asked_again_with_the_same_messages_gets_its_own_call_id() -> None:
    """8.0: two calls of one stage in one thought with the same messages shared an id; the ordinal parts them."""
    same = (PromptStage.GOVRULE, "task", "th", 0, "a" * 64)
    assert call_identity(*same) == call_identity(*same), "an unsent call keeps the assembler's id"
    first, again = call_identity(*same, 3), call_identity(*same, 4)
    assert first != again and len({first, again, call_identity(*same)}) == 3
    assert len(first) == 32 and first == first.lower()
    # thought_id is in the hash: a restarted thought counts from 0 again and never collides with another thought.
    assert call_identity(PromptStage.GOVRULE, "task", "th-2", 0, "a" * 64, 3) != first


def test_the_ledger_counts_every_sent_call_of_a_thought() -> None:
    ledger = CallLedger()
    assert [ledger.next_ordinal("a"), ledger.next_ordinal("a"), ledger.next_ordinal("b")] == [0, 1, 0]


def test_the_bus_marks_a_manifest_sent_and_the_scope_hands_back_the_answering_call(asm_manifest) -> None:
    manifest = asm_manifest
    with prompt_manifest_scope(manifest) as sent:
        failed = mark_sent(manifest, ordinal=7, returned=False)
        assert sent.call_id is None, "a failed attempt answered nothing"
        answered = mark_sent(manifest, ordinal=8, returned=True)
    assert len({manifest.call_id, failed.call_id, answered.call_id}) == 3
    assert sent.call_id == answered.call_id
    assert [c.ordinal for c in sent.calls] == [7, 8]


@pytest.fixture
def asm_manifest():
    from ciris_engine.logic.prompt_assembly import AssemblyCall, PromptAssembler
    from ciris_engine.schemas.context.prompt_provenance import AssemblyMode
    from ciris_engine.schemas.context.prompt_provenance import PolicyFacts

    instruction = PromptSegment(
        segment_id="instr", kind=SegmentKind.STAGE_INSTRUCTION, source=SegmentSource.ENGINE, text="judge"
    )
    _, manifest = PromptAssembler().build(
        PromptStage.VOICE,
        [instruction],
        AssemblyMode.FAIL_CLOSED,
        call=AssemblyCall(task_id="task-s8", thought_id="th-s8", facts=PolicyFacts(), response_model="VoiceResult"),
    )
    return manifest


def test_output_of_is_only_for_the_three_carrier_kinds() -> None:
    assert OUTPUT_CARRIER_KINDS == {SegmentKind.DMA_OUTPUT, SegmentKind.DRAFT, SegmentKind.CONSCIENCE_FEEDBACK}
    with pytest.raises(ValidationError):
        _segment("request", SegmentKind.REQUEST, output_of=["a" * 32])
    ledger = CallLedger()
    _sent(ledger, PromptStage.ASPDMA)
    assert output_of_for(PromptStage.VOICE, _segment("request", SegmentKind.REQUEST), "task", "th", ledger) == []


def test_the_drafter_is_shown_each_evaluators_latest_call() -> None:
    ledger = CallLedger()
    pdma_failed = _sent(ledger, PromptStage.PDMA, returned=False)
    pdma = _sent(ledger, PromptStage.PDMA)
    idma = _sent(ledger, PromptStage.IDMA)
    eth = _segment("slot:ethical_summary", SegmentKind.DMA_OUTPUT)
    rules = _segment("slot:idma_summary_str", SegmentKind.DMA_OUTPUT)
    assert output_of_for(PromptStage.ASPDMA, eth, "task", "th", ledger) == [pdma] != [pdma_failed]
    assert output_of_for(PromptStage.ASPDMA, rules, "task", "th", ledger) == [idma]


def test_a_judge_is_shown_the_drafter_then_the_second_pass_that_completed_it() -> None:
    ledger = CallLedger()
    draft = _segment("draft", SegmentKind.DRAFT)
    drafter = _sent(ledger, PromptStage.ASPDMA)
    assert output_of_for(PromptStage.VOICE, draft, "task", "th", ledger) == [drafter]
    second = _sent(ledger, PromptStage.TSASPDMA)
    assert output_of_for(PromptStage.GOVRULE, draft, "task", "th", ledger) == [drafter, second]
    # The second pass itself is shown the drafter's output only.
    assert output_of_for(PromptStage.TSASPDMA, draft, "task", "th", ledger) == [drafter]
    # A retry's drafter replaces the draft: the earlier round's second pass did not complete it.
    redraft = _sent(ledger, PromptStage.ASPDMA)
    assert draft_writers("th", ledger) == [redraft]
    # IDMA sent no call that returned in this thought: IRIS-F's line of its reading is the engine's own text.
    assert output_of_for(PromptStage.FIDELITY, _segment("idma_line", SegmentKind.DMA_OUTPUT), "task", "th", ledger) == [
        "engine"
    ]
    idma = _sent(ledger, PromptStage.IDMA)
    assert output_of_for(PromptStage.FIDELITY, _segment("idma_line", SegmentKind.DMA_OUTPUT), "task", "th", ledger) == [idma]


def test_ponder_notes_carried_on_a_thought_are_a_call_the_engine_does_not_hold() -> None:
    """A call wrote them and the ledger cannot say which: the word unknown, never a guess."""
    ledger = CallLedger()
    _sent(ledger, PromptStage.ASPDMA, thought="th-1")
    _sent(ledger, PromptStage.PDMA, thought="th-2")
    notes = _segment("slot:ponder_notes_str", SegmentKind.DMA_OUTPUT)
    assert output_of_for(PromptStage.ASPDMA, notes, "task", "th-2", ledger) == ["unknown"]
    insights = _segment("faculty_insights", SegmentKind.DMA_OUTPUT)
    assert output_of_for(PromptStage.ASPDMA, insights, "task", "th-2", ledger) == ["unknown"]


def test_a_carrier_always_names_a_call_or_says_why_not() -> None:
    """crc-v1e 8.1: required and not empty. engine: the stage sent calls here and none returned. unknown: the
    ledger holds nothing of the thought (a restart, a prompt built outside a run)."""
    from ciris_engine.logic.prompt_assembly.output_of import second_look_output_of

    ledger = CallLedger()
    draft = _segment("draft", SegmentKind.DRAFT)
    summary = _segment("slot:ethical_summary", SegmentKind.DMA_OUTPUT)
    for stage in (PromptStage.VOICE, PromptStage.TSASPDMA):
        assert output_of_for(stage, draft, "task", "never-seen", ledger) == ["unknown"]
    assert output_of_for(PromptStage.ASPDMA, summary, "task", "never-seen", ledger) == ["unknown"]
    _sent(ledger, PromptStage.PDMA, returned=False)  # PDMA was asked and did not answer
    assert output_of_for(PromptStage.ASPDMA, summary, "task", "th", ledger) == ["engine"]
    assert output_of_for(PromptStage.VOICE, draft, "task", "th", ledger) == ["engine"]
    drafter = _sent(ledger, PromptStage.ASPDMA)
    # The second look: the shard's earlier objection, then the drafter's answer; a word where either names no call.
    assert second_look_output_of(["9" * 32], "th", ledger) == ["9" * 32, drafter]
    assert second_look_output_of([], "th", ledger) == ["unknown", drafter]
    assert second_look_output_of(["engine"], "never-seen", ledger) == ["engine", "unknown"]


def test_a_stated_output_of_wins_and_an_unstated_objection_is_unknown() -> None:
    ledger = CallLedger()
    stated = _segment("conscience_feedback", SegmentKind.CONSCIENCE_FEEDBACK, output_of=["b" * 32])
    assert output_of_for(PromptStage.ASPDMA, stated, "task", "th", ledger) == ["b" * 32]
    unstated = _segment("conscience_feedback", SegmentKind.CONSCIENCE_FEEDBACK)
    assert output_of_for(PromptStage.ASPDMA, unstated, "task", "th", ledger) == ["unknown"]


def test_the_ledger_is_bounded() -> None:
    ledger = CallLedger(max_thoughts=2)
    first = _sent(ledger, PromptStage.ASPDMA, thought="a")
    _sent(ledger, PromptStage.ASPDMA, thought="b")
    _sent(ledger, PromptStage.ASPDMA, thought="c")
    assert ledger.calls_of("a") == [] and draft_writers("a", ledger) == [] and first
    assert output_of_for(PromptStage.VOICE, _segment("draft", SegmentKind.DRAFT), "task", "a", ledger) == ["unknown"]
    assert len(ledger.calls_of("c")) == 1
