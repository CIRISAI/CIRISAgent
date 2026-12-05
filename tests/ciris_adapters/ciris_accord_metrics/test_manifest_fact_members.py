"""ACTION_RESULT's policy_version and four manifest facts, and the three members lifted to generic (trace format
4.0.0; RATCHET crc-v1e sections 1 and 2).

The facts are per model call and differ within a thought, so the thought's value is "true on any call"; the
policy version is the greatest over the calls, null when the thought made no call.
"""

import json
from pathlib import Path
from typing import Any, Dict

from ciris_adapters.ciris_accord_metrics.egress_schema import EVENT_SCHEMAS, TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel

FACTS = AccordMetricsService.MANIFEST_FACT_MEMBERS
SCHEMA_FILE = Path(__file__).resolve().parents[3] / "ciris_adapters/ciris_accord_metrics/schemas/trace_format_v4_0_0.json"


def _service() -> AccordMetricsService:
    service = AccordMetricsService(config={"trace_level": "generic", "allow_unkeyed_agent_id": True})
    service._trace_level = TraceDetailLevel.GENERIC
    return service


def _call(thought_id: str, version: int, **facts: bool) -> Dict[str, Any]:
    manifest = {"policy_version": version, "facts": {name: facts.get(name, False) for name in FACTS}}
    return {"thought_id": thought_id, "context_manifest": manifest}


def _action_result(service: AccordMetricsService, thought_id: str) -> Dict[str, Any]:
    data = service._extract_component_data("ACTION_RESULT", {"thought_id": thought_id, "action_executed": "speak"})
    result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, data)
    assert not result.violations, [v.model_dump() for v in result.violations]
    return dict(result.data)


def test_a_fact_is_true_when_any_call_of_the_thought_had_it() -> None:
    service = _service()
    service._extract_component_data("LLM_CALL", _call("th-1", 4, signed_guidance_in_force=True))
    service._extract_component_data("LLM_CALL", _call("th-1", 4, amendment_in_force=True))
    service._extract_component_data("LLM_CALL", _call("th-1", 3))
    service._extract_component_data("LLM_CALL", _call("th-other", 9, advisory_rule=True))
    data = _action_result(service, "th-1")
    assert data["policy_version"] == 4, "the greatest over the thought's calls, not the last"
    assert data["signed_guidance_in_force"] is True and data["amendment_in_force"] is True
    assert data["id_scoped"] is False and data["advisory_rule"] is False, "another thought's calls do not count"
    assert "th-1" not in service._thought_manifest_facts and "th-other" in service._thought_manifest_facts


def test_a_thought_with_no_model_call_has_no_policy_version_and_false_facts() -> None:
    data = _action_result(_service(), "th-none")
    assert data["policy_version"] is None
    assert [data[name] for name in FACTS] == [False, False, False, False]


def test_a_call_made_outside_the_assembler_adds_nothing() -> None:
    service = _service()
    service._extract_component_data("LLM_CALL", {"thought_id": "th-2", "context_manifest": None})
    assert _action_result(service, "th-2")["policy_version"] is None


def test_held_thoughts_are_bounded() -> None:
    service = _service()
    service.MANIFEST_FACTS_MAX_THOUGHTS = 3  # type: ignore[misc]
    for n in range(5):
        service._fold_manifest_facts(f"th-{n}", {"policy_version": 4, "facts": {}})
    assert list(service._thought_manifest_facts) == ["th-2", "th-3", "th-4"]


def test_the_members_ship_at_generic_and_the_file_requires_them() -> None:
    assert EVENT_SCHEMAS["SNAPSHOT_AND_CONTEXT"]["agent_version"].min_level is TraceLevel.GENERIC
    assert EVENT_SCHEMAS["SNAPSHOT_AND_CONTEXT"]["verify_version"].min_level is TraceLevel.GENERIC
    assert EVENT_SCHEMAS["ASPDMA_RESULT"]["evaluation_time_ms"].min_level is TraceLevel.GENERIC
    definitions = json.loads(SCHEMA_FILE.read_text())["definitions"]
    action = definitions["ActionResultData"]
    # policy_version is null when no call had a manifest and the seal strips nulls, so it cannot be required.
    assert set(action["required"]) == {
        "run_kind",
        "requester_kind",
        "benefit_exchanged",
        *FACTS,
        # crc-v1e section 8.2: on every ACTION_RESULT. call_manifest_digests is not: the seal strips an empty list.
        "manifest_digest_alg",
        "thought_manifests_digest",
        # crc-v1e section 10: the three manifests the agent loaded.
        "accord_manifest_sha256",
        "template_manifest_sha256",
        "reasoning_manifest_sha256",
        "profile_in_force_status",
    }
    assert action["properties"]["policy_version"]["type"] == ["integer", "null"]
    assert all(action["properties"][name]["type"] == "boolean" for name in FACTS)
    # The manifest itself stays at detailed, whole.
    assert definitions["LlmCallData"]["properties"]["context_manifest"]["x-ciris-min-level"] == "detailed"


def test_the_drafters_model_call_time_reaches_the_event_and_the_generic_trace() -> None:
    """RATCHET, 2026-12-04: evaluation_time_ms was on none of 44 ASPDMA_RESULT components. Nothing set it on the
    drafter's result and the event had no such member, so the generic level for it was moot."""
    from types import SimpleNamespace

    from ciris_engine.logic.processors.core.step_decorators import _evaluation_time_ms
    from ciris_engine.schemas.services.runtime_control import ASPDMAResultEvent

    assert _evaluation_time_ms(SimpleNamespace(evaluation_time_ms=812.4)) == 812.4
    assert _evaluation_time_ms(SimpleNamespace(evaluation_time_ms=None)) is None
    assert _evaluation_time_ms(SimpleNamespace(evaluation_time_ms=True)) is None
    assert _evaluation_time_ms(object()) is None
    event = ASPDMAResultEvent(
        thought_id="th", timestamp="t", selected_action="speak", action_rationale="r", evaluation_time_ms=812.4
    )
    assert event.model_dump()["evaluation_time_ms"] == 812.4
