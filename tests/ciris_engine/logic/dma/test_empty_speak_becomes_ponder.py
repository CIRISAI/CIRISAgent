"""A SPEAK with no reply text never reaches the consciences or the handler (phone, 2026-12-14).

After conscience vetoes, the drafter twice chose SPEAK and wrote no speak_content. The conversion filled content=""
and the action went on: every conscience passes an empty draft (nothing to judge), SpeakHandler logged "Missing
channel_id or content", and the person saw "Failed to deliver agent response" twice.

SPEAK now has a second pass in ``ThoughtProcessor._VERB_SECOND_PASS``: code only, no model call. A SPEAK with no text
becomes a PONDER carrying the engine's question, and the pass emits VERB_SECOND_PASS_RESULT (verb speak,
original_action speak, final_action ponder, verb_specific_data.conversion_reason empty_content). The drafter's SPEAK
is what the action-selection call returned, and what that event names. ASPDMA_RESULT, built from the action that
reaches the consciences, says ponder, as it does after every second pass (option (c), Eric 2026-12-14). A SPEAK with
text gets no second pass and no event. The replacement is never a conscience override.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from ciris_engine.schemas.actions.parameters import PonderParams, SpeakParams
from ciris_engine.schemas.dma.results import (
    EMPTY_SPEAK_PONDER_QUESTION,
    ActionSelectionDMAResult,
    ASPDMALLMResult,
    convert_llm_result_to_action_result,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType
from tests.ciris_engine.logic.dma import compose_golden as cg


def _drafted(content: Any) -> ActionSelectionDMAResult:
    llm = ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="answer the person", speak_content=content)
    return convert_llm_result_to_action_result(llm, channel_id="api_chan")


@pytest.fixture
def stream(monkeypatch) -> List[Any]:
    """Every reasoning event the processor broadcasts, in order."""
    from ciris_engine.logic.infrastructure import step_streaming

    seen: List[Any] = []

    class _Stream:
        _subscribers = [object()]
        _recent_events: list = []

        async def broadcast_reasoning_event(self, event: Any) -> None:
            seen.append(event)

    monkeypatch.setattr(step_streaming, "reasoning_event_stream", _Stream())
    return seen


async def _second_pass(draft: ActionSelectionDMAResult, feedback: Any = None) -> ActionSelectionDMAResult:
    """The real dispatch over the real table, as every drafter path runs it."""
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    processor = object.__new__(ThoughtProcessor)
    return await processor._run_verb_second_pass(cg.make_queue_item(), draft, None, conscience_feedback=feedback)


def _aspdma_event_through_the_step(action_result: ActionSelectionDMAResult, *, recursive: bool) -> Any:
    """The ASPDMA_RESULT the conscience step emits for ``action_result``, built by the decorator's own functions."""
    from ciris_engine.logic.processors.core import step_decorators as sd
    from ciris_engine.schemas.conscience.core import EpistemicData
    from ciris_engine.schemas.processors.core import ConscienceApplicationResult
    from ciris_engine.schemas.services.runtime_control import BaseStepData, StepPoint
    from ciris_engine.schemas.streaming.reasoning_stream import create_reasoning_event

    base = BaseStepData(timestamp="2026-12-14T00:00:00+00:00", thought_id="th1", task_id="task1", processing_time_ms=1.0)
    ep = EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0)
    applied = ConscienceApplicationResult(
        original_action=action_result, final_action=action_result, overridden=False, epistemic_data=ep
    )
    step_data = sd._create_conscience_execution_data(base, applied, (action_result,))
    token = sd._in_recursive_conscience.set(recursive)
    try:
        return sd._create_event_for_step(
            StepPoint.CONSCIENCE_EXECUTION, step_data, base.timestamp, create_reasoning_event, None
        )
    finally:
        sd._in_recursive_conscience.reset(token)


# --- the drafter's choice stands at conversion; the second pass replaces it ---------------------------------------


@pytest.mark.parametrize("content", [None, "", "   \n"])
def test_the_drafters_empty_speak_is_kept_as_drafted(content):
    result = _drafted(content)
    assert result.selected_action == HandlerActionType.SPEAK


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "", "   \n"])
async def test_an_empty_speak_leaves_its_second_pass_a_ponder(content, stream):
    out = await _second_pass(_drafted(content))
    assert out.selected_action == HandlerActionType.PONDER
    assert isinstance(out.action_parameters, PonderParams)
    assert out.action_parameters.questions == [EMPTY_SPEAK_PONDER_QUESTION]
    assert out.action_parameters.channel_id == "api_chan"
    assert out.rationale == "answer the person"
    (event,) = stream
    assert (event.verb, event.original_action, event.final_action) == ("speak", "speak", "ponder")
    assert event.verb_specific_data == {"conversion_reason": "empty_content"}
    assert event.second_pass_prompt is None  # no model call


