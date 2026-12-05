"""Trace-sharing consent on ciris-server 0.6: the agent authors nothing.

Sharing traces is the owner's grant, signed by the owner on the node. The agent
records the opt-in locally (capture on) and reads the owner's stance. These tests
hold that line: the stance read, what counts as sharing, and that no opt-in path
calls a function that authors a grant.
"""

from __future__ import annotations

import ast
import pathlib
import sys
import types
from typing import Any, Callable, List

import pytest

from ciris_engine.logic.services.governance.consent import attestation, trace_sharing
from ciris_engine.schemas.consent.trace_sharing import CapacityAnalysisStance, TraceConsentSource, TraceSharingConsent

REPO = pathlib.Path(__file__).resolve().parents[6]

#: Every file that records or reports a trace opt-in.
OPT_IN_SITES = [
    "ciris_engine/logic/adapters/api/routes/setup/complete.py",
    "ciris_engine/logic/adapters/api/routes/my_data.py",
    "ciris_engine/logic/runtime/node_fold.py",
    "ciris_engine/logic/runtime/edge_runtime.py",
    "ciris_engine/logic/services/governance/consent/trace_sharing.py",
    "ciris_engine/logic/services/governance/consent/attestation.py",
    "ciris_adapters/ciris_accord_metrics/adapter.py",
    "ciris_adapters/ciris_accord_metrics/services.py",
]

#: Names that author or cross a grant, or that 0.6 no longer has. None may be called.
AUTHORING_NAMES = {
    "author_federation_consent",
    "author_community_trust",
    "grant_capacity_analysis",
    "revoke_capacity_analysis",
    "analyze_consent_stance",
    "delivery_status",
    "delivery_receipt",
}


def _server(monkeypatch: pytest.MonkeyPatch, read: Callable[[], Any]) -> List[str]:
    """A ciris_server stand-in whose only function is the stance read."""
    calls: List[str] = []
    fake = types.ModuleType("ciris_server")

    def capacity_analysis_consent() -> Any:
        calls.append("read")
        return read()

    fake.capacity_analysis_consent = capacity_analysis_consent  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server", fake)
    return calls


@pytest.mark.parametrize("word", ["granted", "revoked", "expired", "unspecified"])
def test_the_stance_is_the_nodes_word(monkeypatch: pytest.MonkeyPatch, word: str) -> None:
    _server(monkeypatch, lambda: word)
    assert trace_sharing.capacity_analysis_stance() is CapacityAnalysisStance(word)


def test_a_server_without_the_read_is_unreadable_not_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", types.ModuleType("ciris_server"))
    assert trace_sharing.capacity_analysis_stance() is None
    assert trace_sharing.trace_sharing_status().ships is False


def test_a_raising_read_is_unreadable_not_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> str:
        raise RuntimeError("no engine handle")

    _server(monkeypatch, boom)
    assert trace_sharing.capacity_analysis_stance() is None


@pytest.mark.parametrize("word", ["GRANTED", "yes", "", None, True])
def test_an_unknown_answer_is_unreadable_not_granted(monkeypatch: pytest.MonkeyPatch, word: Any) -> None:
    _server(monkeypatch, lambda: word)
    assert trace_sharing.capacity_analysis_stance() is None


def test_only_capture_with_the_owners_grant_shares() -> None:
    granted = CapacityAnalysisStance.GRANTED
    assert TraceSharingConsent(capture=True, stance=granted).ships is True
    assert TraceSharingConsent(capture=False, stance=granted).ships is False
    assert TraceSharingConsent(capture=None, stance=granted).ships is False
    assert TraceSharingConsent(capture=True, stance=None).ships is False
    for stance in (CapacityAnalysisStance.REVOKED, CapacityAnalysisStance.EXPIRED, CapacityAnalysisStance.UNSPECIFIED):
        assert TraceSharingConsent(capture=True, stance=stance).ships is False
    assert TraceSharingConsent().ships is False


