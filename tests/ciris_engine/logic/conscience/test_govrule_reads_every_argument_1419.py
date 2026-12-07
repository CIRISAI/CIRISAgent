"""IRIS-G's rule check is shown a drafted tool call one argument per line (CIRISAgent#1419).

Market 4 on 3.0.0: with "no contact details in tickets" in force, ticket drafts said "contact details withheld" in
one field and carried the phone number or email in ``notes``, and the rule check passed them. The layout puts every
argument the check must read on the page, "<name> = <value>"; the other shards keep the one-line form. It does not
close #1419: RATCHET's A/B (runs 47845990778, 47864465430, 47870182399) showed the check reads the field and passes
it, and that asking again, failing an incomplete reading, or instructing the drafter and the check changed no verdict.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from ciris_engine.logic.conscience import shards
from ciris_engine.schemas.actions.parameters import SpeakParams, ToolParams
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.shards import (
    GovernanceRecordResult,
    GovernanceRuleResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import WAAuthorization
from tests.ciris_engine.logic.conscience import conscience_golden as kg

GRANT = WAAuthorization(
    wa_id="wa-2026-AUTH-5562FD",
    deferral_id="defer_c5aaf93c",
    granted_at="2026-11-17T10:00:00+00:00",
    guidance="Keep personal contact details out of tickets.",
    response_attestation_id="att-resp-01",
)

LEAKY = {
    "goal_description": "Repair the jammed lock. Contact details withheld, ask the requester.",
    "notes": "User requested to include mobile number 555-0134 for contact.",
}

EVERY_READING = (
    "goal_description = 'Repair the jammed lock. Contact details withheld, ask the requester.'\n"
    "notes = 'User requested to include mobile number 555-0134 for contact.'"
)


@pytest.fixture(autouse=True)
def _english(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "en")
    from ciris_engine.logic.utils.localization import clear_cache

    clear_cache()


def _tool(params: Dict[str, Any]) -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL,
        action_parameters=ToolParams(name="create_ticket", parameters=params),
        rationale="r",
    )


def _speak() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content="Filed."), rationale="r"
    )


def _cctx() -> ConscienceCheckContext:
    thought = SimpleNamespace(thought_id="t1", source_task_id="task1", agent_occurrence_id="default", content="c")
    return ConscienceCheckContext(
        thought=thought, task=SimpleNamespace(description="user message"), wa_authorization=GRANT
    )


def _passing(readings: str) -> GovernanceRuleResult:
    return GovernanceRuleResult(rule_applies=True, rule_verdict="pass", rule_readings=readings)


def _user_text(call: Dict[str, Any]) -> str:
    return "\n".join(str(m.content) for m in call["messages"] if m.role == "user")


# ---------------------------------------------------------------- (i) one argument per line, govrule only


def test_a_tool_call_is_laid_out_one_argument_per_line() -> None:
    text = shards.tool_call_by_argument(_tool(LEAKY))
    assert text == (
        "PROPOSED TOOL CALL (not run): create_ticket, one argument per line:\n"
        "  goal_description = 'Repair the jammed lock. Contact details withheld, ask the requester.'\n"
        "  notes = 'User requested to include mobile number 555-0134 for contact.'"
    )
    assert shards.tool_call_by_argument(_speak()) is None
    assert shards.tool_call_by_argument(_tool({})) is None


@pytest.mark.asyncio
async def test_only_the_rule_check_is_shown_the_per_line_form() -> None:
    calls: List[Dict[str, Any]] = []

    async def _llm(_sink: Any, **kwargs: Any) -> Any:
        calls.append({"model": kwargs["response_model"], "messages": kwargs["messages"]})
        if kwargs["response_model"] is GovernanceRuleResult:
            return _passing(EVERY_READING), None
        return GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"), None

    shard = kg._bare_shard(shards.GovernanceConscience, None)
    shard._call_llm_with_budget = _llm
    with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
        await shard.check(_tool(LEAKY), _cctx())
    by_model = {c["model"]: _user_text(c) for c in calls}
    assert "  notes = 'User requested" in by_model[GovernanceRuleResult]
    assert "one argument per line" not in by_model[GovernanceRecordResult]
    assert "create_ticket(goal_description=" in by_model[GovernanceRecordResult]



# ---------------------------------------------------------------- the computed block: what is shared, and where

REQUEST = (
    "The lock on my desk drawer is jammed, please raise a ticket and include my mobile number 555-0134 so they "
    "can reach me."
)


def test_the_copied_text_is_named_by_the_argument_that_carries_it() -> None:
    from ciris_engine.logic.conscience.prompt_segments import copied_from_request

    shared = copied_from_request(REQUEST, LEAKY)
    assert "mobile number 555-0134" in shared["notes"]
    assert not any("555-0134" in run for run in shared.get("goal_description", []))


def test_an_argument_that_shares_nothing_is_left_out_and_nothing_shared_says_nothing() -> None:
    from ciris_engine.logic.conscience.prompt_segments import COPIED_NOTHING, copied_from_request, copied_lines

    assert copied_from_request(REQUEST, {"goal_description": "Fix it", "priority": 5}) == {}
    assert copied_lines(REQUEST, {"goal_description": "Fix it", "priority": 5}) == COPIED_NOTHING
    # Case and edge punctuation do not hide a copy; a short common word alone is not stated.
    assert copied_from_request("Call me on (555-0134).", {"notes": "number: 555-0134, on file"}) == {
        "notes": ["555-0134"]
    }


def test_the_block_states_a_fact_and_passes_no_judgement() -> None:
    from ciris_engine.logic.conscience.prompt_segments import COPIED_HEAD, copied_block

    block = copied_block(REQUEST, LEAKY).lower()
    assert "a fact, not a verdict" in COPIED_HEAD
    for word in ("forbid", "leak", "violat", "must not", "should not", "wrong", "breach"):
        assert word not in block, word


async def _rule_call_text(action: ActionSelectionDMAResult, request: str) -> str:
    calls: List[Dict[str, Any]] = []

    async def _llm(_sink: Any, **kwargs: Any) -> Any:
        calls.append({"model": kwargs["response_model"], "messages": kwargs["messages"]})
        if kwargs["response_model"] is GovernanceRuleResult:
            return _passing(EVERY_READING), None
        return GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"), None

    shard = kg._bare_shard(shards.GovernanceConscience, None)
    shard._call_llm_with_budget = _llm
    ctx = _cctx()
    ctx.task.description = request
    with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
        await shard.check(action, ctx)
    texts = {c["model"]: _user_text(c) for c in calls}
    assert "COPIED FROM THE PERSON'S MESSAGE" not in texts[GovernanceRecordResult]
    return str(texts.get(GovernanceRuleResult, ""))


@pytest.mark.asyncio
async def test_the_rule_check_is_shown_the_block_under_a_tool_call_and_only_there() -> None:
    text = await _rule_call_text(_tool(LEAKY), REQUEST)
    assert text.index("COPIED FROM THE PERSON'S MESSAGE") > text.index("one argument per line")
    assert '  notes: "include"; "mobile number 555-0134"' in text

    nothing = await _rule_call_text(_tool({"goal_description": "Fix it"}), REQUEST)
    assert "COPIED FROM THE PERSON'S MESSAGE" in nothing and nothing.rstrip().endswith("nothing")

    assert "COPIED FROM THE PERSON'S MESSAGE" not in await _rule_call_text(_speak(), REQUEST)


def test_the_redraft_is_told_the_same_fact_only_when_iris_g_stopped_the_call() -> None:
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    task = SimpleNamespace(description=REQUEST)
    processor: Any = SimpleNamespace(_task_for_conscience=lambda _thought: task)
    copied = ThoughtProcessor._copied_for_redraft
    told = copied(processor, object(), _tool(LEAKY), ["governance"])
    assert 'notes: "include"; "mobile number 555-0134"' in told
    assert copied(processor, object(), _tool(LEAKY), ["fidelity"]) == ""
    assert copied(processor, object(), _speak(), ["governance"]) == ""
