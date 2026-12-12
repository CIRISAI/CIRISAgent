"""Trace capture and sharing on ciris-server 0.6: the agent reads both and writes neither.

Capture is the owner's switch in node configuration (``traces.capture``); sharing is the owner's grant, signed by
the owner on the node. These tests hold that line: the switch read, the stance read, what counts as sharing, and
that no path writes a consent row or calls a function that authors a grant.
"""

from __future__ import annotations

import ast
import pathlib
import sys
import types
from typing import Any, Callable, List

import pytest

from ciris_engine.logic.services.governance.consent import trace_sharing
from ciris_engine.schemas.consent.trace_sharing import CapacityAnalysisStance, CaptureSwitch, TraceSharingConsent

REPO = pathlib.Path(__file__).resolve().parents[6]

#: Every file that reads or reports trace capture or sharing.
OPT_IN_SITES = [
    "ciris_engine/logic/adapters/api/routes/setup/complete.py",
    "ciris_engine/logic/adapters/api/routes/my_data.py",
    "ciris_engine/logic/runtime/node_fold.py",
    "ciris_engine/logic/runtime/edge_runtime.py",
    "ciris_engine/logic/services/governance/consent/trace_sharing.py",
    "ciris_engine/logic/services/governance/consent/service.py",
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
    # The 0.6 engine takes no local row from the agent's key, and capture is node configuration: no consent row.
    "attestation_upsert_local",
    "attestation_insert_local",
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


def _switch(monkeypatch: pytest.MonkeyPatch, read: Any, *, node: bool = True) -> List[str]:
    """A folded node whose ciris_server answers config_value with ``read`` (a value, or a callable)."""
    from ciris_engine.logic.runtime import node_fold

    calls: List[str] = []
    fake = types.ModuleType("ciris_server")

    def config_value(key: str) -> Any:
        calls.append(key)
        return read() if callable(read) else read

    fake.config_value = config_value  # type: ignore[attr-defined]
    fake.capacity_analysis_consent = lambda: "granted"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server", fake)
    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True} if node else None)
    trace_sharing._last_logged.clear()
    return calls


@pytest.mark.parametrize(
    "text, expected",
    [
        ("true", CaptureSwitch.ON),
        ("false", CaptureSwitch.OFF),
        (" true\n", CaptureSwitch.ON),
        (None, CaptureSwitch.UNSET),
        ("True", CaptureSwitch.UNREADABLE),
        ("1", CaptureSwitch.UNREADABLE),
        ('"true"', CaptureSwitch.UNREADABLE),
        ("", CaptureSwitch.UNREADABLE),
        (True, CaptureSwitch.UNREADABLE),
        ({"value": True}, CaptureSwitch.UNREADABLE),
    ],
)
def test_the_switch_is_the_nodes_row(monkeypatch: pytest.MonkeyPatch, text: Any, expected: CaptureSwitch) -> None:
    calls = _switch(monkeypatch, text)
    assert trace_sharing.capture_switch() is expected
    assert calls == ["traces.capture"]


def test_a_raising_read_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row could not be read, or two claims stand undecided: nothing is captured."""

    def boom() -> str:
        raise RuntimeError("two claims stand undecided")

    _switch(monkeypatch, boom)
    assert trace_sharing.capture_switch() is CaptureSwitch.UNREADABLE
    assert trace_sharing.trace_sharing_status().capture is None


def test_a_server_without_config_value_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wheel older than the verb: not "off by the owner's word", and never on."""
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setitem(sys.modules, "ciris_server", types.ModuleType("ciris_server"))
    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True})
    assert trace_sharing.capture_switch() is CaptureSwitch.UNREADABLE


def test_no_node_in_this_process_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """CIRIS_NODE_FOLD=false: there is no owner configuration to consult, and the read is not attempted."""
    calls = _switch(monkeypatch, "true", node=False)
    assert trace_sharing.capture_switch() is CaptureSwitch.UNSET
    assert calls == []


def test_the_log_has_one_line_per_change_not_per_read(monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
    state = {"raise": True}

    def read() -> str:
        if state["raise"]:
            raise RuntimeError("store closed")
        return "true"

    _switch(monkeypatch, read)
    with caplog.at_level("INFO", logger=trace_sharing.logger.name):
        for _ in range(50):
            assert trace_sharing.capture_switch() is CaptureSwitch.UNREADABLE
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and "could NOT be read" in errors[0].getMessage()
        state["raise"] = False
        for _ in range(50):
            assert trace_sharing.capture_switch() is CaptureSwitch.ON
        assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1
        assert len([r for r in caplog.records if "reads on (row)" in r.getMessage()]) == 1


@pytest.mark.parametrize(
    "text, capture", [("true", True), ("false", False), (None, False), ("maybe", None)]
)
def test_status_reports_the_switch_and_the_stance(monkeypatch: pytest.MonkeyPatch, text: Any, capture: Any) -> None:
    _switch(monkeypatch, text)
    status = trace_sharing.trace_sharing_status()
    assert status.capture is capture and status.stance is CapacityAnalysisStance.GRANTED
    assert status.ships is (capture is True)


def test_the_refusal_says_whose_switch_it_is_and_where(monkeypatch: pytest.MonkeyPatch) -> None:
    _switch(monkeypatch, "false")
    refusal = trace_sharing.capture_refusal(True)
    assert refusal.model_dump(mode="json") == {
        "error": "capture_switch_is_node_config",
        "message": trace_sharing.OWNER_SWITCHES_ON_NODE,
        "config_key": "traces.capture",
        "route": "/v1/config/traces.capture",
        "requested": True,
        "switch": "off",
    }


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


def test_the_writers_are_gone() -> None:
    """Nothing in the agent records, grants or revokes capture or sharing."""
    for name in (
        "grant_trace_sharing",
        "_author_ship_grant",
        "recorded_analyze_stance",
        "_canonical_targets",
        "record_trace_opt_in",
        "revoke_trace_sharing",
    ):
        assert not hasattr(trace_sharing, name), name
    assert not (REPO / "ciris_engine/logic/services/governance/consent/attestation.py").exists()
