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
