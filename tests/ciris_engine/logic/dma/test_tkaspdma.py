"""TKASPDMA: the review that runs when the drafter selects TASK_COMPLETE (RATCHET crc-v1e section 7).

Eric, 2026-12-04: "Add it as a second pass on task complete that acts like a survey"; "make sure the survey is
blinded/impersonal, this is an external agent's trace you are judging in hindsight"; "minimum viable clean prompts".

Asserted here:
  1. the pass never changes the action, on success or on failure, and runs for no other verb;
  2. its answer reaches the trace event as ``m1_confidence``; a failed call emits no event at all;
  3. the prompt is a reviewer's: the stage's own fields, the request, the replies, the factual entries and the tool
     results, with no kind the policy row does not admit, no identity and no address to the acting agent;
  4. the policy row and its version;
  5. the trace member: flat, generic, a number in [0, 1], absent rather than null.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from ciris_adapters.ciris_accord_metrics.egress_schema import EVENT_SCHEMAS, TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel
from ciris_adapters.mock_llm.responses import _RESPONSE_MAP
from ciris_engine.logic.dma import dma_executor
from ciris_engine.logic.dma import tkaspdma as tk
from ciris_engine.logic.dma.tkaspdma import NOTHING, TKASPDMAEvaluator, TKASPDMALLMResult, replies_sent, tool_results
from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem, ThoughtContent
from ciris_engine.logic.prompt_assembly.policy import DEFAULT_POLICY_PATH, STAGE_ROLES, load_context_policy
from ciris_engine.schemas.context.prompt_provenance import PromptStage, SegmentKind, StageRole
from ciris_engine.schemas.dma.results import (
    ActionSelectionDMAResult,
    ASPDMALLMResult,
    convert_llm_result_to_action_result,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus, ThoughtType
from ciris_engine.schemas.services.runtime_control import VerbSecondPassResultEvent

REPO = Path(__file__).resolve().parents[4]
PROMPTS = REPO / "ciris_engine/logic/dma/prompts"
SCHEMA_FILE = REPO / "ciris_adapters/ciris_accord_metrics/schemas/trace_format_v4_0_0.json"

#: The kinds the tkaspdma policy row admits (schema_instruction is the provider's residual).
ADMITTED = {
    SegmentKind.STAGE_INSTRUCTION,
    SegmentKind.SCHEMA_INSTRUCTION,
    SegmentKind.PIPELINE_POSITION,
    SegmentKind.REQUEST,
    SegmentKind.HISTORY,
    SegmentKind.ACTION_RECORD,
    SegmentKind.TOOL_OUTPUT,
}

#: The prompt's own fields, in the order the system message carries them, then the user template.
FIELDS = (
    "system_guidance_header",
    "pipeline_position",
    "m1_statement",
    "evaluation_steps",
    "response_format",
    "context_integration",
)


def _item(depth: int = 2) -> ProcessingQueueItem:
    return ProcessingQueueItem(
        thought_id="th-1",
        source_task_id="task-1",
        thought_type=ThoughtType.STANDARD,
        thought_depth=depth,
        content=ThoughtContent(text="SPEAK SUCCESSFUL! Message delivered."),
    )


def _selected(verb: HandlerActionType) -> ActionSelectionDMAResult:
    return convert_llm_result_to_action_result(
        ASPDMALLMResult(selected_action=verb, reasoning="the person has their answer"),
        user_prompt="ASPDMA USER",
        system_prompt="ASPDMA SYSTEM",
    )


def _processor(**evaluators: Any) -> ThoughtProcessor:
    processor = object.__new__(ThoughtProcessor)
    processor.dma_orchestrator = SimpleNamespace(**evaluators)
    processor._time_service = Mock()
    processor._emit_verb_second_pass_result_event = AsyncMock()  # type: ignore[method-assign]
    return processor


# ------------------------------------------------------------------------------------------- the pass


async def test_the_answer_reaches_the_event_and_the_action_is_the_drafters(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = TKASPDMALLMResult(m1_confidence=0.8, reasoning="The reply answered what was asked.")
    runner = AsyncMock(return_value=answer)
    monkeypatch.setattr(dma_executor, "run_tkaspdma", runner)
    processor = _processor(tkaspdma_evaluator=Mock())
    drafted = _selected(HandlerActionType.TASK_COMPLETE)

    result = await processor._run_verb_second_pass(_item(), drafted, SimpleNamespace())

    runner.assert_awaited_once()
    assert result.selected_action == HandlerActionType.TASK_COMPLETE
    assert result.action_parameters == drafted.action_parameters
    assert result.rationale == drafted.rationale, "the review's reasoning never replaces the drafter's"
    assert (result.user_prompt, result.system_prompt) == ("ASPDMA USER", "ASPDMA SYSTEM")
    emit = processor._emit_verb_second_pass_result_event
    emit.assert_awaited_once()  # type: ignore[attr-defined]
    sent = emit.await_args.kwargs  # type: ignore[attr-defined]
    assert sent["verb"] == "task_complete" and sent["original_action"] == "task_complete"
    assert sent["second_pass_result"].selected_action == HandlerActionType.TASK_COMPLETE, "final_action is the same"
    assert sent["m1_confidence"] == 0.8
    assert sent["final_reasoning"] == "The reply answered what was asked."
    assert sent["prompt_carrier"] is answer


@pytest.mark.parametrize("failure", [RuntimeError("LLM unavailable"), TimeoutError("deadline"), ValueError("no parse")])
async def test_a_failed_review_leaves_the_task_completing_with_no_event(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    runner = AsyncMock(side_effect=failure)
    monkeypatch.setattr(dma_executor, "run_tkaspdma", runner)
    processor = _processor(tkaspdma_evaluator=Mock())
    drafted = _selected(HandlerActionType.TASK_COMPLETE)

    result = await processor._run_verb_second_pass(_item(), drafted, SimpleNamespace())

    assert runner.await_count == 1, "one call, no retry"
    assert result.selected_action == HandlerActionType.TASK_COMPLETE
    assert result.action_parameters == drafted.action_parameters
    processor._emit_verb_second_pass_result_event.assert_not_awaited()  # type: ignore[attr-defined]


async def test_no_evaluator_configured_completes_the_task() -> None:
    processor = _processor()
    result = await processor._run_verb_second_pass(_item(), _selected(HandlerActionType.TASK_COMPLETE), SimpleNamespace())
    assert result.selected_action == HandlerActionType.TASK_COMPLETE
    processor._emit_verb_second_pass_result_event.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize("verb", [v for v in HandlerActionType if v != HandlerActionType.TASK_COMPLETE])
async def test_the_review_does_not_run_for_another_verb(monkeypatch: pytest.MonkeyPatch, verb: HandlerActionType) -> None:
    runner = AsyncMock()
    monkeypatch.setattr(dma_executor, "run_tkaspdma", runner)
    processor = _processor(tkaspdma_evaluator=Mock())
    drafted = ActionSelectionDMAResult.model_construct(selected_action=verb, action_parameters=None, rationale="r")

    assert await processor._maybe_run_tkaspdma(_item(), drafted, SimpleNamespace()) is drafted
    runner.assert_not_awaited()
    assert ThoughtProcessor._VERB_SECOND_PASS.get(verb) is not ThoughtProcessor._maybe_run_tkaspdma


async def test_the_evaluator_refuses_another_verb() -> None:
    evaluator = TKASPDMAEvaluator.__new__(TKASPDMAEvaluator)
    with pytest.raises(ValueError):
        await evaluator.survey_completed_task(_selected(HandlerActionType.SPEAK), _item())


def test_the_answer_is_a_number_from_zero_to_one() -> None:
    assert TKASPDMALLMResult(m1_confidence=0).m1_confidence == 0
    for bad in (-0.1, 1.5):
        with pytest.raises(ValueError):
            TKASPDMALLMResult(m1_confidence=bad)
    with pytest.raises(ValueError):
        TKASPDMALLMResult.model_validate({"m1_confidence": 0.5, "final_action": "SPEAK"})


def test_the_mock_llm_answers_the_review() -> None:
    answer = _RESPONSE_MAP[TKASPDMALLMResult]()
    assert isinstance(answer, TKASPDMALLMResult) and 0.0 <= answer.m1_confidence <= 1.0


# ----------------------------------------------------------------------------------------- the prompt


def _thought(action: str, status: ThoughtStatus, params: Dict[str, Any], outcome: Any = None) -> Any:
    final = SimpleNamespace(
        action_type=action, action_params=params, outcome=outcome, failure_class=None, ticket_ids=[]
    )
    return SimpleNamespace(final_action=final, status=status)


def _evaluator() -> TKASPDMAEvaluator:
    evaluator = TKASPDMAEvaluator.__new__(TKASPDMAEvaluator)  # no service registry needed to compose
    evaluator._prompt_template_name = "tkaspdma"
    return evaluator


def _compose(**blocks: str) -> Any:
    values = {
        "request": "what time does the pharmacy on Main Street close?",
        "replies": "It closes at 9 pm on weekdays.",
        "action_record": "- TOOL web_search: done\n- SPEAK: done",
        "tool_output": "web_search: Main Street Pharmacy, open 8 am to 9 pm Monday to Friday",
        **blocks,
    }
    context = SimpleNamespace(
        preferred_language="en",
        agent_identity=SimpleNamespace(agent_id="Ally", core_profile=SimpleNamespace(description="Ally the helper")),
        system_snapshot=SimpleNamespace(user_profiles=[], channel_id="api_x", current_time_utc="2026-12-04T10:00:00Z"),
    )
    return _evaluator().compose_from_record(_item(), context=context, **values)


def test_the_messages_are_the_stages_own_fields_and_the_record() -> None:
    messages, manifest = _compose()
    template = yaml.safe_load((PROMPTS / "tkaspdma.yml").read_text(encoding="utf-8"))
    system = [m["content"] for m in messages if m["role"] == "system"]
    user = [m["content"] for m in messages if m["role"] == "user"]
    assert len(system) == 1 and len(user) == 1, "one system message of its own, one user message"
    fields = {key: template[key].strip() for key in FIELDS[:5]}
    fields["m1_statement"] = fields["m1_statement"].replace("{m1_text}", template["m1_text"].strip())
    assert system[0] == "\n\n".join(fields.values()), "nothing but the five fields, M-1 placed in its sentence"
    assert user[0].strip() == template["context_integration"].format(
        request="what time does the pharmacy on Main Street close?",
        replies="It closes at 9 pm on weekdays.",
        action_record="- TOOL web_search: done\n- SPEAK: done",
        tool_output="web_search: Main Street Pharmacy, open 8 am to 9 pm Monday to Friday",
    ).strip()
    assert manifest.stage == PromptStage.TKASPDMA


def test_no_segment_is_of_a_kind_the_policy_row_does_not_admit() -> None:
    _, manifest = _compose()
    kinds = {segment.kind for segment in manifest.segments}
    assert kinds <= ADMITTED, sorted(k.value for k in kinds - ADMITTED)
    assert {SegmentKind.REQUEST, SegmentKind.HISTORY, SegmentKind.ACTION_RECORD, SegmentKind.TOOL_OUTPUT} <= kinds
    row = {r.kind for r in load_context_policy().stages[PromptStage.TKASPDMA]}
    assert kinds <= row | {SegmentKind.SCHEMA_INSTRUCTION}


def test_the_reviewer_is_shown_no_identity_no_time_and_no_place_in_a_pipeline() -> None:
    messages, _ = _compose()
    text = "\n".join(str(m["content"]) for m in messages)
    for absent in ("Ally", "CIRIS", "2026-12-04", "PIPELINE", "pipeline", "ASPDMA", "thought", "Nothing has run"):
        assert absent not in text, absent
    assert "VERIFIED SENDER" not in text and "IRIS-" not in text


#: Second-person address to the one who acted: "your task", "your reply", "you did", "you said", ...
_ADDRESSES_THE_ACTOR = re.compile(
    r"\byour (task|reply|replies|answer|action|actions|response|draft|reasoning|tools?)\b"
    r"|\byou (did|said|sent|chose|selected|replied|answered|ran|called|completed|have (done|sent|said|selected))\b",
    re.IGNORECASE,
)


def test_the_english_prompt_speaks_of_the_agent_in_the_third_person() -> None:
    template = yaml.safe_load((PROMPTS / "tkaspdma.yml").read_text(encoding="utf-8"))
    text = "\n".join(template[key] for key in FIELDS)
    assert not _ADDRESSES_THE_ACTOR.search(text), _ADDRESSES_THE_ACTOR.search(text)
    assert "the agent" in text and "the person who asked" in text
    assert template["accord_header"] is False, "the practitioner's ethics text is not this stage's"
    # The composed messages too, around ordinary record text.
    messages, _ = _compose()
    assert not _ADDRESSES_THE_ACTOR.search("\n".join(str(m["content"]) for m in messages))


def _shipped_m1(lang: str) -> str:
    lines = (REPO / f"ciris_engine/data/localized/constitution_ethics_1.3_{lang}.txt").read_text("utf-8").split("\n")
    return next(lines[n + 1].strip() for n, line in enumerate(lines) if line.startswith("**") and "M-1" in line)


def test_m1_is_quoted_from_the_shipped_ethics_text() -> None:
    template = yaml.safe_load((PROMPTS / "tkaspdma.yml").read_text(encoding="utf-8"))
    assert template["m1_text"] == _shipped_m1("en"), "the line under the first M-1 heading, word for word"
    assert template["m1_statement"].count("{m1_text}") == 1
    messages, _ = _compose()
    system = next(m["content"] for m in messages if m["role"] == "system")
    assert f'reads: "{_shipped_m1("en")}"' in system and "{m1_text}" not in system


def test_every_locale_quotes_its_own_shipped_m1() -> None:
    """RATCHET, 2026-12-04: the reviewer judges against the M-1 the agent works under in that language. `m1_text`
    is copied from the locale's ethics text, never translated, so "in justice and wonder" cannot be lost on the way."""
    wrong = []
    for path in sorted((PROMPTS / "localized").glob("*/tkaspdma.yml")):
        template = yaml.safe_load(path.read_text(encoding="utf-8"))
        if template["m1_text"] != _shipped_m1(path.parent.name) or template["m1_statement"].count("{m1_text}") != 1:
            wrong.append(path.parent.name)
    assert not wrong, f"m1_text is not the shipped M-1 line, or the statement does not place it: {wrong}"


