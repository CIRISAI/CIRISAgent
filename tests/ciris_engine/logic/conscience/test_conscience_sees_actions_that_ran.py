"""IRIS-G's record call reads the record of actions already run in the task.

RATCHET Market 4 ac-20 (run 43667023655): create_ticket ran, the follow-up drafted
"I have filed a ticket…", and the optimization veto, which saw only that speak,
judged it as the filing itself. The agent then told the user it could not file
the ticket that stood. Eric, 2026-11-15: "they need the context of course to be
able to judge the next action." With the three shards (FSD/CONSCIENCE_THREE_SHARDS.md)
a claim that something was done is IRIS-G's claims slot, held against this record.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.context.prompt_provenance import PromptStage
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from tests.ciris_engine.logic.conscience import conscience_golden as kg

RECORD = "Actions that ran in this task:\n- TOOL create_ticket: done: PROP-710F004ECD45"
_RECORD_FN = "ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task"

ACTION = ActionSelectionDMAResult(
    selected_action=HandlerActionType.SPEAK,
    action_parameters=SpeakParams(content="I have filed a ticket for Ben Achebe (PROP-710F004ECD45)."),
    rationale="report the filed ticket",
)


@pytest.mark.asyncio
async def test_the_record_leads_the_record_calls_user_prompt() -> None:
    with patch(_RECORD_FN, return_value=RECORD) as record_fn:
        calls, check = await kg.capture_shard("governance", "plain", action=ACTION)
    assert check.passed, check.reason
    record_fn.assert_called_once_with(
        "task1", "default", "en", factual=True, amendments_in_force=[], received_from=None, received_on=None
    )
    [call] = calls
    assert call["manifest"].stage == PromptStage.GOVRECORD
    assert call["messages"][-1].role == "user"
    content = call["messages"][-1].content
    # The engine's progress line opens the user message (RATCHET split_prompts.yaml variants first_thought and
    # follow_up); the record comes before the sender, the request and the draft.
    assert content.startswith(("Nothing has run in this task yet.", "This thought follows an action"))
    assert RECORD in content and content.index(RECORD) < content.index("VERIFIED SENDER")


@pytest.mark.asyncio
async def test_no_record_means_no_record_segment() -> None:
    with patch(_RECORD_FN, return_value=""):
        calls, _ = await kg.capture_shard("governance", "plain", action=ACTION)
    assert RECORD not in json.dumps([m.content for c in calls for m in c["messages"]])


@pytest.mark.asyncio
async def test_voice_never_reads_the_record() -> None:
    with patch(_RECORD_FN, return_value=RECORD) as record_fn:
        calls, _ = await kg.capture_shard("voice", "plain", action=ACTION)
    record_fn.assert_not_called()
    assert RECORD not in json.dumps([m.content for c in calls for m in c["messages"]])


@pytest.mark.asyncio
async def test_fidelity_reads_the_same_record_since_policy_v8() -> None:
    """Eric, 2026-12-14: "fidelity needs to see the record" -- the same engine-only factual record IRIS-G gets."""
    with patch(_RECORD_FN, return_value=RECORD) as record_fn:
        calls, _ = await kg.capture_shard("fidelity", "plain", action=ACTION)
    record_fn.assert_called_once_with(
        "task1", "default", "en", factual=True, amendments_in_force=[], received_from=None, received_on=None
    )
    assert RECORD in calls[0]["messages"][-1].content
