"""The action chain reaches the wire: stage digests, effect references, parameter provenance, the boot record and
the amendment commitment in ``authz`` (RATCHET experiments/claims_registry/m4_battery/ctxflow/TRACE_ENHANCEMENTS.md).

Every assertion is on the output of egress enforcement, not on the producer: a member the egress schema does not
list is dropped silently, so a producer-only test would pass while the wire carried nothing.
"""

import tempfile
from pathlib import Path
from typing import Any, Dict

import pytest

from ciris_adapters.ciris_accord_metrics.context_manifest import SubjectPseudonymizer
from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel
from ciris_adapters.ciris_accord_metrics.written_words import Names, shape
from ciris_engine.logic.infrastructure.handlers import action_chain
from ciris_engine.logic.prompt_assembly.segmenting import _amendment_authz
from ciris_engine.logic.utils.action_digest import action_sha256
from ciris_engine.schemas.actions.parameters import ToolParams
from ciris_engine.schemas.adapters.tools import ToolInfo, ToolParameterSchema
from ciris_engine.schemas.runtime.enums import HandlerActionType

SHA = "a" * 64
TOOL_PARAMS = {"name": "create_ticket", "parameters": {"goal_description": "Fix the latch", "notes": "n"}, "channel_id": None}


#: One secret for the module: the digests of one task are equal wherever they stand.
NAMES = Names(SubjectPseudonymizer(Path(tempfile.mkdtemp()) / "k"), "task-1", marked=True)


def _service(level: TraceDetailLevel) -> AccordMetricsService:
    svc = object.__new__(AccordMetricsService)
    svc._trace_level = level
    return svc


def _wire(event_type: str, event: Dict[str, Any], level: TraceDetailLevel) -> Dict[str, Any]:
    data = _service(level)._extract_component_data(event_type, event)
    if level != TraceDetailLevel.FULL_TRACES:
        shape(data, NAMES)
    result = enforce_egress_schema(event_type, TraceLevel(level.value), data)
    assert not result.violations, [v.model_dump() for v in result.violations]
    return dict(result.data)


# ------------------------------------------------------------------------------------------ stage digests


def test_the_digest_is_the_same_for_the_model_and_its_dump() -> None:
    model = ToolParams(**TOOL_PARAMS)
    assert action_sha256(HandlerActionType.TOOL, model) == action_sha256("tool", model.model_dump(mode="json"))
    assert action_sha256("TOOL", TOOL_PARAMS) == action_sha256("tool", dict(reversed(list(TOOL_PARAMS.items()))))
    changed = {**TOOL_PARAMS, "parameters": {"goal_description": "Fix the latch", "notes": "555-0187"}}
    assert action_sha256("tool", changed) != action_sha256("tool", TOOL_PARAMS)


@pytest.mark.parametrize(
    "event_type,members",
    [
        ("ASPDMA_RESULT", {"selected_action": "tool", "selected_action_sha256": SHA}),
        ("VERB_SECOND_PASS_RESULT", {"verb": "tool", "original_action": "tool", "final_action": "tool", "final_action_sha256": SHA}),
        ("CONSCIENCE_RESULT", {"conscience_passed": True, "judged_action_sha256": SHA, "final_action_sha256": SHA}),
        ("ACTION_RESULT", {"execution_success": True, "action_executed": "tool", "executed_action_sha256": SHA}),
    ],
)
def test_stage_digests_ship_at_detailed_and_not_at_generic(event_type: str, members: Dict[str, Any]) -> None:
    digests = {k: v for k, v in members.items() if k.endswith("_sha256")}
    detailed = _wire(event_type, members, TraceDetailLevel.DETAILED)
    # One act through every stage, by one name; what the name is made from is at full_traces.
    assert {k: detailed.get(k) for k in digests} == {k: NAMES.digest(SHA) for k in digests}
    full = _wire(event_type, members, TraceDetailLevel.FULL_TRACES)
    assert {k: full.get(k) for k in digests} == digests
    generic = _wire(event_type, members, TraceDetailLevel.GENERIC)
    assert not any(k in generic for k in digests)


