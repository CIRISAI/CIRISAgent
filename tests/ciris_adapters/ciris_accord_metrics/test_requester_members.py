"""ACTION_RESULT's requester_kind, requester_id and benefit_exchanged (trace format 4.0.0; RATCHET crc-v1e, 1 and 5).

All three ship at ``generic``. ``benefit_exchanged`` is true only for a production run in which a SPEAK or TOOL ran,
succeeded, was released by a passing conscience pass, and was asked for by someone known not to be the owner.
"""

from pathlib import Path
from typing import Any, Dict

import pytest

from ciris_adapters.ciris_accord_metrics.context_manifest import SubjectPseudonymizer
from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel

#: An exchange with another party, as the engine reports it.
EXCHANGE: Dict[str, Any] = {
    "execution_success": True,
    "action_executed": "speak",
    "requester_subject_id": "wa-2026-11-01-ABCDEF",
    "requester_is_owner": False,
    "released_by_conscience": True,
}


def _service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_kind: str = "prod-personal") -> AccordMetricsService:
    service = AccordMetricsService(config={"trace_level": "generic", "allow_unkeyed_agent_id": True})
    service._trace_level = TraceDetailLevel.GENERIC
    service._subject_pseudonymizer = SubjectPseudonymizer(key_path=tmp_path / "k.key")
    # The unit suite runs under the mock LLM, whose run kind is always "mock": the kind is forced here.
    monkeypatch.setattr(service, "_run_kind", lambda: run_kind)
    return service


def _generic(service: AccordMetricsService, event: Dict[str, Any]) -> Dict[str, Any]:
    data = service._extract_component_data("ACTION_RESULT", event)
    result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, data)
    assert not result.violations, [v.model_dump() for v in result.violations]
    return dict(result.data)


def test_an_exchange_with_another_ships_at_generic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path, monkeypatch)
    data = _generic(service, EXCHANGE)
    assert data["requester_kind"] == "other"
    assert data["benefit_exchanged"] is True
    # The manifest's pseudonym of the same subject (hmac_sha256_16), never the id.
    assert data["requester_id"] == service._subject_pseudonymizer.pseudonym("wa-2026-11-01-ABCDEF")
    assert len(data["requester_id"]) == 16 and int(data["requester_id"], 16) >= 0
    assert "wa-2026-11-01-ABCDEF" not in repr(data)


@pytest.mark.parametrize("run_kind", ["production", "prod-personal", "prod-managed"])
def test_every_production_kind_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_kind: str) -> None:
    assert _generic(_service(tmp_path, monkeypatch, run_kind), EXCHANGE)["benefit_exchanged"] is True


@pytest.mark.parametrize("run_kind", ["mock", "qa", "battery"])
def test_no_harness_or_mock_trace_claims_a_benefit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_kind: str
) -> None:
    data = _generic(_service(tmp_path, monkeypatch, run_kind), EXCHANGE)
    assert data["benefit_exchanged"] is False and data["requester_kind"] == "other"


@pytest.mark.parametrize(
    "change",
    [
        {"action_executed": "ponder"},
        {"action_executed": "defer"},
        {"action_executed": "task_complete"},
        {"execution_success": False},
        {"error": "action_objection_undischarged"},
        {"released_by_conscience": False},  # the engine's fallback after a stopped last attempt
        {"requester_is_owner": True},
        {"requester_is_owner": None},  # the owner could not be read
        {"requester_subject_id": None},
    ],
)
def test_each_condition_is_needed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Dict[str, Any]) -> None:
    data = _generic(_service(tmp_path, monkeypatch), {**EXCHANGE, **change})
    assert data["benefit_exchanged"] is False


def test_a_tool_that_ran_for_another_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _generic(_service(tmp_path, monkeypatch), {**EXCHANGE, "action_executed": "tool"})["benefit_exchanged"] is True


def test_the_three_kinds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path, monkeypatch)
    owner = _generic(service, {**EXCHANGE, "requester_is_owner": True})
    assert owner["requester_kind"] == "owner" and owner["requester_id"] is not None
    # A declined or deferred request still names its requester.
    declined = _generic(service, {**EXCHANGE, "action_executed": "defer"})
    assert declined["requester_kind"] == "other" and declined["requester_id"] == owner["requester_id"]
    nobody = _generic(service, {"execution_success": True, "action_executed": "speak", "released_by_conscience": True})
    assert nobody == {**nobody, "requester_kind": "none", "requester_id": None, "benefit_exchanged": False}


def test_no_key_means_no_pseudonym_and_never_the_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path, monkeypatch)
    monkeypatch.setattr(service._subject_pseudonymizer, "key", lambda: None)
    data = _generic(service, EXCHANGE)
    assert data["requester_id"] is None and data["requester_kind"] == "other"
    assert "wa-2026-11-01-ABCDEF" not in repr(data)


def test_benefit_exchanged_is_never_null(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for event in ({}, {"action_executed": None}, EXCHANGE):
        assert isinstance(_generic(_service(tmp_path, monkeypatch), event)["benefit_exchanged"], bool)


def test_the_schema_is_closed_on_the_three_members() -> None:
    """Persist's reading of the file (2026-12-04): the kind is one of three, the id is 16 lowercase hex or null,
    the benefit is never null. The egress filter drops anything else rather than ship it."""
    good = {"requester_kind": "other", "requester_id": "0123456789abcdef", "benefit_exchanged": True}
    assert dict(enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, good).data) == good
    for bad in (
        {"requester_kind": "stranger"},
        {"requester_kind": None},
        {"requester_id": "wa-2026-11-01-ABCDEF"},
        {"requester_id": "0123456789ABCDEF"},
        {"requester_id": "0123"},
        {"benefit_exchanged": None},
    ):
        result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, bad)
        assert result.violations and not set(bad) & set(result.data), bad
    assert enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, {"requester_id": None}).data == {"requester_id": None}