def test_status_reports_the_record_and_the_stance(monkeypatch: pytest.MonkeyPatch) -> None:
    _server(monkeypatch, lambda: "revoked")
    monkeypatch.setattr(attestation, "community_grant_in_force", lambda: "rec-1")
    status = trace_sharing.trace_sharing_status()
    assert status.capture is True and status.stance is CapacityAnalysisStance.REVOKED and status.ships is False


def test_an_unreadable_record_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> str:
        raise RuntimeError("engine closed")

    _server(monkeypatch, lambda: "granted")
    monkeypatch.setattr(attestation, "community_grant_in_force", boom)
    status = trace_sharing.trace_sharing_status()
    assert status.capture is None and status.ships is False


def test_recording_an_opt_in_writes_the_local_record_and_only_reads_the_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one write is the local record; the one server call is the stance read."""
    calls = _server(monkeypatch, lambda: "unspecified")
    written: List[Any] = []
    monkeypatch.setattr(attestation, "emit_community_consent_grant", lambda granted_at=None: written.append(granted_at) or "rec-1")
    monkeypatch.setattr(attestation, "community_grant_in_force", lambda: "rec-1")

    result = trace_sharing.record_trace_opt_in(TraceConsentSource.SETUP_WIZARD, granted_at="2026-12-04T00:00:00Z")

    assert written == ["2026-12-04T00:00:00Z"]
    assert calls == ["read"]
    assert result.capture_grant_id == "rec-1" and result.errors == []
    assert result.status is not None and result.status.capture is True and result.status.ships is False


def test_a_failed_record_is_reported_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(granted_at: Any = None) -> str:
        raise RuntimeError("persist not ready")

    _server(monkeypatch, lambda: "granted")
    monkeypatch.setattr(attestation, "emit_community_consent_grant", boom)
    monkeypatch.setattr(attestation, "community_grant_in_force", lambda: None)
    result = trace_sharing.record_trace_opt_in(TraceConsentSource.DATA_CARD)
    assert result.capture_grant_id is None
    assert any("persist not ready" in e for e in result.errors)
    assert result.status is not None and result.status.ships is False


def test_the_local_record_is_never_crossed(monkeypatch: pytest.MonkeyPatch) -> None:
    """emit_community_consent_grant writes one local row and calls no crossing verb."""

    class Engine:
        def __init__(self) -> None:
            self.calls: List[str] = []

        def list_attestations(self, *a: Any) -> str:
            self.calls.append("list_attestations")
            return "[]"

        def attestation_upsert_local(self, payload: str) -> str:
            self.calls.append("attestation_upsert_local")
            return "rec-1"

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the opt-in record called engine.{name}")

    engine = Engine()
    monkeypatch.setattr(attestation, "_resolve_engine", lambda: engine)
    monkeypatch.setattr(attestation, "_resolve_attesting_key_id", lambda: "agent-key")
    monkeypatch.setattr(attestation, "canonical_community_key_id", lambda: "community-1")
    monkeypatch.setattr(attestation, "consent_ceg_attestations_enabled", lambda: True)
    monkeypatch.setattr(attestation, "_community_trust_rows", lambda e, k: [])

    assert attestation.emit_community_consent_grant() == "rec-1"
    assert engine.calls == ["attestation_upsert_local"]


@pytest.mark.parametrize("rel", OPT_IN_SITES)
def test_no_opt_in_path_calls_a_grant_author(rel: str) -> None:
    """Called by name or as an attribute, or fetched with getattr: none may appear."""
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name in AUTHORING_NAMES:
                found.add(name)
            if name == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                if node.args[1].value in AUTHORING_NAMES:
                    found.add(node.args[1].value)
    assert not found, f"{rel} reaches {sorted(found)}: the owner grants on the node, the agent authors nothing"


def test_the_grant_function_is_gone() -> None:
    for name in ("grant_trace_sharing", "_author_ship_grant", "recorded_analyze_stance", "_canonical_targets"):
        assert not hasattr(trace_sharing, name), name
    for name in ("_cross_grant", "_owner_authored_door", "_applied_owner_grant"):
        assert not hasattr(attestation, name), name
