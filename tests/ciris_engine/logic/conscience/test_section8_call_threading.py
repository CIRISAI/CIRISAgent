"""RATCHET crc-v1e section 8: the judging call that objected travels with its veto to the segment that quotes it,
and the dispatcher states whether a thought ended its task."""

from types import SimpleNamespace
from typing import List, Optional

from ciris_engine.logic.conscience.shards import _ShardConscience
from ciris_engine.logic.conscience.veto_contract import (
    VETO_CALLS_FEEDBACK_KEY,
    VETO_RECORD_FEEDBACK_KEY,
    VETO_CURRENT_FEEDBACK_KEY,
    feedback_output_of,
    objecting_call_ids,
    objection_writers,
    veto_call_ids_of_feedback,
)
from ciris_engine.logic.dma.conscience_feedback import TOOL_RETRY_LINE_KEY, conscience_feedback_segment
from ciris_engine.logic.infrastructure.handlers.action_dispatcher import ActionDispatcher
from ciris_engine.schemas.conscience.shards import SlotOutcome
from ciris_engine.schemas.context.prompt_provenance import PromptStage
from ciris_engine.schemas.runtime.enums import TaskStatus
from ciris_engine.schemas.runtime.veto_record import ObjectionType, VetoRecordEntry

C1, C2, C3, C4 = "1" * 32, "2" * 32, "3" * 32, "4" * 32


def _slot(verdict: str, call_id: Optional[str], slot: str = "rule") -> SlotOutcome:
    return SlotOutcome(shard="IRIS-G", slot=slot, verdict=verdict, stage="govrule", call_id=call_id)


def _entry(veto_id: str, call_ids: List[str]) -> dict:
    return VetoRecordEntry(
        veto_id=veto_id,
        action_fingerprint="sha256:x",
        objection_type=ObjectionType.SUBSTANTIVE,
        conscience="governance",
        reason="the rule forbids it",
        banned=True,
        call_ids=call_ids,
    ).model_dump(mode="json")


def test_a_shards_slots_name_the_stage_and_call_that_answered_them() -> None:
    plain = [SlotOutcome(shard="IRIS-V", slot="voice", verdict="pass"), SlotOutcome(shard="IRIS-V", slot="integrity", verdict="fail")]
    tagged = _ShardConscience._answered_by(plain, PromptStage.VOICE, C1)
    assert [(o.stage, o.call_id) for o in tagged] == [("voice", C1), ("voice", C1)]
    assert plain[0].call_id is None, "the answer's own slots are not edited"


def test_the_objecting_calls_are_the_failed_slots_calls_once_each_in_order() -> None:
    outcomes = [_slot("pass", C1), _slot("fail", C2), _slot("fail", C3), _slot("fail", C2), _slot("fail", None)]
    assert objecting_call_ids(outcomes) == [C2, C3]
    assert objecting_call_ids(None) == [] and objecting_call_ids([_slot("pass", C1)]) == []
    # What the veto carries: its calls, or the word engine when no call objected.
    assert objection_writers(outcomes) == [C2, C3] and objection_writers(None) == ["engine"]


def test_the_retry_block_names_this_retrys_veto_first_then_the_recorded_vetoes_it_lists() -> None:
    feedback = {
        "retry_guidance": "BLOCK",
        VETO_CALLS_FEEDBACK_KEY: [C3],
        VETO_CURRENT_FEEDBACK_KEY: "v2",
        VETO_RECORD_FEEDBACK_KEY: [_entry("v1", [C1, C2]), _entry("v2", [C3]), _entry("v3", ["engine"])],
    }
    assert veto_call_ids_of_feedback(feedback) == [C3]
    assert feedback_output_of(feedback) == [C3, C1, C2, "engine"]
    segment = conscience_feedback_segment(feedback)
    assert segment is not None and segment.output_of == [C3, C1, C2, "engine"]
    # The tool second pass's line is prepended to the same segment: the same calls.
    tool = conscience_feedback_segment({**feedback, TOOL_RETRY_LINE_KEY: "An earlier call was stopped."}, tool_pass=True)
    assert tool is not None and tool.output_of == [C3, C1, C2, "engine"]


