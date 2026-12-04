"""The variant lines (RATCHET split_prompts.yaml, variants): the engine's one line per condition, verbatim."""

from ciris_engine.logic.dma.conscience_feedback import TOOL_RETRY_LINE_KEY, conscience_feedback_segment
from ciris_engine.logic.prompt_assembly.segmenting import task_context_segments
from ciris_engine.logic.prompt_assembly.variant_lines import (
    DRAFTER_RETRY_LINE,
    FIRST_THOUGHT_LINE,
    GOVRECORD_NO_RULE_LINE,
    SECOND_LOOK_LINE,
    drafter_rules_line,
    has_run,
    progress_line,
    shard_label,
)
from ciris_engine.schemas.context.prompt_provenance import SegmentKind


def test_the_record_decides_whether_anything_has_run() -> None:
    assert progress_line(0, "") == "Nothing has run in this task yet."
    assert progress_line(3, "") == FIRST_THOUGHT_LINE, "the record says nothing ran, whatever the depth"
    assert progress_line(0, "TOOL create_ticket: done") == (
        "This thought follows an action that ran in this task: TOOL create_ticket: done."
    )
    # The record could not be read: the depth stands in.
    assert progress_line(2, None) == "This thought follows an action that ran in this task."
    assert progress_line(0, None) == FIRST_THOUGHT_LINE
    assert has_run(0, "SPEAK: done") and not has_run(5, "")


def test_only_a_stage_shown_the_record_is_pointed_at_it() -> None:
    line = progress_line(1, "SPEAK: done", shows_record=True)
    assert line.endswith(". The record below is the engine's own.")
    assert "record" not in progress_line(1, "SPEAK: done")


def test_the_drafters_rule_count_line() -> None:
    assert drafter_rules_line(0) == 'No signed rule is in force for this task. The ordinary course applies (rule 1, "none").'
    assert drafter_rules_line(2) == "2 signed rule(s) are in force, shown below with IDMA's reading of them for this request."
    assert GOVRECORD_NO_RULE_LINE.endswith("A draft that says one is makes an untrue claim.")


def test_the_retry_line_lets_the_drafter_answer_the_objection() -> None:
    """Eric, 2026-12-03: "Do not choose that action again" became conditional, because the check that stopped it
    takes a second look (variant second_look)."""
    line = DRAFTER_RETRY_LINE.format(vetoed_action="speak 'hi'", shard=shard_label("governance"), reason="x")
    assert line.startswith("Your last draft (speak 'hi') was stopped by IRIS-G: x.")
    assert "Do not choose that action again unless you can answer the objection; if you do, say how." in line
    assert shard_label("voice") == "IRIS-V" and shard_label("fidelity") == "IRIS-F" and shard_label("x") == "x"
    assert "{drafter_reasoning}" in SECOND_LOOK_LINE and "check it against the blocks above" in SECOND_LOOK_LINE


def test_the_tool_second_pass_gets_its_own_retry_line_first() -> None:
    feedback = {"retry_guidance": "BLOCK", TOOL_RETRY_LINE_KEY: "An earlier call of this tool was stopped by IRIS-G: x."}
    tool = conscience_feedback_segment(feedback, tool_pass=True)
    other = conscience_feedback_segment(feedback)
    assert tool is not None and tool.text == "An earlier call of this tool was stopped by IRIS-G: x.\n\nBLOCK\n"
    assert other is not None and other.text == "BLOCK\n"


def test_the_progress_line_is_cut_off_the_request() -> None:
    for line in (FIRST_THOUGHT_LINE, progress_line(1, "SPEAK: done")):
        segments, _ = task_context_segments(f'Task: "hello"\nTask ID: t1\n\n{line}', None, "en")
        request = [s for s in segments if s.kind == SegmentKind.REQUEST]
        assert request and line not in request[0].text
        assert any(line in s.text for s in segments if s.kind == SegmentKind.STAGE_INSTRUCTION)
