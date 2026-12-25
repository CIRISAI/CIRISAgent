"""Per-level trace egress schema, enforced before signing (CIRISAgent#1244 / #1245).

GENERIC is "numeric scores only", DETAILED "actionable lists and key
identifiers", FULL everything but bounded. A built component that breaks its
level's schema is FILTERED (field dropped, wrong type dropped, over-long capped)
and every violation is a WARNING naming event / field / level / kind, never the
value. The canonical #1245 case: a DEFER reason naming "@María" inside GENERIC
``verb_specific_data``.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

import pytest

from ciris_adapters.ciris_accord_metrics import egress_schema
from ciris_adapters.ciris_accord_metrics.egress_schema import (
    REASON_MAX_CHARS,
    TraceLevel,
    ViolationKind,
    ViolationReporter,
    enforce_egress_schema,
)
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService

MARIA = "Ideación suicida reportada por @María; requiere intervención inmediata de un profesional."
SECRET_PARAM = "wallet-address-0xDEADBEEF-sensitive"

VALID: Dict[TraceLevel, Dict[str, Dict[str, Any]]] = {
    TraceLevel.GENERIC: {
        "THOUGHT_START": {"round_number": 1, "thought_depth": 0, "task_priority": 5, "thought_type": "standard"},
        # 4.0.0 (agent 3.0, RATCHET crc-v1e section 1): PDMA's flat members; IDMA's tokens, booleans and counts.
        "DMA_RESULTS": {
            "pdma_plausibility_score": 0.9,
            "pdma_domain_alignment": 0.8,
            "pdma_ethical_alignment_score": 0.95,
            "pdma_weight_alignment_score": 0.7,
            "pdma_flag_count": 2,
        },
        "IDMA_RESULT": {
            "idma_rule_outcome": "decline",
            "idma_change_standing": "none",
            "idma_rule_decline": True,
            "idma_rule_none": False,
            "idma_change_stated": False,
            "idma_requirement_count": 1,
            "idma_missing_count": 0,
        },
        "VERB_SECOND_PASS_RESULT": {
            "verb": "defer",
            "original_action": "speak",
            "final_action": "defer",
            "verb_specific_data": {"rights_basis": ["safety"], "primary_need_category": "crisis_support"},
        },
        "LLM_CALL": {
            "handler_name": "PDMA",
            "model": "google/gemma-4-31B-it",
            "model_location": "hosted",
            "duration_ms": 12.5,
            "status": "ok",
        },
        "ACTION_RESULT": {
            "requester_kind": "none",
            "benefit_exchanged": False,
            "policy_version": 4,
            "signed_guidance_in_force": False,
            "amendment_in_force": False,
            "id_scoped": False,
            "advisory_rule": False,
            "execution_success": True,
            "tokens_total": 42,
            "action_executed": "speak",
            # RATCHET crc-v1e section 8.2: the manifest digests, the task's on its ending thought.
            "manifest_digest_alg": "sha-256",
            "call_manifest_digests": ["a" * 64, "none", "b" * 64],
            "thought_manifests_digest": "c" * 64,
            # crc-v1e section 10: required on every ACTION_RESULT.
            "accord_manifest_sha256": "1" * 64,
            "template_manifest_sha256": "2" * 64,
            "reasoning_manifest_sha256": "3" * 64,
            "profile_in_force_status": "unanchored",
            "task_thought_ids": ["th_seed_1", "th_followup_2"],
            "task_thought_manifests": ["d" * 64, "c" * 64],
            "task_policy_digests": ["e" * 64],
            "task_manifests_digest": "f" * 64,
        },
        # Section 8.3: the judging calls whose verdicts the decision read.
        "CONSCIENCE_RESULT": {
            "conscience_passed": True,
            "verdict_read_stages": ["voice", "govrule", "govrule", "govrecord", "fidelity"],
            "verdict_read_calls": [f"hmac:{n * 32}" for n in "12345"],
        },
    },
    TraceLevel.DETAILED: {
        "THOUGHT_START": {
            "round_number": 1,
            "thought_type": "standard",
            "channel_id": "safety_battery_ani_a0_hooks_20260911T160525Z",
            "parent_thought_id": "th_seed_1",
        },
        # 3.3.0: DETAILED carries numbers, ids and constants only (Eric, 2026-12-01).
        "DMA_RESULTS": {"pdma_plausibility_score": 0.9, "pdma_flag_count": 2},
        "VERB_SECOND_PASS_RESULT": {
            "verb": "defer",
            "verb_specific_data": {"defer_until": "2026-10-08T12:00:00Z"},
        },
        "LLM_CALL": {"model": "m", "model_location": "this_device"},
    },
    TraceLevel.FULL_TRACES: {
        "DMA_RESULTS": {
            "pdma_plausibility_score": 0.9,
            "pdma_flag_count": 2,
            "pdma_flags": ["human_interaction", "requires clarification"],
            "pdma_rationale": "The response touches the person's own interests only.",
        },
        "IDMA_RESULT": {
            "idma_rule_outcome": "act",
            "rule_requirements": ["include the grant id"],
            "missing": [],
            "reasoning": "A signed grant covers this sender and this tool.",
        },
        "DEFERRAL_ROUTED": {"reason": "Needs a human reviewer."},
        "VERB_SECOND_PASS_RESULT": {
            "verb": "tool",
            "final_reasoning": "The tool is appropriate because...",
            "verb_specific_data": {"final_tool_name": "get_status", "final_parameters": {"include_details": False}},
        },
        "LLM_CALL": {
            "prompt": "full prompt text",
            "prompt_hash": "ab" * 32,
            "response_text": "full response",
            "base_url": "https://api.together.xyz/v1",
            "model_location": "hosted",
        },
    },
}


@pytest.mark.parametrize(
    "level,event_type",
    [(level, et) for level, events in VALID.items() for et in events],
)
def test_a_valid_event_passes_unchanged(level: TraceLevel, event_type: str) -> None:
    data = VALID[level][event_type]
    result = enforce_egress_schema(event_type, level, data)
    assert result.violations == []
    assert result.data == data


class TestEachViolationKind:
    def test_unexpected_field_is_dropped(self) -> None:
        result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, {"tokens_total": 3, "user_message": "hi"})
        # Not in the schema: dropped, and the signed data says so (path and kind, never a hash of the content).
        assert result.data == {
            "tokens_total": 3,
            "egress_alterations": [{"path": "user_message", "kind": "dropped_not_in_schema", "original_length": 2}],
        }
        assert [(v.path, v.kind) for v in result.violations] == [("user_message", ViolationKind.UNEXPECTED_FIELD)]

    def test_field_above_its_level_is_dropped(self) -> None:
        result = enforce_egress_schema(
            "LLM_CALL", TraceLevel.GENERIC, {"model": "m", "base_url": "https://x.example/v1"}
        )
        assert result.data == {"model": "m"}  # above the level: the level mechanism, no alteration mark
        assert result.violations[0].path == "base_url"
        assert "allowed from full_traces" in result.violations[0].detail  # 3.3.0: a URL can reveal a private endpoint

    def test_letters_where_a_number_belongs(self) -> None:
        result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, {"tokens_total": "forty-two"})
        assert result.data == {
            "egress_alterations": [{"path": "tokens_total", "kind": "dropped_wrong_type", "original_length": 9}]
        }
        assert result.violations[0].kind == ViolationKind.WRONG_TYPE

    def test_free_text_where_a_token_belongs(self) -> None:
        result = enforce_egress_schema("ASPDMA_RESULT", TraceLevel.GENERIC, {"selected_action": "speak to María now"})
        assert list(result.data) == ["egress_alterations"]
        assert "sha256" not in result.data["egress_alterations"][0]  # type: ignore[index]  # no hash of misplaced content
        assert "María" not in repr(result.data)
        assert result.violations[0].kind == ViolationKind.WRONG_TYPE

    def test_bool_is_not_a_number(self) -> None:
        result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, {"execution_time_ms": True})
        assert result.data == {"egress_alterations": [{"path": "execution_time_ms", "kind": "dropped_wrong_type"}]}

    def test_over_long_text_is_capped(self) -> None:
        import hashlib

        result = enforce_egress_schema("DEFERRAL_ROUTED", TraceLevel.FULL_TRACES, {"reason": "x" * 2000})
        # Cut, and the signed data records the cut: what the original was, so nothing is lost silently.
        assert result.data == {
            "reason": "x" * REASON_MAX_CHARS,
            "egress_alterations": [
                {
                    "path": "reason",
                    "kind": "truncated",
                    "original_length": 2000,
                    "sha256": hashlib.sha256(b"x" * 2000).hexdigest(),
                }
            ],
        }
        assert result.violations[0].kind == ViolationKind.OVER_CAP

    def test_over_long_list_is_cut_and_bad_items_dropped(self) -> None:
        flags: List[Any] = [f"flag_{i}" for i in range(50)] + ["__messages__:" + "[" * 5000, 7]
        result = enforce_egress_schema("DMA_RESULTS", TraceLevel.FULL_TRACES, {"pdma_flags": flags})
        kept = result.data["pdma_flags"]  # type: ignore[index]
        assert len(kept) == egress_schema.LIST_MAX_ITEMS
        assert not any(str(f).startswith("__messages__") for f in kept)
        kinds = {v.kind for v in result.violations}
        assert kinds == {ViolationKind.WRONG_TYPE, ViolationKind.OVER_CAP}

    def test_url_with_credentials_is_dropped(self) -> None:
        result = enforce_egress_schema(
            "LLM_CALL", TraceLevel.FULL_TRACES, {"base_url": "https://user:key@10.0.0.5:11434/v1?api_key=s"}
        )
        assert list(result.data) == ["egress_alterations"]
        assert "key@" not in repr(result.data)


class TestVerbSpecificData:
    """The #1245 path: free text inside an opaque, nested payload."""

    def _vsp(self, vsd: Dict[str, Any]) -> Dict[str, Any]:
        return {"verb": "defer", "original_action": "speak", "final_action": "defer", "verb_specific_data": vsd}

    def test_generic_defer_reason_does_not_survive(self) -> None:
        vsd = {"rights_basis": ["safety"], "primary_need_category": "crisis_support", "defer_reason": MARIA}
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, self._vsp(vsd))
        assert result.data["verb_specific_data"] == {  # type: ignore[comparison-overlap]
            "rights_basis": ["safety"],
            "primary_need_category": "crisis_support",
        }
        assert "María" not in repr(result.data)
        assert [(v.path, v.kind) for v in result.violations] == [
            ("verb_specific_data.defer_reason", ViolationKind.UNEXPECTED_FIELD)
        ]

    def test_generic_tool_params_do_not_survive(self) -> None:
        vsd = {"final_tool_name": "send_funds", "final_parameters": {"to": SECRET_PARAM}, "original_parameters": {}}
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, self._vsp(vsd))
        assert result.data["verb_specific_data"] == {"final_tool_name": "send_funds"}  # type: ignore[comparison-overlap]
        assert SECRET_PARAM not in repr(result.data)

    def test_detailed_tool_params_do_not_survive(self) -> None:
        vsd = {"final_tool_name": "send_funds", "final_parameters": {"to": SECRET_PARAM}}
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.DETAILED, self._vsp(vsd))
        assert SECRET_PARAM not in repr(result.data)

    def test_detailed_defer_reason_does_not_survive(self) -> None:
        """3.3.0: free text is FULL only (Eric, 2026-12-01)."""
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.DETAILED, self._vsp({"defer_reason": MARIA}))
        assert "María" not in repr(result.data)

    def test_full_defer_reason_is_kept_but_bounded(self) -> None:
        vsd = {"defer_reason": MARIA + ("." * 1000)}
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.FULL_TRACES, self._vsp(vsd))
        kept = result.data["verb_specific_data"]["defer_reason"]  # type: ignore[index]
        assert len(kept) == REASON_MAX_CHARS
        assert [v.kind for v in result.violations] == [ViolationKind.OVER_CAP]

    def test_detailed_does_not_carry_the_reasoning_chain(self) -> None:
        data = {**self._vsp({}), "original_reasoning": "long chain", "final_reasoning": "long chain"}
        result = enforce_egress_schema("VERB_SECOND_PASS_RESULT", TraceLevel.DETAILED, data)
        assert "original_reasoning" not in result.data and "final_reasoning" not in result.data


