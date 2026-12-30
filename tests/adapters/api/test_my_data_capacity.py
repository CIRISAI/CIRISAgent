"""Unit pins for the occurrence-capacity terms (the 2.9.6 erroneous-1.0 fix).

These cover the pure helpers `_compute_local_capacity` composes — the
formula J = μ · k_eff · λ · σ · τ (Accord 1.3 form) and the trust-edge
probes that drive τ. End-to-end behavior is exercised by the QA runner;
these pin the arithmetic and the trust semantics at the unit level:

  * no health surface = missing EVIDENCE (None), never healthy-by-default
    — the pre-2.9.6 default-True is what minted the erroneous 1.0s;
  * correlation enters THROUGH k_eff (A2: no separate (1−ρ̄) factor);
  * the interim self-authored community grant (sentinel counterparty) is
    NOT a trust edge — τ stays at TAU_ISOLATED;
  * J < 1.0 by construction (τ ≤ TAU_ATTESTED < 1).
"""

from __future__ import annotations

import json
from typing import Any, Optional
from unittest.mock import MagicMock, patch

import pytest

from ciris_engine.logic.adapters.api.routes.my_data import (
    TAU_ATTESTED,
    TAU_ISOLATED,
    _k_eff_terms,
    _lambda_from_wise_authority,
    _occurrence_trust_edge,
    _probe_service_health,
    _reachable_peer_edge,
)

# ---------------------------------------------------------------------------
# _probe_service_health — evidence semantics
# ---------------------------------------------------------------------------


class _HealthyByMethod:
    def is_healthy(self) -> bool:
        return True


class _UnhealthyByMethod:
    def is_healthy(self) -> bool:
        return False


class _HealthyByAsyncMethod:
    async def is_healthy(self) -> bool:
        return True


class _HealthyByAttr:
    healthy = True


class _NoSurface:
    """No is_healthy / healthy at all — unmeasurable, NOT healthy."""


class _RaisingProbe:
    def is_healthy(self) -> bool:
        raise RuntimeError("probe blew up")


@pytest.mark.asyncio
async def test_probe_sync_method() -> None:
    assert await _probe_service_health(_HealthyByMethod()) is True
    assert await _probe_service_health(_UnhealthyByMethod()) is False


@pytest.mark.asyncio
async def test_probe_async_method() -> None:
    assert await _probe_service_health(_HealthyByAsyncMethod()) is True


@pytest.mark.asyncio
async def test_probe_attr_fallback() -> None:
    assert await _probe_service_health(_HealthyByAttr()) is True


@pytest.mark.asyncio
async def test_no_health_surface_is_unmeasurable_not_healthy() -> None:
    """The erroneous-1.0 root cause: this must be None, never True."""
    assert await _probe_service_health(_NoSurface()) is None


@pytest.mark.asyncio
async def test_raising_probe_is_evidence_of_unhealth() -> None:
    assert await _probe_service_health(_RaisingProbe()) is False


# ---------------------------------------------------------------------------
# _k_eff_terms — A2 form: correlation enters through k_eff
# ---------------------------------------------------------------------------


def test_k_eff_all_healthy() -> None:
    k_raw, rho_c, k_eff = _k_eff_terms(healthy=10, measurable=10)
    assert (k_raw, rho_c, k_eff) == (1.0, 1.0, 1.0)


def test_k_eff_single_failure_is_operational_variance() -> None:
    """One failure: ρ ≈ 0, k_eff = k_raw — no correlation discount."""
    k_raw, rho_c, k_eff = _k_eff_terms(healthy=9, measurable=10)
    assert k_raw == pytest.approx(0.9)
    assert rho_c == pytest.approx(1.0)
    assert k_eff == pytest.approx(0.9)


def test_k_eff_mass_failure_is_correlated_stress() -> None:
    """All failing simultaneously: ρ → 1, k_eff collapses."""
    k_raw, rho_c, k_eff = _k_eff_terms(healthy=0, measurable=10)
    assert k_raw == 0.0
    assert rho_c == pytest.approx(0.0)
    assert k_eff == 0.0


def test_k_eff_partial_correlated_failures() -> None:
    k_raw, rho_c, k_eff = _k_eff_terms(healthy=5, measurable=10)
    assert k_raw == pytest.approx(0.5)
    # failures=5 → ρ = (5-1)/(10-1) = 4/9
    assert rho_c == pytest.approx(1.0 - 4 / 9)
    assert k_eff == pytest.approx(0.5 * (1.0 - 4 / 9))


def test_k_eff_zero_measurable() -> None:
    assert _k_eff_terms(healthy=0, measurable=0) == (0.0, 1.0, 0.0)


def test_k_eff_single_measurable_no_rho() -> None:
    k_raw, rho_c, k_eff = _k_eff_terms(healthy=0, measurable=1)
    assert rho_c == 1.0
    assert k_eff == 0.0


# ---------------------------------------------------------------------------
# _lambda_from_wise_authority
# ---------------------------------------------------------------------------


class _WiseAuthorityService:
    service_name = "wise_authority"


class _OtherService:
    service_name = "telemetry"


def test_lambda_one_when_wa_healthy() -> None:
    services = [_OtherService(), _WiseAuthorityService()]
    assert _lambda_from_wise_authority(services, [True, True]) == 1.0


def test_lambda_degraded_when_wa_unhealthy() -> None:
    services = [_OtherService(), _WiseAuthorityService()]
    assert _lambda_from_wise_authority(services, [True, False]) == 0.7


def test_lambda_degraded_when_wa_absent() -> None:
    assert _lambda_from_wise_authority([_OtherService()], [True]) == 0.7


def test_lambda_matches_class_name() -> None:
    wa = MagicMock()
    type(wa).__name__ = "WiseAuthorityService"
    wa.service_name = ""
    assert _lambda_from_wise_authority([wa], [True]) == 1.0


# ---------------------------------------------------------------------------
# trust edge — τ semantics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "peers, reachable",
    [([{"peer": "p1"}], True), ([], False), (None, False)],
)
def test_reachable_peer_edge_reads_the_nodes_peer_list(monkeypatch: pytest.MonkeyPatch, peers, reachable) -> None:
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    monkeypatch.setattr(ciris_server, "list_peers", lambda: peers, raising=False)
    assert _reachable_peer_edge() is reachable


def test_reachable_peer_edge_survives_a_failing_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    def boom():  # type: ignore[no-untyped-def]
        raise RuntimeError("no engine")

    monkeypatch.setattr(ciris_server, "list_peers", boom, raising=False)
    assert _reachable_peer_edge() is False


@pytest.mark.parametrize("reachable, edge", [(True, (True, "peer")), (False, (False, "none"))])
def test_occurrence_trust_edge_is_a_reachable_peer(reachable: bool, edge: tuple[bool, str]) -> None:
    with patch("ciris_engine.logic.adapters.api.routes.my_data._reachable_peer_edge", return_value=reachable):
        assert _occurrence_trust_edge(MagicMock()) == edge


# ---------------------------------------------------------------------------
# J < 1.0 by construction
# ---------------------------------------------------------------------------


def test_tau_caps_keep_j_below_one() -> None:
    """Even a perfect occurrence (μ=k_eff=λ=σ=1) lands below 1.0 — a
    self-graded perfect score is definitionally a measurement error."""
    assert TAU_ATTESTED < 1.0
    assert TAU_ISOLATED < TAU_ATTESTED
    j_perfect = 1.0 * 1.0 * 1.0 * 1.0 * TAU_ATTESTED
    assert j_perfect < 1.0