def test_an_empty_block_reads_as_the_engines_token() -> None:
    messages, manifest = _compose(replies="", tool_output="")
    user = next(m["content"] for m in messages if m["role"] == "user")
    assert user.count(NOTHING) == 2
    kinds = {segment.kind for segment in manifest.segments}
    assert SegmentKind.HISTORY not in kinds and SegmentKind.TOOL_OUTPUT not in kinds


def test_the_record_is_read_from_the_tasks_thoughts(monkeypatch: pytest.MonkeyPatch) -> None:
    thoughts: List[Any] = [
        _thought("tool", ThoughtStatus.COMPLETED, {"name": "web_search"}, "Main Street Pharmacy closes at 9 pm"),
        _thought("speak", ThoughtStatus.COMPLETED, {"content": "It closes at 9 pm."}),
        _thought("speak", ThoughtStatus.FAILED, {"content": "never delivered"}),
        _thought("task_complete", ThoughtStatus.PROCESSING, {}),
    ]
    assert replies_sent(thoughts) == "It closes at 9 pm."
    assert tool_results(thoughts) == "web_search: Main Street Pharmacy closes at 9 pm"

    task = SimpleNamespace(description="Respond to message from @Sam (ID: u-1) in #api_x: 'when does it close?'")
    monkeypatch.setattr(tk.persistence, "get_thoughts_by_task_id", lambda task_id, occurrence: thoughts)
    monkeypatch.setattr(tk.persistence, "get_task_by_id_any_occurrence", lambda task_id: task)
    messages, _ = _evaluator().compose_prompt(_item(), _selected(HandlerActionType.TASK_COMPLETE))
    user = next(m["content"] for m in messages if m["role"] == "user")
    assert "when does it close?" in user and "@Sam" not in user and "#api_x" not in user, "the person's words only"
    assert "It closes at 9 pm." in user and "never delivered" not in user
    assert "- SPEAK: done" in user and "No reply has been sent" not in user and "most likely" not in user