def test_a_block_with_no_call_to_name_says_engine_or_unknown() -> None:
    """Never empty (crc-v1e 8.1). engine: the engine raised the veto itself, or no typed veto caused the retry.
    unknown: a recorded veto that names nothing (written before calls were named), or a block that names no veto."""
    engine_veto = {"retry_guidance": "BLOCK", VETO_CALLS_FEEDBACK_KEY: ["engine"]}
    assert feedback_output_of(engine_veto) == ["engine"]
    # The engine's veto, recorded too: named once, not as engine and again as unknown.
    recorded = {**engine_veto, VETO_CURRENT_FEEDBACK_KEY: "v1", VETO_RECORD_FEEDBACK_KEY: [_entry("v1", ["engine"])]}
    assert feedback_output_of(recorded) == ["engine"]
    old_record = {"retry_guidance": "BLOCK", VETO_RECORD_FEEDBACK_KEY: [_entry("v0", []), _entry("v1", [C1])]}
    segment = conscience_feedback_segment(old_record)
    assert segment is not None and segment.output_of == ["unknown", C1]
    assert feedback_output_of({"retry_guidance": "BLOCK"}) == ["unknown"]
    assert feedback_output_of(None) == ["unknown"] and feedback_output_of({VETO_CALLS_FEEDBACK_KEY: "x"}) == ["unknown"]


def test_the_recorded_veto_keeps_its_calls_across_a_dump() -> None:
    entry = VetoRecordEntry.model_validate(_entry("v1", [C1]))
    assert entry.call_ids == [C1]
    legacy = _entry("v0", [])
    legacy.pop("call_ids")
    assert VetoRecordEntry.model_validate(legacy).call_ids == []


def _dispatcher_reads(monkeypatch, status: Optional[TaskStatus], thought_ids: Optional[List[str]]):
    from ciris_engine.logic.infrastructure.handlers import action_dispatcher as module

    task = None if status is None else SimpleNamespace(status=status)
    monkeypatch.setattr(module.persistence, "get_task_by_id_any_occurrence", lambda task_id: task)
    monkeypatch.setattr(module.persistence, "get_thought_ids_of_task", lambda task_id: thought_ids)
    return ActionDispatcher._task_after(SimpleNamespace(source_task_id="task-1"))


def test_the_dispatcher_lists_the_tasks_thoughts_only_when_the_handler_ended_the_task(monkeypatch) -> None:
    for status in (TaskStatus.COMPLETED, TaskStatus.REJECTED, TaskStatus.DEFERRED):
        assert _dispatcher_reads(monkeypatch, status, ["a", "b"]) == (status.value, ["a", "b"])
    for status in (TaskStatus.ACTIVE, TaskStatus.PENDING, TaskStatus.FAILED):
        assert _dispatcher_reads(monkeypatch, status, ["a", "b"]) == (status.value, None)
    # An unreadable store is "not known", never "no other thought".
    assert _dispatcher_reads(monkeypatch, TaskStatus.COMPLETED, None) == ("completed", None)
    assert _dispatcher_reads(monkeypatch, None, ["a"]) == (None, None)
    assert ActionDispatcher._task_after(SimpleNamespace(source_task_id=None)) == (None, None)


def test_a_failing_store_never_stops_the_action(monkeypatch) -> None:
    from ciris_engine.logic.infrastructure.handlers import action_dispatcher as module

    def boom(task_id: str):
        raise RuntimeError("store down")

    monkeypatch.setattr(module.persistence, "get_task_by_id_any_occurrence", boom)
    assert ActionDispatcher._task_after(SimpleNamespace(source_task_id="task-1")) == (None, None)
