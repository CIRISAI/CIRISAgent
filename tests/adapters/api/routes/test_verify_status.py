"""`GET /v1/system/verify-status` on :8080 carries the AGENT's attestation, not the node's literals.

THE BUG. The route relayed the node's answer untouched. The node runs no device attestation; its answer says
`"level_pending": false` as a literal (ciris-server 0.6.13 `src/health.rs`). The agent's own result on a real phone
is `level=1, level_pending=true`, waiting for a Play Integrity token. The app reads this route to learn whether to
ask the host for that token, was told `false`, and never asked: no log on that phone shows a Play Integrity
request, on any start since 3.0.6.

`NODE_0_6_13` below is the node's answer copied from that source, so these tests fail the way the phone did.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.adapters.api.routes import auth_proxy, verify_status
from ciris_engine.logic.runtime import node_fold
from ciris_engine.logic.services.infrastructure.authentication.service import AuthenticationService
from ciris_engine.schemas.services.attestation import AttestationResult, TrustRootSource

NODE_KEY_ID = "node-samsung-5c1f"

#: What ciris-server 0.6.13 answers on a phone (`src/health.rs`, `verify_status`). Mostly literals.
NODE_0_6_13: Dict[str, Any] = {
    "loaded": True,
    "binary_ok": True,
    "version": "0.6.13",
    "agent_version": "0.6.13",
    "role": "fabric-node",
    "hardware_type": "SOFTWARE_ONLY",
    "hardware_backed": False,
    "key_storage_mode": "software",
    "key_status": "active",
    "key_id": NODE_KEY_ID,
    "ed25519_fingerprint": "5c1f",
    "attestation_status": "verified",
    "registry_ok": True,
    "audit_ok": True,
    "binary_self_check": "ok",
    "max_level": 2,
    "level_pending": False,
    "attestation_mode": "partial",
    "platform_os": "android",
    "platform_arch": "aarch64",
    "checks": {"verify_loaded": True, "key_registered": True, "audit_chain": True, "hardware_backed": False},
    "disclaimer": "CIRISVerify provides cryptographic attestation of this node's federation identity.",
}


def phone_result(**changes: Any) -> AttestationResult:
    """The agent's result on the phone in the evidence bundle: level 1, waiting for the device check."""
    fields: Dict[str, Any] = dict(
        loaded=True,
        version="5.1.3",
        agent_version=CIRIS_VERSION,
        hardware_type="AndroidKeystore",
        key_status="local",
        attestation_status="partial",
        max_level=1,
        level_pending=True,
        attestation_mode="full",
        binary_ok=True,
        env_ok=True,
        audit_ok=False,  # the agent finds no audit DB: the chain is the node's now
        registry_ok=False,
        python_integrity_ok=True,
        python_modules_checked=1083,
        python_modules_passed=1083,
        python_hash_valid=True,
        module_integrity_ok=True,
        module_integrity_summary={"agent_only_verified": 1083},
        ed25519_fingerprint="13af67606e28a8d1",
        hardware_backed=True,
        sources=[TrustRootSource(endpoint="https://registry.example", reachable=True, verified=True)],
        sources_agreeing=1,
        details={"raw": "x" * 1000},
        cached_at=datetime(2026, 12, 13, 23, 10, 25, tzinfo=timezone.utc),
    )
    fields.update(changes)
    return AttestationResult(**fields)


class _Auth:
    """The authentication service as this route may use it: a read of the last result, nothing else."""

    def __init__(self, result: Optional[AttestationResult]) -> None:
        self.result = result
        self.reads = 0

    def get_last_attestation(self) -> Optional[AttestationResult]:
        self.reads += 1
        return self.result

    async def run_attestation(self, *args: Any, **kwargs: Any) -> AttestationResult:
        raise AssertionError("the route started an attestation; it must only read the last result")

    def get_cached_attestation(self, *args: Any, **kwargs: Any) -> Optional[AttestationResult]:
        raise AssertionError("the TTL'd read turns an old result into 'no result'; use get_last_attestation")


class _Node:
    """Stands in for the node on :4243."""

    def __init__(self) -> None:
        self.handler: Callable[[httpx.Request], httpx.Response] = lambda request: httpx.Response(
            200, json={"data": NODE_0_6_13}
        )
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def down(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("All connection attempts failed")

        self.handler = refuse


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> _Node:
    stand_in = _Node()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        verify_status.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(stand_in), **kw)
    )
    monkeypatch.setattr(verify_status, "_node_answering", None)
    monkeypatch.setenv("CIRIS_NODE_FOLD", "true")
    monkeypatch.setattr(node_fold, "_node_error", None)
    monkeypatch.setattr(node_fold, "_node_ready", True)
    return stand_in


