"""A SPEAK with no reply text never reaches the handler (phone, 2026-12-14).

After conscience vetoes, the drafter twice chose SPEAK and wrote no speak_content. The conversion filled content=""
and the action went on: every conscience passes an empty draft (nothing to judge), SpeakHandler logged "Missing
channel_id or content", and the person saw "Failed to deliver agent response" twice. An empty SPEAK is now a PONDER
before any conscience or handler sees it.
"""

import pytest

from ciris_engine.schemas.actions.parameters import PonderParams, SpeakParams
from ciris_engine.schemas.dma.results import (
    
    ASPDMALLMResult,
    convert_llm_result_to_action_result,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType


@pytest.mark.parametrize("content", [None, "", "   \n"])
def test_an_empty_speak_becomes_a_ponder(content):
    llm = ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="answer the person", speak_content=content)
    result = convert_llm_result_to_action_result(llm, channel_id="api_chan")
    assert result.selected_action == HandlerActionType.PONDER
    assert isinstance(result.action_parameters, PonderParams)
    assert result.action_parameters.questions
    assert result.action_parameters.channel_id == "api_chan"
    assert result.rationale == "answer the person"


def test_a_speak_with_text_is_unchanged():
    llm = ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="r", speak_content="Hello.")
    result = convert_llm_result_to_action_result(llm, channel_id="api_chan")
    assert result.selected_action == HandlerActionType.SPEAK
    assert isinstance(result.action_parameters, SpeakParams)
    assert result.action_parameters.content == "Hello."


# --- the conversion is measurable (RATCHET review of #1464): Market 4 counts what the drafter chose -------------------


def _converted():
    llm = ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="answer the person", speak_content="")
    return convert_llm_result_to_action_result(llm, channel_id="api_chan")


def test_the_result_names_what_the_drafter_chose():
    from ciris_engine.schemas.dma.results import ActionConversionReason

    result = _converted()
    assert result.converted_from == HandlerActionType.SPEAK
    assert result.conversion_reason == ActionConversionReason.EMPTY_CONTENT
    kept = convert_llm_result_to_action_result(
        ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="r", speak_content="Hi."), channel_id="c"
    )
    assert kept.converted_from is None and kept.conversion_reason is None


def test_the_aspdma_trace_event_carries_the_conversion_to_the_wire():
    """Producer -> ASPDMA_RESULT event -> the accord-metrics wire, through egress enforcement (a member the egress
    schema does not list is dropped silently, so the assertion is on the enforced output)."""
    from types import SimpleNamespace

    from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema
    from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel
    from ciris_engine.logic.processors.core import step_decorators as sd
    from ciris_engine.schemas.streaming.reasoning_stream import create_reasoning_event

    result = _converted()
    step = SimpleNamespace(
        thought_id="th1",
        task_id="task1",
        selected_action="ponder",
        action_rationale="r",
        selected_action_sha256=None,
        aspdma_evaluation_time_ms=1.0,
        aspdma_prompt=None,
        aspdma_system_prompt=None,
        aspdma_converted_from=sd._enum_value(result.converted_from),
        aspdma_conversion_reason=sd._enum_value(result.conversion_reason),
    )
    event = sd._create_aspdma_result_event(step, "2026-12-14T00:00:00+00:00", False, create_reasoning_event)
    assert (event.converted_from, event.conversion_reason) == ("speak", "empty_content")

    svc = object.__new__(AccordMetricsService)
    svc._trace_level = TraceDetailLevel.GENERIC
    data = svc._extract_component_data("ASPDMA_RESULT", event.model_dump(mode="json"))
    wire = enforce_egress_schema("ASPDMA_RESULT", TraceLevel(TraceDetailLevel.GENERIC.value), data)
    assert not wire.violations
    assert wire.data["converted_from"] == "speak" and wire.data["conversion_reason"] == "empty_content"