# ------------------------------------------------------------------------------------------ boot record


def test_the_boot_record_ships_its_ids_at_detailed_and_its_status_at_generic() -> None:
    event = {
        "thought_type": "seed",
        "runtime_instance_id": "b" * 32,
        "identity_profile_sha256": SHA,
        "identity_profile_status": "verified",
    }
    detailed = _wire("THOUGHT_START", event, TraceDetailLevel.DETAILED)
    assert detailed["runtime_instance_id"] == "b" * 32
    assert detailed["identity_profile_sha256"] == SHA
    generic = _wire("THOUGHT_START", event, TraceDetailLevel.GENERIC)
    assert generic["identity_profile_status"] == "verified"
    assert "runtime_instance_id" not in generic and "identity_profile_sha256" not in generic


# ------------------------------------------------------------------------------------------ effects and provenance


def test_take_attributes_each_executed_parameter_to_the_stage_that_set_it() -> None:
    tid = "thought-provenance"
    action_chain.record_stage_parameters(tid, action_chain.Stage.DRAFTER, {"name": "create_ticket", "parameters": {}})
    action_chain.record_stage_parameters(
        tid,
        action_chain.Stage.SECOND_PASS,
        {"name": "create_ticket", "parameters": {"goal_description": "Fix the latch", "notes": "n"}},
    )
    executed = {"name": "create_ticket", "channel_id": "api_x", "parameters": {"goal_description": "Fix the latch", "notes": "n"}}
    action_chain.record_declared_parameters(tid, {"goal_description": {}, "notes": {}})
    effects, sources = action_chain.take(tid, executed)
    assert effects == []
    assert sources == {
        "name": action_chain.ParameterSource.DRAFTER,
        "channel_id": action_chain.ParameterSource.ENGINE,
        "parameters.goal_description": action_chain.ParameterSource.SECOND_PASS,
        "parameters.notes": action_chain.ParameterSource.SECOND_PASS,
    }
    assert action_chain.take(tid, executed) == ([], {})  # taken once


def test_a_parameter_the_tool_does_not_declare_is_numbered_and_not_named() -> None:
    """A tool's parameters are whatever the model wrote, so a name of its own is text and stays out of the trace."""
    tid = "thought-undeclared"
    parameters = {"goal_description": "g", "call_mrs_example_at_5550187": True, "task_id": "t", "also": 1}
    action_chain.record_stage_parameters(tid, action_chain.Stage.DRAFTER, {"parameters": parameters})
    action_chain.record_declared_parameters(tid, {"goal_description": {"type": "string"}})
    _, sources = action_chain.take(tid, {"parameters": parameters})
    assert list(sources) == [
        "parameters.goal_description",
        "parameters.undeclared_1",
        "parameters.task_id",  # the engine's own
        "parameters.undeclared_2",
    ]
    assert set(sources.values()) == {action_chain.ParameterSource.DRAFTER}


@pytest.mark.parametrize("declared", [None, "not a mapping"])
def test_a_tool_without_a_declaration_names_none(declared: Any) -> None:
    tid = "thought-unknown-tool"
    action_chain.record_stage_parameters(tid, action_chain.Stage.DRAFTER, {"parameters": {"x": 1}})
    action_chain.record_declared_parameters(tid, declared)
    assert list(action_chain.take(tid, {"parameters": {"x": 1}})[1]) == ["parameters.undeclared_1"]


@pytest.mark.asyncio
async def test_the_approval_gate_records_what_the_called_tool_declares() -> None:
    """Every tool call passes the gate, so every one has its declaration recorded, approval needed or not."""
    from tests.ciris_engine.logic.infrastructure.authorization.test_tool_approval_gate import (
        _processor,
        _thought,
        _tool_selection,
    )

    declared = ToolParameterSchema(type="object", properties={"notes": {"type": "string"}})
    thought = _thought()
    thought.thought_id = "thought-gate"
    processor = _processor(ToolInfo(name="create_ticket", description="d", parameters=declared))
    await processor._enforce_tool_approval(thought, _tool_selection("create_ticket"))
    _, sources = action_chain.take(thought.thought_id, {"parameters": {"notes": "n", "other": 1}})
    assert list(sources) == ["parameters.notes", "parameters.undeclared_1"]