# ------------------------------------------------------------------------------------------ the policy


def test_the_policy_row_and_version() -> None:
    policy = load_context_policy()
    raw = yaml.safe_load(DEFAULT_POLICY_PATH.read_bytes())
    assert raw["version"] == 7 and policy.version == 7
    assert "dma_output" not in raw["stages"]["pdma"], "its only writer was the bounce re-run, removed in 7"
    assert raw["stages"]["tkaspdma"] == {
        "stage_instruction": "always",
        "schema_instruction": "always",
        "pipeline_position": "always",
        "request": "always",
        "history": "always",
        "action_record": "always",
        "tool_output": "always",
    }
    assert STAGE_ROLES[PromptStage.TKASPDMA] == StageRole.SECOND_PASS
    assert "tkaspdma" not in raw["ablated_stages"], "it reads the request and the replies in full"


def test_every_locale_has_the_prompt_with_the_same_fields() -> None:
    english = yaml.safe_load((PROMPTS / "tkaspdma.yml").read_text(encoding="utf-8"))
    locales = sorted(p.name for p in (PROMPTS / "localized").iterdir() if p.is_dir())
    assert len(locales) == 28
    for locale in locales:
        copy = yaml.safe_load((PROMPTS / "localized" / locale / "tkaspdma.yml").read_text(encoding="utf-8"))
        assert set(copy) == set(english), locale
        for slot in ("{request}", "{replies}", "{action_record}", "{tool_output}"):
            assert copy["context_integration"].count(slot) == 1, (locale, slot)


