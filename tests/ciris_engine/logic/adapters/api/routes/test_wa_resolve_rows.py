"""POST /v1/wa/deferrals/{id}/resolve signs the Wise Authority's answer as a row, and fails closed (#1316)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes import wa
from ciris_engine.schemas.api.wa import ResolveDeferralRequest
from ciris_engine.schemas.services.authority.wise_authority import PendingDeferral
from ciris_engine.schemas.services.authority_core import AuthorizationDecision, DeferralResponse
from tests.fixtures.deferral_rows import FakeNode, FakeRow, install_fake_node

DEFERRAL_ID = "defer_task-1_1761134400.0"
SESSION = "sess:wa-2026-10-22-OWNER1:bWFj"


def _pending(request_id: Optional[str], status: str = "emitted", domain: Optional[str] = None) -> PendingDeferral:
    return PendingDeferral(
        deferral_id=DEFERRAL_ID,
        created_at=datetime.now(timezone.utc),
        deferred_by="ciris_agent",
        task_id="task-1",
        thought_id="thought-1",
        reason="identity change",
        context={"domain_hint": domain} if domain else {},
        request_attestation_id=request_id,
        request_row_status=status,
    )


class _Harness:
    def __init__(self, pending: PendingDeferral, authorization: str = f"Bearer {SESSION}") -> None:
        self.order: List[str] = []
        self.resolved: List[DeferralResponse] = []
        harness = self

        async def resolve(deferral_id: str, response: DeferralResponse) -> bool:
            harness.order.append("resolve_deferral")
            harness.resolved.append(response)
            return True

        async def sign(deferral_id: str, response: DeferralResponse, signed_at: str) -> DeferralResponse:
            harness.order.append("sign")
            return response.model_copy(update={"signature": "c2ln", "signed_at": signed_at})

        self.wa_service = SimpleNamespace(
            get_pending_deferrals=AsyncMock(return_value=[pending]),
            resolve_deferral=resolve,
            authorize=AsyncMock(return_value=AuthorizationDecision(allowed=True, message="ok", wa_id="wa", action="resolve_deferral")),
        )
        self.auth_service = SimpleNamespace(sign_deferral_resolution=sign)
        self.request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(wise_authority_service=self.wa_service, authentication_service=self.auth_service)
            ),
            headers={"authorization": authorization},
        )
        self.auth = SimpleNamespace(user_id="wa-2026-10-22-OWNER1")

    async def resolve(
        self, resolution: str = "approve", amendment_text: Optional[str] = None, call_fingerprint: Optional[str] = None
    ) -> Any:
        return await wa.resolve_deferral(
            self.request,  # type: ignore[arg-type]
            DEFERRAL_ID,
            ResolveDeferralRequest(
                resolution=resolution,
                guidance="$memorize x CONCEPT IDENTITY",
                amendment_text=amendment_text,
                call_fingerprint=call_fingerprint,
            ),
            self.auth,  # type: ignore[arg-type]
        )


def _node_with_request() -> FakeNode:
    node = FakeNode()
    node.rows.append(FakeRow("att-req", "deferral:request:v1", ()))
    return node


@pytest.mark.asyncio
async def test_an_approval_is_signed_by_the_resolver_before_it_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    original_emit = wa.emit_deferral_response

    async def emit(*args: Any, **kwargs: Any) -> str:
        h.order.append("emit_response")
        return await original_emit(*args, **kwargs)

    monkeypatch.setattr(wa, "emit_deferral_response", emit)

    result = await h.resolve()

    assert node.calls_to("emit_deferral_response") == [("att-req", True, SESSION, None)], "the resolver's raw sess: token"
    assert h.order == ["sign", "emit_response", "resolve_deferral"]
    response_row = node.rows[-1]
    assert response_row.attestation_type == "deferral:response:approved:v1"
    assert h.resolved[0].response_attestation_id == response_row.attestation_id
    assert h.resolved[0].signature == "c2ln", "the #944 signature is kept"
    assert result.data.response_attestation_id == response_row.attestation_id
    assert result.data.request_attestation_id == "att-req"


@pytest.mark.parametrize(
    ("exc", "status", "reason_id"),
    [
        (PermissionError("deferral.resolver_has_no_key: signed in, but not the owner"), 403, "deferral.resolver_has_no_key"),
        # 401 and not 403: the app then takes its new session and asks again by itself. An answer that crossed the app's
        # own renewal of the session was given up at 403, and never recorded (a first run on Android, 2026-12-23).
        (PermissionError("deferral.not_signed_in: answering needs the WA's own session"), 401, "deferral.not_signed_in"),
        (PermissionError("deferral.delegated: a delegated session cannot answer"), 403, "deferral.delegated"),
        (PermissionError("deferral.no_identity: the owner has no federation ID yet"), 403, "deferral.no_identity"),
        (ValueError("deferral.unknown_request: att-req is not an admitted deferral:request:v1"), 409, "deferral.unknown_request"),
        (ValueError("deferral.bad_input: bad input: request_id is empty"), 400, "deferral.bad_input"),
        (RuntimeError("deferral.store: store: get_attestation failed"), 503, "deferral.store"),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_response_row_records_no_resolution(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, status: int, reason_id: str
) -> None:
    install_fake_node(monkeypatch, FakeNode(fail={"emit_deferral_response": exc}))
    h = _Harness(_pending("att-req"))

    with pytest.raises(HTTPException) as caught:
        await h.resolve()

    assert caught.value.status_code == status
    assert caught.value.detail["error"]["details"]["reason_id"] == reason_id
    assert reason_id in caught.value.detail["error"]["message"]
    assert "resolve_deferral" not in h.order, "fail closed: the resolution is not recorded"


@pytest.mark.asyncio
async def test_a_service_token_is_never_handed_to_the_pen(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"), authorization="Bearer service:abc123")
    await h.resolve()
    assert node.calls_to("emit_deferral_response") == [("att-req", True, None, None)]


@pytest.mark.asyncio
async def test_modify_is_signed_as_not_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    await h.resolve("modify")
    assert node.calls_to("emit_deferral_response") == [("att-req", False, SESSION, None)]
    assert node.rows[-1].attestation_type == "deferral:response:rejected:v1"
    assert h.resolved[0].approved is False


@pytest.mark.asyncio
async def test_a_deferral_without_a_request_row_is_not_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """100% PQC: no answer row signed by the WA's own pen, no resolution; no delegate-only fallback."""
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending(None, status="failed"))
    with pytest.raises(HTTPException) as caught:
        await h.resolve()
    assert caught.value.status_code == 409
    # A client keys its message on the reason id, not the prose (CIRISClient WA screen).
    assert caught.value.detail["error"]["details"]["reason_id"] == "wa.no_signed_request_row"
    assert node.calls_to("emit_deferral_response") == []
    assert "resolve_deferral" not in h.order


