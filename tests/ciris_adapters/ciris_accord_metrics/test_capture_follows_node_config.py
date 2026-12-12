"""Capture follows the owner's switch at boot, and the adapter reports the service's resolved state.

On ciris-server 0.6 the agent can write no consent row (the engine refuses its local attestation writes), and CC
ruled the capture switch node configuration, written by the owner on the node. The adapter used to derive consent
from a local row at boot and migrate env consent into one; both are gone.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from ciris_adapters.ciris_accord_metrics import adapter as adapter_module
from ciris_adapters.ciris_accord_metrics.adapter import AccordMetricsAdapter
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService
from ciris_engine.logic.services.governance.consent import trace_sharing
from ciris_engine.schemas.consent.trace_sharing import CaptureSwitch


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for fam in ("ACCORD", "COVENANT"):
        for name in ("CONSENT", "CONSENT_TIMESTAMP"):
            monkeypatch.delenv(f"CIRIS_{fam}_METRICS_{name}", raising=False)


pytestmark = pytest.mark.real_capture_rule


def _switch(monkeypatch: pytest.MonkeyPatch, value: CaptureSwitch) -> Dict[str, CaptureSwitch]:
    state = {"value": value}
    monkeypatch.setattr(trace_sharing, "capture_switch", lambda: state["value"])
    return state


async def _started(monkeypatch: pytest.MonkeyPatch, config: Dict[str, Any]) -> AccordMetricsService:
    svc = AccordMetricsService(config=config)
    built: List[Any] = []

    def _build() -> Any:
        svc._lens_consent_armed = bool(svc._consent_given)
        built.append((svc._consent_given, svc._consent_timestamp))
        return MagicMock()

    monkeypatch.setattr(svc, "_build_lens_client", _build)
    monkeypatch.setattr(svc, "_process_reasoning_events", MagicMock(return_value=_noop()))
    monkeypatch.setattr(svc, "_periodic_sweep", MagicMock(return_value=_noop()))
    await svc.start()
    svc._built = built  # type: ignore[attr-defined]
    return svc


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_boot_with_the_switch_on_seals_from_the_first_thought(monkeypatch: pytest.MonkeyPatch) -> None:
    _switch(monkeypatch, CaptureSwitch.ON)
    svc = await _started(monkeypatch, {})
    try:
        consent, stamp = svc._built[0]  # type: ignore[attr-defined]
        assert consent is True and stamp is not None, "the client was built armed, with an instant"
    finally:
        await svc.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [CaptureSwitch.OFF, CaptureSwitch.UNREADABLE])
async def test_boot_with_the_switch_off_or_unreadable_arms_nothing(monkeypatch: pytest.MonkeyPatch, value: CaptureSwitch) -> None:
    """Even when the process was started with consent in its configuration."""
    _switch(monkeypatch, value)
    svc = await _started(monkeypatch, {"consent_given": True, "consent_timestamp": "2026-01-01T00:00:00Z"})
    try:
        assert svc._built[0][0] is False  # type: ignore[attr-defined]
        assert svc._consent_given is False and svc._lens_consent_armed is False
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_no_row_is_off_whatever_the_process_was_started_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """CC, 2026-12-04: capture is on only where a traces.capture row says so. Adapter config or an env var does
    not arm it in any run; a harness has the node author the row at start."""
    _switch(monkeypatch, CaptureSwitch.UNSET)
    configured = await _started(monkeypatch, {"consent_given": True, "consent_timestamp": "2026-01-01T00:00:00Z"})
    plain = await _started(monkeypatch, {})
    try:
        assert configured._built[0][0] is False  # type: ignore[attr-defined]
        assert plain._built[0][0] is False  # type: ignore[attr-defined]
    finally:
        await configured.stop()
        await plain.stop()


def test_the_adapter_reports_the_services_state_and_has_no_setter(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _switch(monkeypatch, CaptureSwitch.UNSET)
    adapter = AccordMetricsAdapter(runtime=MagicMock(agent_identity=None, agent_id="a"), context=None, adapter_config={})
    assert adapter.is_consent_given() is False
    state["value"] = CaptureSwitch.ON
    adapter.metrics_service._follow_capture_switch()
    assert adapter.is_consent_given() is True and adapter._consent_timestamp is not None
    for gone in ("update_consent", "_purge_legacy_consent_sources"):
        assert not hasattr(adapter, gone), gone
    for gone in ("set_consent", "queue_lens_deletion_on_revoke", "_derive_consent_from_ceg", "_maybe_self_heal_consent"):
        assert not hasattr(adapter.metrics_service, gone), gone
    assert not hasattr(adapter_module, "_legacy_consent_env_files")