def _app(auth: Optional[_Auth]) -> FastAPI:
    application = FastAPI()
    application.state.authentication_service = auth
    application.include_router(verify_status.router, prefix="/v1")
    return application


def _read(auth: Optional[_Auth], query: str = "") -> Dict[str, Any]:
    response = TestClient(_app(auth)).get(f"/v1/system/verify-status{query}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data"}, "the app reads body['data'] and throws on anything else"
    data: Dict[str, Any] = body["data"]
    return data


# ── the bug ─────────────────────────────────────────────────────────────────


def test_the_agents_pending_level_is_what_the_app_is_told(node: _Node) -> None:
    """The node says `level_pending: false, max_level: 2`. The agent's attestation says 1 and pending."""
    data = _read(_Auth(phone_result()))
    assert data["level_pending"] is True, "the app asks the host for Play Integrity only when this is true"
    assert data["max_level"] == 1
    assert data["attestation_status"] == "partial"
    assert data["attestation_mode"] == "full"
    assert data["agent_version"] == CIRIS_VERSION, "the node writes its own package version here"


def test_the_node_keeps_what_it_says_about_itself(node: _Node) -> None:
    data = _read(_Auth(phone_result()))
    sent = verify_status.NODE_OWNED & set(NODE_0_6_13)
    assert verify_status.NODE_OWNED - sent == {"boundary_degraded"}, "0.6.13 sends every other field it owns"
    for name in sent:
        assert data[name] == NODE_0_6_13[name], f"{name} is the node's to say"
    assert data["key_id"] == NODE_KEY_ID
    assert data["audit_ok"] is True, "the audit chain is the node's; the agent finds no audit DB and says false"
    assert data["hardware_type"] == "SOFTWARE_ONLY"
    # ...and what the agent's result has no field for passes through.
    assert data["role"] == "fabric-node"
    assert data["disclaimer"] == NODE_0_6_13["disclaimer"]


def test_the_agent_supplies_the_checks_the_node_does_not_run(node: _Node) -> None:
    data = _read(_Auth(phone_result(play_integrity_ok=True, play_integrity_verdict="MEETS_DEVICE_INTEGRITY")))
    assert data["play_integrity_ok"] is True
    assert data["play_integrity_verdict"] == "MEETS_DEVICE_INTEGRITY"
    assert data["python_integrity_ok"] is True and data["python_modules_passed"] == 1083
    assert data["module_integrity_ok"] is True
    assert data["module_integrity_summary"] == {"agent_only_verified": 1083}
    assert data["env_ok"] is True
    assert data["sources_agreeing"] == 1
    assert data["sources"] == [{"endpoint": "https://registry.example", "reachable": True, "verified": True}]
    assert data["cached_at"].startswith("2026-12-13T23:10:25")


def test_once_the_device_check_lands_the_app_is_told_it_is_settled(node: _Node) -> None:
    auth = _Auth(phone_result())
    assert _read(auth)["level_pending"] is True
    auth.result = phone_result(max_level=3, level_pending=False, play_integrity_ok=True)
    data = _read(auth)
    assert data["level_pending"] is False and data["max_level"] == 3


def test_every_agent_field_is_the_agents_unless_the_node_owns_it(node: _Node) -> None:
    """The rule, over the whole model: a field added to AttestationResult later lands on the agent's side."""
    result = phone_result()
    data = _read(_Auth(result))
    agent = result.model_dump(mode="json", exclude_none=True)
    for name, value in agent.items():
        if name in verify_status.NODE_OWNED or name == "details":
            continue
        assert data[name] == value, name
    overridden = set(NODE_0_6_13) - verify_status.NODE_OWNED - {"role", "disclaimer"}
    assert overridden == {
        "max_level",
        "level_pending",
        "attestation_status",
        "attestation_mode",
        "agent_version",
        "binary_ok",
        "binary_self_check",
    }
    for name in overridden:
        # An agent field with no value is absent (never the node's value relayed in its place).
        assert data.get(name) == agent.get(name), f"{name}: the node's value was relayed over the agent's"


def test_nothing_is_null_and_the_raw_copy_is_not_served(node: _Node) -> None:
    """The app's parser reads a JSON null as the text "null"; and `details` repeats the whole attestation."""
    data = _read(_Auth(phone_result()))
    assert None not in data.values()
    assert "details" not in data
    assert "play_integrity_verdict" not in data  # the agent has none yet