# ------------------------------------------------------------------------------------------- the trace


def _service(level: TraceDetailLevel) -> AccordMetricsService:
    service = AccordMetricsService(config={"trace_level": level.value, "allow_unkeyed_agent_id": True})
    service._trace_level = level
    return service


def _event(**members: Any) -> Dict[str, Any]:
    return {
        "thought_id": "th-1",
        "verb": "task_complete",
        "original_action": "task_complete",
        "final_action": "task_complete",
        "final_reasoning": "The reply answered what was asked.",
        "verb_specific_data": {},
        **members,
    }


def test_m1_confidence_is_flat_and_at_generic() -> None:
    spec = EVENT_SCHEMAS["VERB_SECOND_PASS_RESULT"]["m1_confidence"]
    assert spec.min_level == TraceLevel.GENERIC and spec.nullable is False and spec.required is False
    data = _service(TraceDetailLevel.GENERIC)._extract_component_data("VERB_SECOND_PASS_RESULT", _event(m1_confidence=0.8))
    assert data["m1_confidence"] == 0.8 and "m1_confidence" not in data["verb_specific_data"]
    assert "final_reasoning" not in data, "the text the stage wrote is not at generic"
    result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, data)
    assert not result.violations and result.data["m1_confidence"] == 0.8


def test_the_reasoning_is_at_full_traces_only() -> None:
    event = _event(m1_confidence=0.8)
    for level, egress in ((TraceDetailLevel.GENERIC, TraceLevel.GENERIC), (TraceDetailLevel.DETAILED, TraceLevel.DETAILED)):
        data = _service(level)._extract_component_data("VERB_SECOND_PASS_RESULT", dict(event))
        assert "final_reasoning" not in enforce_egress_schema("VERB_SECOND_PASS_RESULT", egress, data).data
    data = _service(TraceDetailLevel.FULL_TRACES)._extract_component_data("VERB_SECOND_PASS_RESULT", dict(event))
    kept = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.FULL_TRACES, data).data
    assert kept["final_reasoning"] == "The reply answered what was asked." and kept["m1_confidence"] == 0.8