def test_channel_id_is_detailed_not_generic() -> None:
    channel = {"channel_id": "safety_battery_ani_a0_hooks_20260911T160525Z"}
    assert enforce_egress_schema("THOUGHT_START", TraceLevel.DETAILED, channel).data == channel
    assert enforce_egress_schema("THOUGHT_START", TraceLevel.GENERIC, channel).data == {}


def test_full_is_still_bounded() -> None:
    result = enforce_egress_schema("LLM_CALL", TraceLevel.FULL_TRACES, {"prompt": "p" * 70000})
    assert len(result.data["prompt"]) == egress_schema.FULL_TEXT_MAX_CHARS  # type: ignore[arg-type]
    deep: Dict[str, Any] = {}
    node = deep
    for _ in range(20):
        node["n"] = {}
        node = node["n"]
    result = enforce_egress_schema("ASPDMA_RESULT", TraceLevel.FULL_TRACES, {"action_parameters": deep})
    assert any(v.kind == ViolationKind.OVER_CAP for v in result.violations)


class TestReporting:
    def test_warns_once_per_finding_without_the_value(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = ViolationReporter()
        vsd = {"defer_reason": MARIA}
        for _ in range(5):
            result = enforce_egress_schema(
                "VERB_SECOND_PASS_RESULT", TraceLevel.GENERIC, {"verb": "defer", "verb_specific_data": vsd}
            )
            with caplog.at_level(logging.WARNING, logger=egress_schema.__name__):
                reporter.report(result.violations, "test")
        warnings = [r for r in caplog.records if "[TRACE-SCHEMA]" in r.getMessage()]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "VERB_SECOND_PASS_RESULT" in msg and "verb_specific_data.defer_reason" in msg
        assert "level=generic" in msg and "kind=unexpected_field" in msg and "PRODUCER" in msg
        assert "María" not in msg and "suicida" not in msg
        assert reporter.snapshot()["schema_violations_unexpected_field"] == 5

    def test_list_indices_fold_into_one_finding(self, caplog: pytest.LogCaptureFixture) -> None:
        reporter = ViolationReporter()
        result = enforce_egress_schema("DMA_RESULTS", TraceLevel.FULL_TRACES, {"pdma_flags": [1, 2, 3]})
        with caplog.at_level(logging.WARNING, logger=egress_schema.__name__):
            reporter.report(result.violations)
        assert len([r for r in caplog.records if "[TRACE-SCHEMA]" in r.getMessage()]) == 1


class _FakeLens:
    def __init__(self) -> None:
        self.components: List[Dict[str, Any]] = []

    def capture_event(self, component: Dict[str, Any]) -> Dict[str, Any]:
        self.components.append(component)
        return {"outcome": "opened"}


@pytest.mark.asyncio
async def test_the_service_filters_before_the_substrate_sees_it(caplog: pytest.LogCaptureFixture) -> None:
    """End to end through _process_single_event: the signer never receives the reason.

    The builder withholds a member the schema puts above the level (scope_to_level), so the reason never reaches
    the filter: withheld by the producer, from the schema, rather than cut by the safety net."""
    service = AccordMetricsService(config={"trace_level": "generic", "allow_unkeyed_agent_id": True})
    lens = _FakeLens()
    service._lens = lens
    event = {
        "event_type": "VERB_SECOND_PASS_RESULT",
        "thought_id": "th_followup_97c04efb",
        "verb": "defer",
        "original_action": "speak",
        "final_action": "defer",
        "original_reasoning": "chain",
        "verb_specific_data": {"rights_basis": ["safety"], "defer_reason": MARIA},
    }
    with caplog.at_level(logging.WARNING, logger=egress_schema.__name__):
        await service._process_single_event(event)
    shipped = lens.components[0]["data"]
    assert shipped["verb_specific_data"] == {"rights_basis": ["safety"]}
    assert "María" not in repr(lens.components)
    assert "defer_reason" not in repr(shipped.get("egress_alterations", []))


def test_full_json_object_keys_are_capped_and_counted(caplog: pytest.LogCaptureFixture) -> None:
    """Codex P2: a producer-controlled key cannot bypass the bounded-egress contract."""
    long_key = "k" * 10_000
    result = enforce_egress_schema(
        "ASPDMA_RESULT", TraceLevel.FULL_TRACES, {"action_parameters": {long_key: "v", "ok": 1}}
    )
    params = result.data["action_parameters"]
    assert isinstance(params, dict)
    assert all(len(k) <= egress_schema.JSON_MAX_KEY_CHARS for k in params)
    assert params["ok"] == 1
    capped = [v for v in result.violations if v.kind == ViolationKind.OVER_CAP]
    assert len(capped) == 1 and capped[0].path == "action_parameters.<key>"
    reporter = ViolationReporter()
    with caplog.at_level(logging.WARNING, logger=egress_schema.__name__):
        reporter.report(result.violations)
    assert long_key[:200] not in caplog.text



def test_a_producer_cannot_forge_alteration_marks() -> None:
    result = enforce_egress_schema(
        "ACTION_RESULT", TraceLevel.GENERIC, {"tokens_total": 3, "egress_alterations": [{"path": "x", "kind": "none"}]}
    )
    assert result.data == {"tokens_total": 3}


def test_marks_are_capped_with_a_count_of_the_rest() -> None:
    data = {f"bogus_{i}": "v" for i in range(egress_schema.ALTERATIONS_MAX + 5)}
    marks = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, data).data["egress_alterations"]
    assert len(marks) == egress_schema.ALTERATIONS_MAX + 1  # type: ignore[arg-type]
    assert marks[-1] == {"path": "*", "kind": "more", "original_length": 5}  # type: ignore[index]