# ── the node did not answer ─────────────────────────────────────────────────


def test_with_the_node_unreachable_the_answer_is_the_agents(node: _Node) -> None:
    node.down()
    data = _read(_Auth(phone_result()))
    assert data["level_pending"] is True and data["max_level"] == 1
    assert data["loaded"] is True, "the app draws nothing from an answer that is not loaded"
    assert data["key_status"] == "local" and data["hardware_type"] == "AndroidKeystore"
    assert "role" not in data


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, json={"verify_loaded": True}),
        httpx.Response(200, json={"data": "not an object"}),
        httpx.Response(200, json=["a list"]),
    ],
    ids=["error status", "not json", "no data object", "data is not an object", "a list"],
)
def test_an_answer_the_route_cannot_use_is_the_same_as_none(node: _Node, answer: httpx.Response) -> None:
    node.handler = lambda request: answer
    data = _read(_Auth(phone_result()))
    assert data["max_level"] == 1 and data["key_status"] == "local"


def test_a_node_owned_field_the_node_did_not_send_is_filled_from_the_agent(node: _Node) -> None:
    trimmed = {k: v for k, v in NODE_0_6_13.items() if k != "version"}
    node.handler = lambda request: httpx.Response(200, json={"data": trimmed})
    assert _read(_Auth(phone_result()))["version"] == "5.1.3"


# ── whose key it is ─────────────────────────────────────


#: The agent's own key on a phone, as its log of 2026-12-28 had it
IN_THE_KEYSTORE: Dict[str, Any] = {
    "fingerprint": "13af67606e28a8d1",
    "hardware_backed": True,
    "key_storage_mode": "HW-AES-256-GCM (Android Keystore)",
}


def test_two_keys_are_told_as_two(node: _Node) -> None:
    """The page showed the node's key alone, and was read as "my key has left the Keystore"."""
    data = _read(_Auth(phone_result(key_storage_mode=IN_THE_KEYSTORE["key_storage_mode"])))
    assert data["key_owner"] == "node"
    assert (data["ed25519_fingerprint"], data["hardware_backed"], data["key_storage_mode"]) == (
        "5c1f",
        False,
        "software",
    )
    assert data["assistant_key"] == IN_THE_KEYSTORE


@pytest.mark.parametrize("missing", sorted(verify_status.KEY_FIELDS))
@pytest.mark.parametrize("how", ["left out", "null"])
def test_no_field_of_the_nodes_key_is_filled_from_the_agents(node: _Node, missing: str, how: str) -> None:
    answer = {k: v for k, v in NODE_0_6_13.items() if k != missing}
    if how == "null":  # a node without a key yet
        answer[missing] = None
    node.handler = lambda request: httpx.Response(200, json={"data": answer})
    data = _read(_Auth(phone_result(key_storage_mode="HW-AES-256-GCM (Android Keystore)")))
    assert missing not in data
    assert data["key_owner"] == "node"


def test_the_nodes_own_boundary_finding_is_passed_on_and_the_assistants_sits_beside_it(node: _Node) -> None:
    """Verify's finding that a key is in software for lack of a hardware key store (#816). Two keys, two findings."""
    node.handler = lambda request: httpx.Response(200, json={"data": {**NODE_0_6_13, "boundary_degraded": True}})
    data = _read(_Auth(phone_result(boundary_degraded=False)))
    assert data["boundary_degraded"] is True, "the top level describes the node's key"
    assert data["assistant_key"]["boundary_degraded"] is False
    assert data["key_owner"] == "node"


def test_a_node_that_says_nothing_about_the_boundary_is_not_answered_for_by_the_assistant(node: _Node) -> None:
    """0.6.13 sends no such field. The assistant's yes about its own key is not a yes about the node's."""
    data = _read(_Auth(phone_result(boundary_degraded=True)))
    assert "boundary_degraded" not in data
    assert data["assistant_key"]["boundary_degraded"] is True


def test_what_verify_did_not_say_about_the_boundary_is_not_said(node: _Node) -> None:
    """Not worked out from `hardware_backed`: a key in software is not by that alone a device without a key store."""
    data = _read(_Auth(phone_result(hardware_backed=False)))
    assert "boundary_degraded" not in data
    assert "boundary_degraded" not in data["assistant_key"]
    node.down()
    alone = _read(_Auth(phone_result(hardware_backed=False)))
    assert "boundary_degraded" not in alone and "boundary_degraded" not in alone["assistant_key"]