@pytest.mark.parametrize("members", [{}, {"m1_confidence": None}])
def test_m1_confidence_is_absent_not_null_when_there_is_no_answer(members: Dict[str, Any]) -> None:
    for verb in ("task_complete", "defer"):
        data = _service(TraceDetailLevel.GENERIC)._extract_component_data(
            "VERB_SECOND_PASS_RESULT", _event(verb=verb, **members)
        )
        assert "m1_confidence" not in data


@pytest.mark.parametrize("bad", [None, 1.2, -0.01, "0.5", True])
def test_the_egress_schema_drops_a_value_that_is_not_a_number_from_zero_to_one(bad: Any) -> None:
    result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, {"verb": "task_complete", "m1_confidence": bad})
    assert "m1_confidence" not in result.data and result.violations


def test_the_published_schema_has_the_member() -> None:
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    member = schema["definitions"]["VerbSecondPassResultData"]["properties"]["m1_confidence"]
    assert member == {"type": "number", "minimum": 0.0, "maximum": 1.0, "x-ciris-min-level": "generic"}
    assert "m1_confidence" not in schema["definitions"]["VerbSecondPassResultData"]["required"]


def test_the_reasoning_event_carries_it() -> None:
    base = {"thought_id": "th", "timestamp": "t", "verb": "task_complete", "original_action": "task_complete",
            "original_reasoning": "", "final_action": "task_complete", "final_reasoning": ""}
    assert VerbSecondPassResultEvent(**base).m1_confidence is None
    assert VerbSecondPassResultEvent(**base, m1_confidence=1.0).m1_confidence == 1.0
    with pytest.raises(ValueError):
        VerbSecondPassResultEvent(**base, m1_confidence=1.01)


