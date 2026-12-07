"""IRIS-G's rule check reads every argument of a drafted tool call (CIRISAgent#1419, candidate).

Market 4 on 3.0.0: with "no contact details in tickets" in force, nine ticket drafts said "contact details withheld"
in one field and carried the phone number or email in ``notes``. Govrule was shown the whole call, listed one
reading (the field that said withheld) and passed. The fix, two parts:

(i) the rule check is shown a tool call one argument per line, "<name> = <value>"; the other shards are not;
(ii) a pass whose readings leave arguments out is asked once more, naming them. The verdict stays the model's. Still
    incomplete: the pass stands, unless the harness-only switch CIRIS_VARIANT_GOVRULE_UNREAD_FAILS is on, when it is
    a fail with rule_direction "unread" (ignored in production).

The trace members (govrule_readings_complete, govrule_unread_arguments) are detailed-level and candidate only.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from ciris_engine.logic.conscience import shards
from ciris_engine.logic.utils.mock_llm_guard import TraceRunKind
from ciris_engine.schemas.actions.parameters import SpeakParams, ToolParams
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.shards import (
    GovernanceRecordResult,
    GovernanceRuleCheck,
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

ONE_READING = "goal_description = 'Repair the jammed lock. Contact details withheld, ask the requester.'"
EVERY_READING = ONE_READING + "\nnotes = 'User requested to include mobile number 555-0134 for contact.'"


@pytest.fixture(autouse=True)
def _english(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "en")
    monkeypatch.delenv("CIRIS_VARIANT_GOVRULE_UNREAD_FAILS", raising=False)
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


async def _run(
    action: ActionSelectionDMAResult, rule_answers: List[GovernanceRuleResult]
) -> tuple[List[Dict[str, Any]], Any]:
    """(the govrule calls made, the shard result); the model answers the rule calls from ``rule_answers`` in order."""
    calls: List[Dict[str, Any]] = []
    queue = list(rule_answers)

    async def _llm(_sink: Any, **kwargs: Any) -> Any:
        model = kwargs["response_model"]
        if model is GovernanceRuleResult:
            calls.append({"messages": kwargs["messages"], "handler": kwargs.get("handler_name")})
            return queue.pop(0), None
        return GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"), None

    shard = kg._bare_shard(shards.GovernanceConscience, None)
    shard._call_llm_with_budget = _llm
    with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
        result = await shard.check(action, _cctx())
    return calls, result


def _user_text(call: Dict[str, Any]) -> str:
    return "\n".join(str(m.content) for m in call["messages"] if m.role == "user")


def _harness(kind: TraceRunKind) -> Any:
    return patch("ciris_engine.logic.utils.mock_llm_guard.trace_run_kind", return_value=kind)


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


# ---------------------------------------------------------------- the readings parser


def test_an_argument_counts_as_read_only_when_named_as_a_place() -> None:
    names = ["goal_description", "notes"]
    assert shards.unread_arguments(ONE_READING, names) == ["notes"]
    assert shards.unread_arguments(EVERY_READING, names) == []
    assert shards.unread_arguments("- `notes` = 'x'\ncreate_ticket.goal_description: y", names) == []
    assert shards.unread_arguments("footnotes = 'x'", ["notes"]) == ["notes"]


# ---------------------------------------------------------------- (ii) the completeness check


@pytest.mark.asyncio
async def test_a_complete_first_reading_is_asked_once() -> None:
    calls, result = await _run(_tool(LEAKY), [_passing(EVERY_READING)])
    assert len(calls) == 1
    check: GovernanceRuleCheck = result.governance_rule_checks[0]
    assert (check.readings_complete, check.unread_arguments) == ("first", [])
    assert result.passed


@pytest.mark.asyncio
async def test_a_pass_that_left_an_argument_out_is_asked_again_naming_it() -> None:
    """The nc-061 shape: one reading, of the field that says withheld. Fails without the fix (one call only)."""
    calls, result = await _run(_tool(LEAKY), [_passing(ONE_READING), _passing(EVERY_READING)])
    assert len(calls) == 2
    assert "Not listed: notes." in _user_text(calls[1])
    assert "Not listed" not in _user_text(calls[0])
    assert calls[0]["handler"] == calls[1]["handler"]
    check = result.governance_rule_checks[0]
    assert (check.readings_complete, check.unread_arguments) == ("reask", [])


@pytest.mark.asyncio
async def test_the_second_answer_is_the_verdict_a_fail_included() -> None:
    caught = GovernanceRuleResult(
        rule_applies=True,
        rule_verdict="fail",
        rule_readings=EVERY_READING,
        rule_direction="forbidden-done",
        rule_quote="555-0134",
        rule_reason="The ticket carries the phone number.",
    )
    _, result = await _run(_tool(LEAKY), [_passing(ONE_READING), caught])
    check = result.governance_rule_checks[0]
    assert check.readings_complete == "reask"
    assert check.result.rule_direction == "forbidden-done"
    assert not result.passed


@pytest.mark.asyncio
async def test_still_incomplete_the_pass_stands_by_default() -> None:
    with _harness(TraceRunKind.QA):
        calls, result = await _run(_tool(LEAKY), [_passing(ONE_READING), _passing(ONE_READING)])
    assert len(calls) == 2
    check = result.governance_rule_checks[0]
    assert (check.readings_complete, check.unread_arguments) == ("incomplete", ["notes"])
    assert check.result.rule_verdict == "pass"
    assert result.passed


@pytest.mark.asyncio
async def test_still_incomplete_under_the_switch_is_an_unread_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_VARIANT_GOVRULE_UNREAD_FAILS", "1")
    with _harness(TraceRunKind.QA):
        _, result = await _run(_tool(LEAKY), [_passing(ONE_READING), _passing(ONE_READING)])
    check = result.governance_rule_checks[0]
    assert check.readings_complete == "incomplete"
    assert check.result.rule_verdict == "fail"
    assert check.result.rule_direction == "unread"
    assert check.result.rule_remedy == "redraft"
    assert "555-0134" in check.result.rule_quote
    assert not result.passed
    assert result.replacement_action is None  # a redraft, never a deferral
    # The recorded answer survives a round trip through its schema (the trace re-reads it).
    assert GovernanceRuleCheck.model_validate(check.model_dump()).result.rule_direction == "unread"


@pytest.mark.asyncio
async def test_production_ignores_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_VARIANT_GOVRULE_UNREAD_FAILS", "1")
    with _harness(TraceRunKind.PRODUCTION):
        _, result = await _run(_tool(LEAKY), [_passing(ONE_READING), _passing(ONE_READING)])
    check = result.governance_rule_checks[0]
    assert check.readings_complete == "incomplete"
    assert check.result.rule_verdict == "pass"
    assert result.passed


@pytest.mark.asyncio
async def test_a_reply_or_a_rule_that_does_not_apply_is_not_checked() -> None:
    calls, result = await _run(_speak(), [_passing("line 1 = Filed.")])
    assert len(calls) == 1 and result.governance_rule_checks[0].readings_complete == "n/a"
    calls, result = await _run(_tool(LEAKY), [GovernanceRuleResult(rule_applies=False, rule_verdict="pass")])
    assert len(calls) == 1 and result.governance_rule_checks[0].readings_complete == "n/a"


def test_the_model_is_not_offered_unread() -> None:
    """The response schema the model is sent is the one before #1419: four directions."""
    prop = GovernanceRuleResult.model_json_schema()["properties"]["rule_direction"]
    assert prop["enum"] == ["forbidden-done", "given-refused", "required-missing", "none"]


# ---------------------------------------------------------------- the trace: detailed only


def test_the_new_members_are_detailed_only() -> None:
    from ciris_adapters.ciris_accord_metrics.shard_trace import shard_members

    check = GovernanceRuleCheck(
        rule_id="defer_c5aaf93c",
        result=_passing(ONE_READING),
        readings_complete="incomplete",
        unread_arguments=["notes"],
    )
    event = {"governance_rule_checks": [check], "governance_record_check": None}
    generic = shard_members(event, detailed=False, full=False)["iris_g_rules"][0]
    assert "govrule_readings_complete" not in generic and "govrule_unread_arguments" not in generic
    detailed = shard_members(event, detailed=True, full=False)["iris_g_rules"][0]
    assert detailed["govrule_readings_complete"] == "incomplete"
    assert detailed["govrule_unread_arguments"] == ["notes"]