def test_with_the_node_unreachable_the_assistants_boundary_finding_is_the_top_level(node: _Node) -> None:
    node.down()
    data = _read(_Auth(phone_result(boundary_degraded=True)))
    assert data["key_owner"] == "assistant"
    assert data["boundary_degraded"] is True and data["assistant_key"]["boundary_degraded"] is True


def test_with_the_node_unreachable_the_top_level_is_the_assistants_and_says_so(node: _Node) -> None:
    node.down()
    data = _read(_Auth(phone_result(key_storage_mode=IN_THE_KEYSTORE["key_storage_mode"])))
    assert data["key_owner"] == "assistant"
    assert data["ed25519_fingerprint"] == IN_THE_KEYSTORE["fingerprint"]
    assert data["assistant_key"] == IN_THE_KEYSTORE


def test_an_assistant_without_a_key_names_none(node: _Node) -> None:
    for auth in (_Auth(None), _Auth(phone_result(ed25519_fingerprint=None)), None):
        assert "assistant_key" not in _read(auth)
    assert (
        "key_storage_mode" not in _read(_Auth(phone_result()))["assistant_key"]
    ), "left out when not known, never null"


# ── no result yet ───────────────────────────────────────────────────────────


def test_with_no_result_yet_the_level_is_pending_not_false(node: _Node) -> None:
    data = _read(_Auth(None))
    assert data["level_pending"] is True
    assert data["attestation_status"] == "pending"
    assert data["max_level"] == 0, "the node's 2 is not the agent's level"
    assert data["agent_version"] == CIRIS_VERSION
    assert data["loaded"] is True and data["key_id"] == NODE_KEY_ID, "the node's own fields are still the node's"
    assert "error" not in data


def test_before_the_authentication_service_exists_the_level_is_pending(node: _Node) -> None:
    assert _read(None)["level_pending"] is True


def test_with_neither_the_app_is_told_nothing_was_read(node: _Node) -> None:
    """`loaded: false` is how the app knows to draw no level and ask again."""
    node.down()
    data = _read(_Auth(None))
    assert data["loaded"] is False
    assert data["level_pending"] is True and data["attestation_status"] == "pending"
    assert data["error"] == verify_status.NOT_YET


def test_a_service_that_cannot_be_read_is_no_result_not_a_500(node: _Node) -> None:
    class _Broken(_Auth):
        def get_last_attestation(self) -> Optional[AttestationResult]:
            raise RuntimeError("mid-restart")

    assert _read(_Broken(None))["level_pending"] is True


# ── it reads, it does not run ───────────────────────────────────────────────


def test_the_route_reads_once_and_starts_nothing(node: _Node) -> None:
    auth = _Auth(phone_result())
    _read(auth, "?refresh=true")  # the app's refresh button; _Auth.run_attestation raises if called
    assert auth.reads == 1
    assert len(node.requests) == 1
    assert node.requests[0].url.path == "/v1/system/verify-status"
    assert node.requests[0].url.params["refresh"] == "true", "the node still gets what the caller asked"
    assert str(node.requests[0].url).startswith(auth_proxy.NODE_UPSTREAM)


def test_the_node_is_given_less_time_than_the_app_waits() -> None:
    """The app gives up at 30 s. A node that accepts and never answers must not outlast it."""
    timeout = verify_status._NODE_TIMEOUT
    assert max(t for t in (timeout.connect, timeout.read, timeout.write, timeout.pool) if t is not None) <= 10


def test_an_old_result_is_still_the_last_result() -> None:
    """A phone asleep overnight wakes with a result older than every TTL. It is still what the agent last found:
    answering "pending, level 0" until the next scheduled refresh would be a level the agent never measured."""
    service = AuthenticationService.__new__(AuthenticationService)
    now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    service._get_current_time = lambda: now  # type: ignore[method-assign]
    service._attestation_stale_ttl = 7200
    service._attestation_cache = None
    service._last_known_attestation = None
    assert service.get_last_attestation() is None, "nothing before the first run"

    old = phone_result(cached_at=now - timedelta(hours=9))
    service._attestation_cache = old
    service._last_known_attestation = old
    assert service.get_cached_attestation(allow_stale=True) is None, "the TTL'd read gives up on it"
    assert service.get_last_attestation() is old

    service._attestation_cache = None  # invalidated while the device check is re-run
    assert service.get_last_attestation() is old


# ── the route itself ────────────────────────────────────────────────────────


