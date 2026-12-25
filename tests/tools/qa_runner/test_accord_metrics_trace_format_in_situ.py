"""The accord_metrics QA check that validates the sealed traces of a real run against the format each one declares.

It must pass on valid components and FAIL on a violation, on no traces, and on traces with no components: a check
that passes having validated nothing is not a check.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytest.importorskip("jsonschema")

from ciris_adapters.ciris_accord_metrics.services import TRACE_FORMAT_BEFORE, TRACE_FORMAT_VERSION  # noqa: E402
from tools.qa_runner.modules.accord_metrics_tests import AccordMetricsTests  # noqa: E402

#: The node decides which of the two the agent writes.
DECLARED: Dict[str, Any] = {"deployment_profile": {"trace_format_version": TRACE_FORMAT_VERSION}}


#: The members the published schema requires of every ACTION_RESULT.
REQUIRED: Dict[str, Any] = {
    "requester_kind": "none",
    "benefit_exchanged": False,
    "policy_version": 4,
    "signed_guidance_in_force": False,
    "amendment_in_force": False,
    "id_scoped": False,
    "advisory_rule": False,
    # RATCHET crc-v1e section 8.2: on every ACTION_RESULT.
    "manifest_digest_alg": "sha-256",
    "thought_manifests_digest": "c" * 64,
    # crc-v1e section 10: the three manifests the agent loaded.
    "accord_manifest_sha256": "1" * 64,
    "template_manifest_sha256": "2" * 64,
    "reasoning_manifest_sha256": "3" * 64,
    "profile_in_force_status": "unanchored",
}


def _component(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "component_type": "action",
        "event_type": "ACTION_RESULT",
        "timestamp": "2026-12-01T00:00:01Z",
        "agent_id_hash": "0123456789abcdef",
        "data": {**REQUIRED, **data},
    }


def _check(
    tmp_path: Path, components: List[Dict[str, Any]], write: bool = True, declared: Dict[str, Any] = DECLARED
) -> tuple[bool, str]:
    if write:
        inst = tmp_path / "accord-0"
        inst.mkdir()
        batch = {"events": [{"trace": {"trace_id": "th-1", "components": components, **declared}}]}
        (inst / "lens-batch-00000000.json").write_text(json.dumps(batch))
    tests = AccordMetricsTests.__new__(AccordMetricsTests)
    tests.qa_reports_dir = tmp_path
    return asyncio.run(tests._test_traces_validate_against_trace_format())


def test_valid_components_pass(tmp_path: Path) -> None:
    ok, msg = _check(tmp_path, [_component({"run_kind": "qa", "executed_action_sha256": "a" * 64})])
    assert ok, msg
    assert "ACTION_RESULT×1" in msg


def test_the_format_before_passes_as_well(tmp_path: Path) -> None:
    declared = {"deployment_profile": {"trace_format_version": TRACE_FORMAT_BEFORE}}
    ok, msg = _check(tmp_path, [_component({"run_kind": "qa"})], declared=declared)
    assert ok, msg


@pytest.mark.parametrize("declared", [{}, {"deployment_profile": {"trace_format_version": "3.3.0"}}])
def test_a_trace_that_declares_no_format_of_ours_fails_and_says_so(tmp_path: Path, declared: Dict[str, Any]) -> None:
    ok, msg = _check(tmp_path, [_component({"run_kind": "qa"})], declared=declared)
    assert not ok and "which this agent does not write" in msg


def test_a_member_the_schema_does_not_know_fails(tmp_path: Path) -> None:
    ok, msg = _check(tmp_path, [_component({"run_kind": "qa", "not_a_member": 1})])
    assert not ok and "1 schema violation" in msg and "ACTION_RESULT" in msg


def test_no_sealed_traces_fails(tmp_path: Path) -> None:
    ok, msg = _check(tmp_path, [], write=False)
    assert not ok and "nothing was validated" in msg


def test_traces_without_components_fail(tmp_path: Path) -> None:
    ok, msg = _check(tmp_path, [])
    assert not ok and "no components" in msg


def _check_server_06_tee(tmp_path: Path, components: List[Dict[str, Any]]) -> tuple[bool, str]:
    """Server 0.6's tee: one unsealed trace per file, <instance>/trace-<seq:08>.json (no lens-batch wrapper)."""
    inst = tmp_path / "accord_generic"
    inst.mkdir()
    (inst / "trace-00000000.json").write_text(json.dumps({"trace_id": "th-1", "components": components, **DECLARED}))
    tests = AccordMetricsTests.__new__(AccordMetricsTests)
    tests.qa_reports_dir = tmp_path
    return asyncio.run(tests._test_traces_validate_against_trace_format())


def test_the_server_06_one_trace_per_file_tee_is_read(tmp_path: Path) -> None:
    # Release build 47751734813: the run captured 37 traces in this layout and every trace check said "no traces".
    ok, msg = _check_server_06_tee(tmp_path, [_component({"run_kind": "qa", "executed_action_sha256": "a" * 64})])
    assert ok, msg
    assert "ACTION_RESULT×1" in msg


def test_a_violation_in_a_server_06_tee_file_still_fails(tmp_path: Path) -> None:
    ok, msg = _check_server_06_tee(tmp_path, [_component({"run_kind": "qa", "not_a_member": 1})])
    assert not ok and "1 schema violation" in msg
