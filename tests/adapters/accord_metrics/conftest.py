"""Fixtures for accord_metrics adapter tests.

2.9.7 (second-signer removal): the instance-hash / key-id derivations read
the persist Engine's local signer via get_persist_engine(). Tests run
without a wired engine, so the service exercises the fallback agent_id
hashing path; no signing mock is needed. (Trace SIGNING moved to the
lens-core substrate in the 2.9.6 fold — CIRISAgent#866.)
"""


import pytest


@pytest.fixture(autouse=True)
def _substrate_can_scrub(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let these tests get the trace level they ask for.

    2.9.18 made the service downgrade `full_traces` -> `detailed` when the
    substrate has no reachable egress scrubber, because persist v32.1.0 rejects
    unscrubbed full-detail batches outright and NOTHING persists
    (CIRISServer#418). CI has no scrubbable substrate, so every test here that
    constructs a full_traces service silently got `detailed` instead — which is
    how a correct guard broke `test_full_traces_adds_prompt_and_response` with
    `KeyError: 'prompt'`.

    These suites are about level RESOLUTION and EXTRACTION, not about substrate
    capability, so they get a substrate that can scrub and keep testing what
    they were written to test. The capability behaviour itself is covered
    explicitly by tests/ciris_adapters/ciris_accord_metrics/
    test_full_traces_downgrade.py — asserted there rather than assumed here.
    """
    import ciris_adapters.ciris_accord_metrics.services as svc

    monkeypatch.setattr(svc, "substrate_can_scrub", lambda: True, raising=True)


@pytest.fixture(autouse=True)
def node_row_follows_process_config(request, monkeypatch):
    """Stands for the node having written ``traces.capture`` from this process's configuration.

    Capture is on only where a traces.capture row says so (CC, 2026-12-04); a harness sets CIRIS_TRACES_CAPTURE and
    the node writes the row at its start. These tests build the service with no node, so a service configured with
    ``consent_given`` reads the switch as on here, exactly as it would behind such a node. A test of the rule
    itself opts out with ``@pytest.mark.real_capture_rule``.
    """
    if request.node.get_closest_marker("real_capture_rule"):
        return
    from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService
    from ciris_engine.logic.services.governance.consent import trace_sharing
    from ciris_engine.schemas.consent.trace_sharing import CaptureSwitch

    real = AccordMetricsService._capture_armed

    def _armed(self):
        if trace_sharing.capture_switch() is CaptureSwitch.UNSET and getattr(self, "_process_consent", False):
            return True, "node config traces.capture=on (test: the node wrote it from this process's configuration)"
        return real(self)

    monkeypatch.setattr(AccordMetricsService, "_capture_armed", _armed)