def test_exactly_one_system_path_is_claimed() -> None:
    """`/v1/system/*` is the agent's own prefix: a wildcard here would shadow telemetry and runtime control."""
    routes = [r for r in verify_status.router.routes if "/system" in getattr(r, "path", "")]
    assert [r.path for r in routes] == ["/system/verify-status"]  # type: ignore[attr-defined]
    assert set(routes[0].methods or set()) == {"GET"}  # type: ignore[attr-defined]
    assert not [r for r in auth_proxy.router.routes if "/system" in getattr(r, "path", "")]


def test_the_path_the_node_passes_on_gives_the_same_answer(node: _Node) -> None:
    """The app asks the node (:4243) since 3.0.13, and the node answers `/v1/system/verify-status` itself. It passes
    `/v1/agent/*` on, so this is where the app finds out that the device check is still wanted."""
    client = TestClient(_app(_Auth(phone_result())))
    passed_on = client.get("/v1/agent/verify-status").json()["data"]
    assert passed_on["level_pending"] is True and passed_on["max_level"] == 1
    assert passed_on == client.get("/v1/system/verify-status").json()["data"]
    assert {r.url.path for r in node.requests} == {
        "/v1/system/verify-status"
    }, "it asks the node only for the node's own"


def test_the_agent_serves_it_on_its_own_listener(node: _Node) -> None:
    """Through the real app: mounted, reachable without a session (the app sends none), and not shadowed by
    an earlier `/v1/system/...` route or swallowed by the catch-all relay to the node."""
    from ciris_engine.logic.adapters.api.app import create_app

    application = create_app()
    application.state.authentication_service = _Auth(phone_result())
    response = TestClient(application).get("/v1/system/verify-status")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["level_pending"] is True and data["max_level"] == 1
    assert data["key_id"] == NODE_KEY_ID
    assert len(node.requests) == 1, "asked the node once: the catch-all relay did not also run"


# ── what it says in the log ─────────────────────────────────────────────────


def _lines(caplog: pytest.LogCaptureFixture, level: int) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.name == verify_status.logger.name and r.levelno >= level]


def test_a_node_that_is_down_is_said_once_not_once_per_poll(node: _Node, caplog: pytest.LogCaptureFixture) -> None:
    """The app reads every 5 s while a level is pending; the relay logged an ERROR with a traceback each time."""
    node.down()
    auth = _Auth(phone_result())
    with caplog.at_level(logging.INFO):
        for _ in range(5):
            _read(auth)
    assert len(_lines(caplog, logging.WARNING)) == 1
    assert _lines(caplog, logging.ERROR) == []
    assert auth_proxy.NODE_UPSTREAM in _lines(caplog, logging.WARNING)[0]

    caplog.clear()
    node.handler = lambda request: httpx.Response(200, json={"data": NODE_0_6_13})
    with caplog.at_level(logging.INFO):
        _read(auth)
        _read(auth)
    assert len([line for line in _lines(caplog, logging.INFO) if "answering again" in line]) == 1


def test_the_boot_window_is_not_a_warning(
    node: _Node, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """:8080 serves a few seconds before the node binds :4243. The QA incidents gate counts warnings."""
    monkeypatch.setattr(node_fold, "_node_ready", False)
    node.down()
    with caplog.at_level(logging.INFO):
        _read(_Auth(None))
    assert _lines(caplog, logging.WARNING) == []


def test_the_log_never_carries_what_the_caller_sent(node: _Node, caplog: pytest.LogCaptureFixture) -> None:
    """CWE-117 (Sonar S5145 was raised on the relay twice)."""
    node.down()
    with caplog.at_level(logging.DEBUG):
        _read(_Auth(phone_result()), "?refresh=FORGED-LINE")
    assert all("FORGED-LINE" not in line for line in _lines(caplog, logging.DEBUG))


def test_the_binary_self_check_is_the_agents_so_card_and_badge_agree(node: _Node) -> None:
    """The app draws the trust card's level from the per-check fields, and the badge from `max_level`.

    On a phone (3.0.10 debug, 2026-12-14) the node answered `binary_self_check: "ok"` while the agent's own
    result said `"verified"`; the app passes Level 1 only on `"verified"`, so the card read "Level 0/5" beside a
    "1/5" badge. Every input to the level must come from the same result as `max_level`: the agent's.
    """
    node.handler = lambda request: httpx.Response(200, json={"data": {**NODE_0_6_13, "binary_self_check": "ok"}})
    data = _read(_Auth(phone_result(binary_self_check="verified", binary_ok=True)))
    assert data["binary_self_check"] == "verified"
    assert data["binary_ok"] is True
    assert data["max_level"] == 1
    assert "binary_self_check" not in verify_status.NODE_OWNED
    assert "binary_ok" not in verify_status.NODE_OWNED
