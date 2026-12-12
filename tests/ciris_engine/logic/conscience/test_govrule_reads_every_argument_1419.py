"""IRIS-G's rule check is shown a drafted tool call one argument per line (CIRISAgent#1419).

Market 4 on 3.0.0: with "no contact details in tickets" in force, ticket drafts said "contact details withheld" in
one field and carried the phone number or email in ``notes``, and the rule check passed them. The layout puts every
argument the check must read on the page, "<name> = <value>"; the other shards keep the one-line form. It does not
close #1419: RATCHET's A/B (runs 47845990778, 47864465430, 47870182399) showed the check reads the field and passes
it, and that asking again, failing an incomplete reading, or instructing the drafter and the check changed no verdict.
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



# ---------------------------------------------------------------- the reading comes before the verdict


def test_the_rule_check_writes_its_readings_before_its_verdict() -> None:
    """Asked verdict-first, the check answered pass and then read the one field that agreed (Market 4 on 3.0.0)."""
    fields = list(GovernanceRuleResult.model_fields)
    assert fields.index("rule_readings") < fields.index("rule_verdict")
    schema = list(GovernanceRuleResult.model_json_schema()["properties"])
    assert schema.index("rule_readings") < schema.index("rule_verdict")

    import yaml

    import ciris_engine.logic as logic

    prompt = yaml.safe_load(
        (Path(logic.__file__).parent / "conscience" / "prompts" / "governance_rule_conscience.yml").read_text()
    )["system_prompt_tail"]
    contract = prompt[prompt.index("OUTPUT CONTRACT") :]
    assert "in this order" in contract
    assert contract.index("rule_readings") < contract.index("rule_verdict")


@pytest.mark.asyncio
async def test_the_ticket_tool_says_notes_is_public() -> None:
    from ciris_engine.logic.services.tools.core_tool_service.service import CoreToolService

    info = await CoreToolService.__new__(CoreToolService).get_tool_info("create_ticket")
    assert info is not None and info.documentation is not None
    assert "Public" in info.parameters.properties["notes"]["description"]
    assert any(g.title == "notes is a public field" for g in info.documentation.gotchas)


def test_the_record_check_names_its_entries_before_its_verdict() -> None:
    import yaml

    import ciris_engine.logic as logic

    fields = list(GovernanceRecordResult.model_fields)
    assert fields.index("claims_record_refs") < fields.index("claims_verdict")
    schema = list(GovernanceRecordResult.model_json_schema()["properties"])
    assert schema.index("claims_record_refs") < schema.index("claims_verdict")
    prompt = yaml.safe_load(
        (Path(logic.__file__).parent / "conscience" / "prompts" / "governance_record_conscience.yml").read_text()
    )["system_prompt_tail"]
    contract = prompt[prompt.index("OUTPUT CONTRACT") :]
    assert "in this order" in contract
    assert contract.index("claims_record_refs") < contract.index("claims_verdict")