@pytest.mark.asyncio
async def test_a_node_without_rows_does_not_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(
        monkeypatch, FakeNode(missing=("emit_deferral_request", "emit_deferral_response", "emit_identity_amendment"))
    )
    h = _Harness(_pending(None, status="unavailable"))
    with pytest.raises(HTTPException) as caught:
        await h.resolve()
    assert caught.value.status_code == 503
    assert node.calls == []
    assert "resolve_deferral" not in h.order


@pytest.mark.asyncio
async def test_jurisdiction_is_checked_before_the_wa_signs(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req", domain="financial"))
    h.wa_service.authorize = AsyncMock(
        return_value=AuthorizationDecision(allowed=False, message="no jurisdiction", wa_id="wa", action="resolve_deferral")
    )
    with pytest.raises(HTTPException) as caught:
        await h.resolve()
    assert caught.value.status_code == 403
    assert node.calls == [], "no row is signed for a resolution the caller has no jurisdiction over"


# ------------------------------------------------------------ GET /v1/wa/rows/{id}


@pytest.mark.asyncio
async def test_a_row_reads_back_by_id_identified_by_its_dimension(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    result = await wa.get_deferral_row("att-req", SimpleNamespace(user_id="x"))  # type: ignore[arg-type]
    assert result.data.dimension == "deferral:request:v1"
    assert result.data.attestation_type == "scores"
    assert result.data.room_id and result.data.room_id.startswith("chat:pair:v1:")
    assert node.calls_to("deferral_rows") == [(["att-req"],)]


@pytest.mark.asyncio
async def test_an_absent_row_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_node(monkeypatch, _node_with_request())
    with pytest.raises(HTTPException) as caught:
        await wa.get_deferral_row("att-nope", SimpleNamespace(user_id="x"))  # type: ignore[arg-type]
    assert caught.value.status_code == 404


@pytest.mark.asyncio
async def test_a_server_without_read_back_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_node(monkeypatch, FakeNode(missing=("deferral_rows",)))
    with pytest.raises(HTTPException) as caught:
        await wa.get_deferral_row("att-req", SimpleNamespace(user_id="x"))  # type: ignore[arg-type]
    assert caught.value.status_code == 503


# ============================================================================
# Exact-bytes approval (#1366 F1, Eric 2026-11-18: "WA approves exact bytes")
# ============================================================================

AMENDMENT_TEXT = "I mentor new moderators"


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_an_approved_amendment_text_is_signed_into_the_response_row(monkeypatch: pytest.MonkeyPatch) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))

    await h.resolve(amendment_text=AMENDMENT_TEXT)

    assert node.calls_to("emit_deferral_response") == [("att-req", True, SESSION, _sha(AMENDMENT_TEXT))]
    assert node.rows[-1].envelope["amendment_digest"] == _sha(AMENDMENT_TEXT), "inside the WA-signed row"
    (resolved,) = h.resolved
    assert resolved.amendment_text == AMENDMENT_TEXT
    assert resolved.amendment_sha256 == _sha(AMENDMENT_TEXT)


