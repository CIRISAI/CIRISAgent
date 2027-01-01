"""The check of our own files waits three seconds for the network at the start, and as long as the library allows later.

It takes effect with CIRISVerify 27.3.0. An older one drops the member from the request (its `FullAttestationRequest`
refuses no member it doesn't know) and keeps its own ten seconds.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from ciris_adapters.ciris_verify.ffi_bindings.client import CIRISVerify
from ciris_engine.logic.services.infrastructure.authentication.attestation import verifier_runner
from ciris_engine.logic.services.infrastructure.authentication.service import AuthenticationService

#: The real start and refresh: tests/conftest.py has stand-ins for them otherwise.
pytestmark = pytest.mark.real_attestation


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """What the library is asked, with everything from the service to the C call as it is."""
    seen: List[Dict[str, Any]] = []
    answer = ctypes.create_string_buffer(b'{"valid": true, "level": 1}')

    def run(_handle: Any, request: bytes, size: int, data: Any, length: Any) -> int:
        seen.append(json.loads(request[:size]))
        data._obj.value, length._obj.value = ctypes.addressof(answer), len(answer.value)
        return 0

    library = CIRISVerify.__new__(CIRISVerify)
    library.__dict__.update(
        _lib=SimpleNamespace(ciris_verify_run_attestation=run, ciris_verify_free=lambda _: None), _handle=None
    )
    monkeypatch.setattr(CIRISVerify, "has_run_attestation_support", property(lambda _: True))
    monkeypatch.setattr(CIRISVerify, "__del__", lambda _: None, raising=False)
    for name, value in {
        "is_mobile": False,
        "get_default_agent_version": "3.1.5",
        "run_tree_verify": None,
        "get_agent_root": "/app",
        "get_ed25519_fingerprint": "fp",
        "_check_audit_trail": None,
    }.items():
        monkeypatch.setattr(verifier_runner, name, lambda *_a, value=value, **_k: value)
    monkeypatch.setattr(AuthenticationService, "get_verifier", lambda _self: library)
    return seen


def _service() -> AuthenticationService:
    service = AuthenticationService.__new__(AuthenticationService)
    service.__dict__.update(
        _attestation_cache=None,
        _last_known_attestation=None,
        _baseline_attestation=None,
        _attestation_in_progress=False,
        _attestation_lock=asyncio.Lock(),
        _attestation_cache_ttl=60,
        _time_service=None,
        _started=True,
        _attestation_refresh_interval=0.01,
    )
    return service


@pytest.mark.asyncio
async def test_the_start_is_in_a_hurry_and_the_refresh_is_not(
    asked: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service()
    await service.run_startup_attestation()
    assert [request.get("network_timeout_ms") for request in asked] == [3000]
    assert service._attestation_cache is not None

    def once(*_args: Any) -> None:
        service._started = False

    monkeypatch.setattr(service, "_check_integrity_degradation", Mock(side_effect=once), raising=False)
    await asyncio.wait_for(service._attestation_refresh_loop(), 20)
    assert len(asked) == 2 and "network_timeout_ms" not in asked[1]