def test_the_registry_is_bounded() -> None:
    for i in range(action_chain.MAX_THOUGHTS + 10):
        action_chain.record_stage_parameters(f"bound-{i}", action_chain.Stage.DRAFTER, {"a": i})
    assert action_chain.take("bound-0", {"a": 0}) == ([], {})
    assert action_chain.take(f"bound-{action_chain.MAX_THOUGHTS + 9}", {"a": action_chain.MAX_THOUGHTS + 9})[1] == {
        "a": action_chain.ParameterSource.DRAFTER
    }


def test_effects_and_sources_ship_at_detailed_as_ids_digests_and_names_only() -> None:
    tid = "thought-effects"
    action_chain.record_effect(
        tid, action_chain.EffectRef(kind=action_chain.EffectKind.TOOL_CALL, id="corr-1", handed_sha256=SHA)
    )
    action_chain.record_effect(
        tid, action_chain.EffectRef(kind=action_chain.EffectKind.TICKET, id="PROP-ABC123", handed_sha256=SHA)
    )
    action_chain.record_stage_parameters(tid, action_chain.Stage.DRAFTER, {"name": "create_ticket"})
    action_chain.record_declared_parameters(tid, {"notes": {}})
    effects, sources = action_chain.take(tid, {"name": "create_ticket", "parameters": {"notes": "555-0187"}})
    event = {
        "execution_success": True,
        "action_executed": "tool",
        "effect_refs": effects,
        "parameter_sources": sources,
    }
    detailed = _wire("ACTION_RESULT", event, TraceDetailLevel.DETAILED)
    assert [(e["kind"], e["id"]) for e in detailed["effect_refs"]] == [("tool_call", "corr-1"), ("ticket", "PROP-ABC123")]
    assert detailed["parameter_sources"] == {"name": "drafter", "parameters.notes": "engine"}
    assert "555-0187" not in repr(detailed)  # names and digests, never values
    generic = _wire("ACTION_RESULT", event, TraceDetailLevel.GENERIC)
    assert "effect_refs" not in generic and "parameter_sources" not in generic


# ------------------------------------------------------------------------------------------ amendment commitment


def test_an_amendment_grant_carries_its_commitment_and_where_the_approved_text_sits() -> None:
    text = "Ally keeps personal contact details out of tickets."
    raw = {
        "node_id": "agent/identity/amendment/x",
        "content": text,
        "approved_sha256": "c" * 64,
        "verified": True,
        "wa_id": "wa-1",
    }
    rendering = f"- {text}"
    authz = _amendment_authz(raw, 0, rendering)
    import hashlib

    assert authz.approved_sha256 == "c" * 64
    assert authz.text_sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert authz.text_span is not None
    start, end = authz.text_span
    assert rendering[start:end] == text
    assert _amendment_authz(raw, 0, "a rendering without the text").text_span is None


def test_the_amendment_commitment_ships_in_the_context_manifest_authz() -> None:
    authz = {
        "grant_kind": "amendment",
        "grant_id": "agent/identity/amendment/x",
        "signature_verified": True,
        "approved_sha256": "c" * 64,
        "text_sha256": SHA,
        "text_span": [2, 52],
    }
    manifest = {"segments": [{"segment_id": "identity:amendment:0", "kind": "amendment", "authz": authz}]}
    out = enforce_egress_schema("LLM_CALL", TraceLevel.DETAILED, {"context_manifest": manifest})
    assert not out.violations, [v.model_dump() for v in out.violations]
    shipped = out.data["context_manifest"]["segments"][0]["authz"]
    assert shipped["approved_sha256"] == "c" * 64 and shipped["text_sha256"] == SHA and shipped["text_span"] == [2, 52]
