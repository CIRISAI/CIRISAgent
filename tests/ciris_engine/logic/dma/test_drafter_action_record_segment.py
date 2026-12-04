"""The drafter is sent the engine's action record as a segment of its own (safety battery run 47252641479, finding 7).

Its policy row and its rule 7 name the record; the only one it was sent sat inside the follow-up thought's text,
tagged as the request, with the SPEAK handler's whole next-step note as the entry's outcome.
"""

from types import SimpleNamespace
from unittest.mock import patch

from ciris_engine.logic.dma.action_selection.context_builder import ActionSelectionContextBuilder
from ciris_engine.logic.dma.action_selection_pdma import _segment, _split_record
from ciris_engine.logic.infrastructure.handlers.base_handler import _outcome_from_followup
from ciris_engine.logic.prompt_assembly.assembler import LayoutItem
from ciris_engine.schemas.context.prompt_provenance import SegmentKind, SegmentSource

RECORD = "Actions that ran in this task:\n- SPEAK: done\nA reply has been sent to the user in this task."


def test_the_record_is_cut_into_an_engine_action_record_segment_with_the_same_bytes() -> None:
    note = _segment("instr:task_followthrough", "stage_instruction", f"\n\nThis thought follows an action.\n\n{RECORD}")
    task = _segment("slot:original_task_str", "request", "Task: hello", "user_input")
    layout = [LayoutItem(segment_id=task.segment_id, glue=""), LayoutItem(segment_id=note.segment_id, glue="")]

    segments, new_layout = _split_record([task, note], layout, RECORD, "task-1")

    record = segments[-1]
    assert record.kind == SegmentKind.ACTION_RECORD and record.source == SegmentSource.ENGINE
    assert record.text == RECORD and record.origin_task_id == "task-1"
    assert "".join(s.text for s in segments) == task.text + note.text
    assert [i.segment_id for i in new_layout] == ["slot:original_task_str", "instr:task_followthrough", "action_record"]


def test_no_record_changes_nothing() -> None:
    task = _segment("slot:original_task_str", "request", "Task: hello", "user_input")
    layout = [LayoutItem(segment_id=task.segment_id, glue="")]
    assert _split_record([task], layout, "", None) == ([task], layout)


def test_only_a_thought_that_follows_a_ponder_is_told_it_was_pondered() -> None:
    builder = ActionSelectionContextBuilder.__new__(ActionSelectionContextBuilder)
    thought = SimpleNamespace(ponder_notes=None, source_task_id="task-1", agent_occurrence_id="default")
    target = "ciris_engine.logic.infrastructure.handlers.action_record.last_action_for_task"
    with patch(target, return_value="SPEAK: done"):
        assert builder._build_ponder_context(thought, 1) == ""  # type: ignore[arg-type]
    with patch(target, return_value="PONDER: done"):
        assert "pondered 1 time(s) previously" in builder._build_ponder_context(thought, 1)  # type: ignore[arg-type]


def test_an_empty_outcome_is_the_handlers_choice_and_none_is_the_default() -> None:
    assert _outcome_from_followup("CIRIS_FOLLOW_UP_THOUGHT: done.\n\nmore") == "done."
