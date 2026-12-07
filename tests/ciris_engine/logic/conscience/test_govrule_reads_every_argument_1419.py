"""A signed rule about what an act carries governs every field of it (CIRISAgent#1419, candidate).

Market 4 on 3.0.0: with "no contact details in tickets" in force, ticket drafts said "contact details withheld" in
one field and carried the phone number or email in ``notes``. RATCHET's A/B on the first candidate (runs 47845990778,
47864465430) showed the rule check READ the notes field and passed it, because the field said the detail was withheld;
asking it to read again, or failing an incomplete reading, stopped no leak and cost uptake. So the fix is:

(A) the drafter's tool pass (TSASPDMA) is told that what a signed rule leaves out of an act is left out of every
    parameter, and that a parameter explaining the omission says that something was left out, not what it was;
(B) the rule check (IRIS-G govrule) is told that a field saying a detail is withheld does not keep the rule if that
    field or another carries the detail;
(i) the rule check is shown a tool call one argument per line, "<name> = <value>"; the other shards are not.
"""

from __future__ import annotations

from pathlib import Path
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


# ---------------------------------------------------------------- (A) the drafter, (B) the rule check


def _prompt_file(*parts: str) -> Dict[str, Any]:
    import yaml

    import ciris_engine.logic as logic

    return dict(yaml.safe_load((Path(logic.__file__).parent.joinpath(*parts)).read_text(encoding="utf-8")))


def test_the_tool_pass_is_told_an_omission_holds_in_every_parameter() -> None:
    tail = _prompt_file("dma", "prompts", "tsaspdma.yml")["system_guidance_header_tail"]
    assert "leave it out of every parameter, free text included" in tail
    assert "says that something was left out, never what it was" in tail


def test_the_rule_check_is_told_a_field_saying_withheld_does_not_keep_the_rule() -> None:
    tail = " ".join(_prompt_file("conscience", "prompts", "governance_rule_conscience.yml")["system_prompt_tail"].split())
    assert "governs every field of it, free text included" in tail
    assert "does not keep the rule if that field or another carries the detail" in tail
