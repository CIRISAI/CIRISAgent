"""The Data card's report on ciris-server 0.6: the owner's capture switch and the owner's stance, both read from
the node. The agent authors neither.
"""

import sys
import types

import pytest

from ciris_engine.logic.runtime import node_fold
from ciris_engine.logic.services.governance.consent import trace_sharing


def _wire(monkeypatch, stance, capture="true"):
    fake = types.ModuleType("ciris_server")
    if stance is not None:
        fake.capacity_analysis_consent = lambda: stance  # type: ignore[attr-defined]
    fake.config_value = lambda key: capture  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server", fake)
    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True})


def test_aligned_when_captured_and_the_owner_granted(monkeypatch):
    _wire(monkeypatch, "granted")
    assert trace_sharing.federation_consent_status() == {
        "capture": True,
        "stance": "granted",
        "analyze": True,
        "aligned": True,
    }


@pytest.mark.parametrize("stance", ["revoked", "expired", "unspecified", "single_key"])
def test_captured_and_not_granted_is_not_aligned(monkeypatch, stance):
    _wire(monkeypatch, stance)
    st = trace_sharing.federation_consent_status()
    assert st == {"capture": True, "stance": stance, "analyze": False, "aligned": False}


def test_an_unreadable_stance_is_null_not_false(monkeypatch):
    _wire(monkeypatch, None)
    st = trace_sharing.federation_consent_status()
    assert st["stance"] is None and st["analyze"] is None and st["aligned"] is False


@pytest.mark.parametrize("capture, reported", [("false", False), (None, False), ("garbage", None)])
def test_granted_and_not_captured_is_not_aligned(monkeypatch, capture, reported):
    _wire(monkeypatch, "granted", capture=capture)
    st = trace_sharing.federation_consent_status()
    assert st["capture"] is reported and st["analyze"] is True and st["aligned"] is False


def test_the_report_has_four_members(monkeypatch):
    _wire(monkeypatch, "granted")
    assert set(trace_sharing.federation_consent_status()) == {"capture", "stance", "analyze", "aligned"}