@pytest.mark.asyncio
async def test_a_speak_with_text_gets_no_second_pass_and_no_event(stream):
    draft = _drafted("Hello.")
    out = await _second_pass(draft)
    assert out.selected_action == HandlerActionType.SPEAK
    assert isinstance(out.action_parameters, SpeakParams) and out.action_parameters.content == "Hello."
    assert stream == []


def test_the_question_says_what_happened():
    assert "SPEAK" in EMPTY_SPEAK_PONDER_QUESTION and "nothing was sent" in EMPTY_SPEAK_PONDER_QUESTION


# --- the trace (option (c)) -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_conscience_step_sees_the_ponder_and_aspdma_result_says_so(stream):
    """The step-data link: the conscience step's input is the second pass's output. ASPDMA_RESULT names the ponder;
    the drafter's SPEAK is VERB_SECOND_PASS_RESULT.original_action. No conscience override is involved."""
    out = await _second_pass(_drafted(""))
    event = _aspdma_event_through_the_step(out, recursive=False)
    assert (event.selected_action, event.is_recursive) == ("ponder", False)
    assert "converted_from" not in event.model_dump() and "conversion_reason" not in event.model_dump()
    (second,) = stream
    assert second.original_action == "speak"


@pytest.mark.asyncio
async def test_a_retry_drafts_empty_speak_and_it_goes_through_the_table_too(stream):
    """The conscience retry runs its redraft through the same dispatch (main.py's retry paths) and the same
    conscience step inside RECURSIVE_CONSCIENCE. Each pass emits its own VERB_SECOND_PASS_RESULT, in order, under
    the thought: the agent sets no attempt_index on any event (none of the verbs does); the substrate stamps it per
    (thought_id, event_type) in the FIFO order the capture lock keeps, so these two are attempts 0 and 1."""
    first = await _second_pass(_drafted(""))
    retry = await _second_pass(_drafted("  "), feedback={"reason": "vetoed"})
    assert first.selected_action == retry.selected_action == HandlerActionType.PONDER
    assert [(e.event_type, e.thought_id, e.verb) for e in stream] == [
        (stream[0].event_type, "golden-thought-001", "speak"),
        (stream[0].event_type, "golden-thought-001", "speak"),
    ]
    assert stream[0].event_type.value == "verb_second_pass_result"
    # The same as every other verb's event: no agent-side attempt_index; its position under the thought is it.
    from ciris_engine.schemas.services.runtime_control import VerbSecondPassResultEvent

    assert "attempt_index" not in VerbSecondPassResultEvent.model_fields
    event = _aspdma_event_through_the_step(retry, recursive=True)
    assert (event.selected_action, event.is_recursive) == ("ponder", True)


@pytest.mark.asyncio
async def test_conversion_reason_reaches_the_wire_at_generic(stream):
    """Through egress enforcement at the most restrictive level: conversion_reason kept, and no other key of
    verb_specific_data lowered (a detailed or full key in the same object is still dropped at generic)."""
    from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema
    from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel

    await _second_pass(_drafted(""))
    (event,) = stream
    svc = object.__new__(AccordMetricsService)
    svc._trace_level = TraceDetailLevel.GENERIC
    data = svc._extract_component_data("VERB_SECOND_PASS_RESULT", event.model_dump(mode="json"))
    data["verb_specific_data"] = {
        **data["verb_specific_data"],
        "defer_until": "2026-12-15T00:00:00Z",  # detailed
        "final_parameters": {"x": 1},  # full
        "original_node_id": "user/1",  # full
        "domain_hint": "other",  # generic
    }
    wire = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, data)
    assert dict(wire.data["verb_specific_data"]) == {"conversion_reason": "empty_content", "domain_hint": "other"}
    assert (wire.data["verb"], wire.data["original_action"], wire.data["final_action"]) == ("speak", "speak", "ponder")
    # A token outside the closed set never crosses.
    bad = dict(data, verb_specific_data={"conversion_reason": "the drafter refused"})
    leaked = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, bad)
    assert "the drafter refused" not in str(leaked.data)