@pytest.mark.asyncio
async def test_the_node_signature_commits_to_the_amendment_digest() -> None:
    from ciris_engine.schemas.services.authority_core import deferral_resolution_payload

    base = DeferralResponse(approved=True, reason="ok", wa_id="wa", signature="")
    assert "amendment_sha256" not in deferral_resolution_payload("d", base, "t"), "legacy payloads unchanged"
    with_text = base.model_copy(update={"amendment_text": "x", "amendment_sha256": _sha("x")})
    assert deferral_resolution_payload("d", with_text, "t")["amendment_sha256"] == _sha("x")


@pytest.mark.parametrize("resolution", ["reject", "modify"])
@pytest.mark.asyncio
async def test_amendment_text_on_a_non_approval_is_refused(monkeypatch: pytest.MonkeyPatch, resolution: str) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    with pytest.raises(HTTPException) as refused:
        await h.resolve(resolution, amendment_text=AMENDMENT_TEXT)
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["details"]["reason_id"] == "wa.amendment_text_requires_approve"
    assert h.resolved == [] and node.calls_to("emit_deferral_response") == []


@pytest.mark.asyncio
async def test_a_node_without_exact_bytes_support_records_no_amendment_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    """< 0.5.250 cannot sign the digest: refused, never recorded with the digest silently dropped."""
    node = _node_with_request()
    node.exact_bytes = False
    install_fake_node(monkeypatch, node)
    h = _Harness(_pending("att-req"))
    with pytest.raises(HTTPException) as refused:
        await h.resolve(amendment_text=AMENDMENT_TEXT)
    assert refused.value.status_code == 503
    assert h.resolved == []
    assert node.calls_to("emit_deferral_response") == []


@pytest.mark.parametrize("bad", [" leading", "trailing ", "   "])
def test_amendment_text_must_be_the_exact_bytes(bad: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ResolveDeferralRequest(resolution="approve", guidance="g", amendment_text=bad)


@pytest.mark.parametrize("resolution", ["reject", "modify"])
@pytest.mark.asyncio
async def test_call_fingerprint_on_a_non_approval_is_refused(monkeypatch: pytest.MonkeyPatch, resolution: str) -> None:
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    with pytest.raises(HTTPException) as refused:
        await h.resolve(resolution, call_fingerprint="sha256:call")
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["details"]["reason_id"] == "wa.call_fingerprint_requires_approve"
    assert h.resolved == [] and node.calls_to("emit_deferral_response") == []


@pytest.mark.asyncio
async def test_a_resolution_names_one_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deferral is either a call approval or an identity change, never both."""
    node = install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    with pytest.raises(HTTPException) as refused:
        await h.resolve(amendment_text=AMENDMENT_TEXT, call_fingerprint="sha256:call")
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["details"]["reason_id"] == "wa.resolve_one_subject"
    assert h.resolved == [] and node.calls_to("emit_deferral_response") == []


@pytest.mark.asyncio
async def test_an_approved_call_fingerprint_is_carried_to_the_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_node(monkeypatch, _node_with_request())
    h = _Harness(_pending("att-req"))
    await h.resolve(call_fingerprint="sha256:call")
    (resolved,) = h.resolved
    assert resolved.call_fingerprint == "sha256:call" and resolved.amendment_text is None