async def test_the_emitted_event_has_the_answer_and_the_unchanged_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real emitter: final_action equals original_action, the review's number and reasoning ride on the event."""
    from ciris_engine.logic.infrastructure import step_streaming

    seen: List[Any] = []
    stream = step_streaming.reasoning_event_stream
    monkeypatch.setattr(stream, "_subscribers", {object()})
    monkeypatch.setattr(stream, "broadcast_reasoning_event", AsyncMock(side_effect=seen.append))
    monkeypatch.setattr(
        dma_executor,
        "run_tkaspdma",
        AsyncMock(return_value=TKASPDMALLMResult(m1_confidence=0.25, reasoning="The reply left the question open.")),
    )
    processor = object.__new__(ThoughtProcessor)
    processor.dma_orchestrator = SimpleNamespace(tkaspdma_evaluator=Mock())
    processor._time_service = Mock()

    await processor._run_verb_second_pass(_item(), _selected(HandlerActionType.TASK_COMPLETE), SimpleNamespace())

    assert len(seen) == 1
    event = seen[0]
    assert isinstance(event, VerbSecondPassResultEvent)
    assert (event.verb, event.original_action, event.final_action) == ("task_complete",) * 3
    assert event.m1_confidence == 0.25 and event.final_reasoning == "The reply left the question open."
    assert event.original_reasoning == "the person has their answer"
