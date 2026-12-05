"""Fixtures for the trace adapter tests."""

import pytest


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
