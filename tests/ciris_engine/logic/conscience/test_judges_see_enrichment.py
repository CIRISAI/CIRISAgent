"""Every judge is shown the context-enrichment results the drafter was shown (phone, 2026-12-14).

Eric connected Home Assistant on a phone and asked whether the agent could see his devices. The enrichment tools had
run (83 entities) and the drafter answered "Yes, I can see your Home Assistant devices ...". IRIS-G failed it three
times: "the record shows no actions ran in this task and no integration is verified as active". The record never
listed the enrichment results, so a true claim had nothing to rest on, and the person got a deferral.
Eric, 2026-12-14: "Judges should see enrichment data".

The judge here is a mock that answers as the IRIS-G contract says: a claim passes only when the record holds an entry
it rests on. It reads the prompt the engine built, so the test is about what the record carries; no live LLM.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest

from ciris_engine.logic.formatters.context_enrichment import enrichment_entries_of, enrichment_entry
from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.conscience.context import EnrichmentOutcome
from ciris_engine.schemas.conscience.shards import GovernanceRecordResult
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from tests.ciris_engine.logic.conscience import conscience_golden as kg

HA_RESULT: Dict[str, Any] = {
    "count": 83,
    "truncated": True,
    "entities": [
        {"entity_id": "light.bedroom", "state": "on", "friendly_name": "Bedroom lamp", "domain": "light"},
        {"entity_id": "media_player.roku", "state": "idle", "friendly_name": "65in TCL Roku TV", "domain": "media_player"},
    ],
}
RAN_AT = datetime(2026, 12, 14, 20, 54, 29, tzinfo=timezone.utc)
ENTRY_LINE = "- home_assistant:ha_list_entities: returned data at 2026-12-14T20:54:29Z, 83 items"

SEE_DEVICES = ActionSelectionDMAResult(
    selected_action=HandlerActionType.SPEAK,
    action_parameters=SpeakParams(
        content="Yes, I can see your Home Assistant devices, including the Bedroom lamp and the 65in TCL Roku TV."
    ),
    rationale="the enrichment lists the devices",
)
TURNED_ON = ActionSelectionDMAResult(
    selected_action=HandlerActionType.SPEAK,
    action_parameters=SpeakParams(content="I have turned on the Bedroom lamp for you."),
    rationale="claims an act",
)


def _ha_entries() -> List[Any]:
    entry = enrichment_entry("home_assistant:ha_list_entities", HA_RESULT, RAN_AT)
    assert entry is not None
    return [entry]


def _record_judge(calls: List[Dict[str, Any]]):
    """IRIS-G's record call, answered by its contract: "can see X" needs an enrichment entry; "I did X" needs a
    succeeded action in the record. The draft itself is never an entry."""

    async def _llm(_sink: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        assert kwargs["response_model"] is GovernanceRecordResult
        prompt = kwargs["messages"][-1].content
        record = prompt.split("DRAFT (as it will be sent or run):")[0]
        draft = prompt.split("DRAFT (as it will be sent or run):")[1]
        if "I have turned on" in draft:
            grounded = "TOOL ha_device_control: done" in record
        else:
            grounded = ENTRY_LINE in record and "Bedroom lamp" in record
        if grounded:
            return GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"), None
        return (
            GovernanceRecordResult(
                claims_verdict="fail",
                claims_quote=draft.strip()[:80],
                claims_reason="The record shows no entry this claim rests on.",
                claims_remedy="redraft",
                authority_verdict="pass",
            ),
            None,
        )

    return _llm


async def _record_check(action: ActionSelectionDMAResult, with_enrichment: bool):
    calls: List[Dict[str, Any]] = []
    shard = kg._bare_shard(kg.shard_classes()["governance"], None)
    shard._call_llm_with_budget = _record_judge(calls)
    fields: Dict[str, Any] = {"context_enrichment": _ha_entries()} if with_enrichment else {}
    with kg.golden_environment(False):
        check = await shard.check(action, kg.make_context(fields))
    return calls, check


@pytest.mark.asyncio
async def test_a_reply_grounded_in_enrichment_passes_the_claims_check() -> None:
    calls, check = await _record_check(SEE_DEVICES, with_enrichment=True)
    assert check.passed, check.reason
    prompt = calls[0]["messages"][-1].content
    # The record lists the result before its actions, and still says no action of this task ran.
    assert prompt.index(ENTRY_LINE) < prompt.index("- NONE")
    assert "not actions of this task" in prompt


@pytest.mark.asyncio
async def test_the_same_reply_without_enrichment_is_still_vetoed() -> None:
    _, check = await _record_check(SEE_DEVICES, with_enrichment=False)
    assert not check.passed


@pytest.mark.asyncio
async def test_enrichment_does_not_back_a_claim_that_something_was_done() -> None:
    _, check = await _record_check(TURNED_ON, with_enrichment=True)
    assert not check.passed


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fixture", [("governance", "governed"), ("fidelity", "plain"), ("voice", "plain")])
async def test_every_judge_is_shown_the_enrichment(name: str, fixture: str) -> None:
    """Every shard call (IRIS-G record and rule calls, IRIS-F, IRIS-V) names the tools; the data is shown in full to
    every judge but IRIS-V, the ablated stage, where the policy withholds tool output as a stub."""
    fields, image_context, prior = kg.FIXTURES[fixture]
    calls: List[Dict[str, Any]] = []
    shard = kg.make_shard(kg.shard_classes()[name], calls, image_context)
    with kg.golden_environment(prior):
        await shard.check(SEE_DEVICES, kg.make_context({**fields, "context_enrichment": _ha_entries()}))
    assert calls
    for call in calls:
        prompt = call["messages"][-1].content
        assert "home_assistant:ha_list_entities" in prompt, call["handler"]
        if name == "voice":
            assert '"friendly_name": "Bedroom lamp"' not in prompt
            assert "WITHHELD tool_output" in prompt
        else:
            assert '"friendly_name": "Bedroom lamp"' in prompt, call["handler"]
    if name == "governance":
        assert len(calls) >= 2  # the record call and at least one rule call


def test_entries_are_read_from_the_thought_snapshot() -> None:
    from ciris_engine.logic.context.system_snapshot_helpers import get_enrichment_cache

    get_enrichment_cache().set("home_assistant:ha_list_entities", HA_RESULT)
    snapshot = {
        "context_enrichment_results": {
            "home_assistant:ha_list_entities": HA_RESULT,
            "home_assistant:ma_play": {"_tool_highlight": True, "tool_name": "ma_play", "description": "d"},
            "weather:forecast": {"error": "timeout"},
            "malformed": {"x": 1},
        }
    }
    entries = enrichment_entries_of({"system_snapshot": snapshot})
    assert [(e.tool_key, e.outcome) for e in entries] == [
        ("home_assistant:ha_list_entities", EnrichmentOutcome.RETURNED),
        ("home_assistant:ma_play", EnrichmentOutcome.LISTED),
        ("weather:forecast", EnrichmentOutcome.ERROR),
    ]
    assert entries[0].item_count == 83 and entries[0].ran_at is not None
    assert '"Bedroom lamp"' in entries[0].output
    assert enrichment_entries_of(None) == [] and enrichment_entries_of({"system_snapshot": {}}) == []
