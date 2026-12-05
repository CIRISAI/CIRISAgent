"""The Data card's consent report on ciris-server 0.6: the local opt-in record and
the owner's stance read from the node. The boot line names whose act the grant is
and authors nothing.
"""

import logging
import sys
import types

import pytest

from ciris_engine.logic.services.governance.consent import attestation as att


def _wire(monkeypatch, stance, grant="g-1"):
    fake = types.ModuleType("ciris_server")
    if stance is not None:
        fake.capacity_analysis_consent = lambda: stance  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server", fake)
    monkeypatch.setattr(att, "community_grant_in_force", lambda: grant)


def test_aligned_when_captured_and_the_owner_granted(monkeypatch):
    _wire(monkeypatch, "granted")
    assert att.federation_consent_status() == {"capture": True, "stance": "granted", "analyze": True, "aligned": True}


@pytest.mark.parametrize("stance", ["revoked", "expired", "unspecified"])
def test_captured_and_not_granted_is_not_aligned(monkeypatch, stance):
    _wire(monkeypatch, stance)
    st = att.federation_consent_status()
    assert st == {"capture": True, "stance": stance, "analyze": False, "aligned": False}


def test_an_unreadable_stance_is_unknown_and_not_aligned(monkeypatch):
    _wire(monkeypatch, None)
    st = att.federation_consent_status()
    assert st["stance"] is None and st["analyze"] is None and st["aligned"] is False


def test_a_withdrawn_record_is_not_capture(monkeypatch):
    _wire(monkeypatch, "granted", grant=None)
    monkeypatch.setattr(att, "current_community_grant_id", lambda: "g-withdrawn")
    st = att.federation_consent_status()
    assert st["capture"] is False and st["aligned"] is False


def test_the_report_has_no_replication_or_canonical_field(monkeypatch):
    _wire(monkeypatch, "granted")
    assert set(att.federation_consent_status()) == {"capture", "stance", "analyze", "aligned"}


def test_the_boot_line_says_the_owner_grants_on_the_node(monkeypatch, caplog):
    _wire(monkeypatch, "unspecified")
    with caplog.at_level(logging.WARNING):
        att.log_federation_consent_drift("boot")
    lines = [r.getMessage() for r in caplog.records if "[CONSENT-DRY]" in r.getMessage()]
    assert lines and "unspecified" in lines[0] and "the owner grants or revokes it on the node" in lines[0]


def test_the_boot_line_is_quiet_when_the_grant_stands(monkeypatch, caplog):
    _wire(monkeypatch, "granted")
    with caplog.at_level(logging.WARNING):
        att.log_federation_consent_drift("boot")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
