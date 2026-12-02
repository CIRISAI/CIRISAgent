"""The streaming QA test's expected fields cover every field each stream event model can emit.

CI's Staged QA (all_1) failed on PR #1406 with "thought_start has unexpected fields: identity_profile_sha256, …":
the 3.2.0 action-chain members were added to the event models and the stream test's lists were not. This compares
the two in the unit suite, so the drift is caught before a QA run.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, Set

import pytest

from ciris_engine.schemas.services import runtime_control as rc

SOURCE = Path(__file__).resolve().parents[3] / "tools" / "qa_runner" / "modules" / "streaming_verification.py"

#: stream event type -> the model that emits it
MODELS = {
    "thought_start": rc.ThoughtStartEvent,
    "dma_results": rc.DMAResultsEvent,
    "idma_result": rc.IDMAResultEvent,
    "aspdma_result": rc.ASPDMAResultEvent,
    "tsaspdma_result": rc.TSASPDMAResultEvent,
    "verb_second_pass_result": rc.VerbSecondPassResultEvent,
    "conscience_result": rc.ConscienceResultEvent,
    "action_result": rc.ActionResultEvent,
    "llm_call": rc.LLMCallEvent,
}


def _literal_after(name: str) -> object:
    """The literal assigned to ``name`` inside the stream verifier (found by AST, never executed)."""
    for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {SOURCE}")


@pytest.mark.parametrize("event_type", sorted(MODELS))
def test_every_model_field_is_expected_by_the_stream_test(event_type: str) -> None:
    common: Set[str] = _literal_after("expected_common_fields")  # type: ignore[assignment]
    specific: Dict[str, Set[str]] = _literal_after("event_type_specific_fields")  # type: ignore[assignment]
    expected = common | specific.get(event_type, set())
    missing = sorted(set(MODELS[event_type].model_fields) - expected)
    assert not missing, f"{event_type}: the stream test would reject {missing}"
