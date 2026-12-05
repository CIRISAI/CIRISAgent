"""Emergency shutdown: works only with a valid composite signature from the seated WA (Eric, 2026-11-08).

Since agent 3.0 the command carries ONE signature (ML-DSA-65-Ed25519) made in the client with the person's
composite key under the domain ``ciris.emergency_shutdown.v1`` (Eric, 2026-12-04). The substrate verifies it under
the signer's held key record. Accord holders (A1/B1/C1) are refused: their emergency act is the accord halt.
"""

import asyncio
import base64
from datetime import datetime, timedelta, timezone

import pytest

from ciris_engine.logic.adapters.api.routes import emergency
from ciris_engine.schemas.services.shutdown import WASignedCommand
from tests.fixtures.composite_engine import CompositeEngine

OWNER = "owner-fedid-1"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
DOMAIN = "ciris.emergency_shutdown.v1"


def _engine(*held: str, owner: str | None = OWNER, identity_type: str = "user") -> CompositeEngine:
    engine = CompositeEngine("node-key")
    for identity in held:
        engine.hold(identity, identity_type=identity_type)
    if owner is not None:
        engine.bind_owner("node-key", owner)
    return engine


def _signed(engine: CompositeEngine, signer: str = OWNER, issued: datetime = NOW, domain: str = DOMAIN, **over):
    """What the person's client sends: the composite over the JCS of every field but ``signature``."""
    cmd = WASignedCommand(
        command_id="c1", command_type="SHUTDOWN_NOW", signer_key_id=signer, issued_at=issued, reason="test", signature=""
    )
    signature = engine.sign_as(signer, domain, emergency.canonical_command_bytes(cmd))
    return cmd.model_copy(update={"signature": base64.b64encode(signature).decode(), **over})


def test_the_command_carries_one_signature_field() -> None:
    assert "signature_pqc" not in WASignedCommand.model_fields
    cmd = WASignedCommand(
        command_id="c1", command_type="SHUTDOWN_NOW", signer_key_id=OWNER, issued_at=NOW, reason="r", signature="x"
    )
    assert b'"signature"' not in emergency.canonical_command_bytes(cmd)


def test_the_seated_wa_with_a_valid_signature_is_accepted() -> None:
    engine = _engine(OWNER)
    emergency.verify_command(engine, _signed(engine), now=NOW)
    assert [(d, who) for d, _, who in engine.verify_calls] == [(DOMAIN, OWNER)]


def test_a_lone_ed25519_signature_is_refused() -> None:
    engine = _engine(OWNER)
    cmd = _signed(engine, signature=base64.b64encode(b"\x01" * 64).decode())
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, cmd, now=NOW)


def test_a_changed_reason_is_refused() -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, _signed(engine, reason="other"), now=NOW)


@pytest.mark.parametrize("other", ["ciris.agent.system_task.v1", "ciris.agent.deferral_resolution.v1"])
def test_the_persons_signature_under_another_domain_is_refused(other: str) -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="Invalid signature"):
        emergency.verify_command(engine, _signed(engine, domain=other), now=NOW)


def test_a_signer_whose_record_this_node_does_not_hold_is_refused() -> None:
    """The owner's record reaches the node by owner binding or sync; before that the command is refused."""
    engine = _engine()  # nobody held but the node itself
    with pytest.raises(emergency.EmergencyRefused, match="not in the federation directory"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


def test_a_revoked_signer_is_refused() -> None:
    engine = _engine(OWNER)
    cmd = _signed(engine)
    engine.revoke(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="not a valid signer"):
        emergency.verify_command(engine, cmd, now=NOW)


def test_a_valid_signature_from_someone_other_than_the_seated_wa_is_refused() -> None:
    engine = _engine(OWNER, "stranger")
    with pytest.raises(emergency.EmergencyRefused, match="seated Wise Authority"):
        emergency.verify_command(engine, _signed(engine, signer="stranger"), now=NOW)


def test_an_unowned_node_accepts_no_one() -> None:
    engine = _engine(OWNER, owner=None)
    with pytest.raises(emergency.EmergencyRefused, match="seated Wise Authority"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


@pytest.mark.parametrize("holder", sorted(emergency.ACCORD_HOLDER_IDENTITY_REFS))
def test_accord_holders_are_sent_to_the_halt(holder: str) -> None:
    engine = _engine(holder, owner=holder, identity_type="accord_holder")
    with pytest.raises(emergency.EmergencyRefused, match="accord halt"):
        emergency.verify_command(engine, _signed(engine, signer=holder), now=NOW)


def test_an_accord_holder_record_under_another_name_is_sent_to_the_halt() -> None:
    engine = _engine(OWNER, identity_type="accord_holder")
    with pytest.raises(emergency.EmergencyRefused, match="accord halt"):
        emergency.verify_command(engine, _signed(engine), now=NOW)


def test_a_stale_command_is_refused() -> None:
    engine = _engine(OWNER)
    with pytest.raises(emergency.EmergencyRefused, match="5-minute"):
        emergency.verify_command(engine, _signed(engine, issued=NOW - timedelta(minutes=6)), now=NOW)


def test_the_pinned_holder_references_are_refused_before_any_directory_read() -> None:
    """The three holders are pinned by identity reference; a node that holds no record for one still refuses it."""
    assert len(emergency.ACCORD_HOLDER_IDENTITY_REFS) == 3
    holder = sorted(emergency.ACCORD_HOLDER_IDENTITY_REFS)[0]
    engine = _engine(owner=holder)
    with pytest.raises(emergency.EmergencyRefused, match="accord halt"):
        emergency.verify_command(engine, _signed(engine, signer=holder), now=NOW)


def test_the_canonical_command_bytes_are_pinned() -> None:
    """The signer is the server's compose route, so these bytes must not drift. First vector computed
    independently by the coordinator (2026-12-04); the second was computed on this branch."""
    import hashlib

    ref = "urn:ietf:params:oauth:ckt:sha-256:" + "A" * 43
    issued = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    bare = WASignedCommand(
        command_id="cmd-0001", command_type="SHUTDOWN_NOW", signer_key_id=ref, issued_at=issued, reason="test", signature="x"
    )
    assert emergency.canonical_command_bytes(bare) == (
        b'{"command_id":"cmd-0001","command_type":"SHUTDOWN_NOW","expires_at":null,"issued_at":"2026-12-04T12:00:00Z",'
        b'"reason":"test","signer_key_id":"' + ref.encode() + b'","target_agent_id":null}'
    )
    assert hashlib.sha256(emergency.canonical_command_bytes(bare)).hexdigest() == (
        "7cf307a688ef3f1233ba0ced3065342d02e3c77f9432b557f5020946a03daaa5"
    )
    full = bare.model_copy(update={"expires_at": issued + timedelta(minutes=5), "target_agent_id": "datum"})
    assert emergency.canonical_command_bytes(full) == (
        b'{"command_id":"cmd-0001","command_type":"SHUTDOWN_NOW","expires_at":"2026-12-04T12:05:00Z",'
        b'"issued_at":"2026-12-04T12:00:00Z","reason":"test","signer_key_id":"' + ref.encode() + b'","target_agent_id":"datum"}'
    )
    # The signature is not among the signed bytes.
    assert emergency.canonical_command_bytes(bare.model_copy(update={"signature": "y"})) == emergency.canonical_command_bytes(bare)


# ------------------------------------------------------------------- stable refusal ids (for the client's card)

from ciris_engine.schemas.services.shutdown import EmergencyRefusalId as Rid  # noqa: E402


def _refusal(engine: CompositeEngine, cmd: WASignedCommand) -> emergency.EmergencyRefused:
    with pytest.raises(emergency.EmergencyRefused) as exc:
        emergency.verify_command(engine, cmd, now=NOW)
    return exc.value


def test_each_refusal_of_a_command_has_its_id_and_status() -> None:
    engine = _engine(OWNER, "stranger")
    cases = [
        (Rid.COMMAND_STALE, 403, _signed(engine, issued=NOW - timedelta(minutes=6))),
        (Rid.COMMAND_FROM_FUTURE, 403, _signed(engine, issued=NOW + timedelta(minutes=10))),
        (Rid.COMMAND_EXPIRED, 403, _signed(engine, expires_at=NOW - timedelta(seconds=1))),
        (Rid.BAD_SIGNATURE, 403, _signed(engine, reason="other")),
        (Rid.BAD_SIGNATURE, 403, _signed(engine, signature=base64.b64encode(b"\x01" * 64).decode())),
        (Rid.BAD_SIGNATURE, 403, _signed(engine, signature="not base64!")),
        (Rid.BAD_SIGNATURE, 403, _signed(engine, signature="")),
        (Rid.SIGNER_NOT_OWNER, 403, _signed(engine, signer="stranger")),
        (Rid.SIGNER_RECORD_NOT_HELD, 403, _signed(engine, signer="nobody-held")),
    ]
    for reason_id, status, cmd in cases:
        refused = _refusal(engine, cmd)
        assert (refused.reason_id, refused.status) == (reason_id, status), cmd
    bad_type = _signed(engine).model_construct(**{**_signed(engine).model_dump(), "command_type": "FREEZE"})
    refused = _refusal(engine, bad_type)
    assert (refused.reason_id, refused.status) == (Rid.INVALID_COMMAND_TYPE, 400)
    holder = sorted(emergency.ACCORD_HOLDER_IDENTITY_REFS)[0]
    assert _refusal(engine, _signed(engine, signer=holder)).reason_id == Rid.ACCORD_HOLDER_USES_HALT
    revoked = _signed(engine)
    engine.revoke(OWNER)
    assert _refusal(engine, revoked).reason_id == Rid.SIGNER_NOT_VALID


@pytest.mark.parametrize(
    "error, reason_id",
    [
        (ValueError("verify_unknown_key: no live record"), Rid.SIGNER_RECORD_NOT_HELD),
        (ValueError("verify_signer_waiting: not yet in force"), Rid.SIGNER_RECORD_NOT_HELD),
        (ValueError("verify_signer_revoked: x"), Rid.SIGNER_NOT_VALID),
        (ValueError("verify_signer_not_covered: x"), Rid.SIGNER_NOT_VALID),
        (ValueError("verify_not_identity_ref: A1"), Rid.SIGNER_NOT_VALID),
        (ValueError("verify_composite_invalid: x"), Rid.BAD_SIGNATURE),
        (ValueError("verify_component_signature: 64 bytes"), Rid.BAD_SIGNATURE),
        (ValueError("verify_something_new: x"), Rid.BAD_SIGNATURE),
        (ValueError("no token here"), Rid.BAD_SIGNATURE),
        (RuntimeError("verify_unknown_key: a token on another error type decides nothing"), Rid.BAD_SIGNATURE),
    ],
)
def test_persists_leading_token_picks_the_id(error: Exception, reason_id: Rid) -> None:
    assert emergency.refusal_for_verify_error(error) == reason_id
    engine = _engine(OWNER)
    cmd = _signed(engine)

    def refuse(**kwargs: object) -> str:
        raise error

    engine.verify_composite_via_directory = refuse  # type: ignore[method-assign]
    assert _refusal(engine, cmd).reason_id == reason_id


def test_every_id_has_one_fixed_sentence_and_the_body_carries_nothing_else() -> None:
    assert set(emergency._REFUSALS) == set(Rid), "every id has a status and a sentence"
    for reason_id in Rid:
        http = emergency.EmergencyRefused(reason_id).http()
        assert http.detail == {"reason_id": reason_id.value, "message": emergency._REFUSALS[reason_id][1]}
        assert http.status_code == emergency._REFUSALS[reason_id][0]
    engine = _engine(OWNER)
    secret = _signed(engine, reason="the launch code is 0000")
    body = str(_refusal(engine, secret).http().detail)
    assert "0000" not in body and OWNER not in body and "verify_" not in body


def _request(shutdown_service: object) -> object:
    from types import SimpleNamespace

    runtime = SimpleNamespace(shutdown_service=shutdown_service) if shutdown_service is not None else None
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=runtime)))


def _live_command(engine: CompositeEngine) -> WASignedCommand:
    return _signed(engine, issued=datetime.now(timezone.utc))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> CompositeEngine:
    from ciris_engine.logic.persistence.models import graph

    engine = _engine(OWNER)
    monkeypatch.setattr(graph, "get_persist_engine", lambda: engine)
    return engine


def _armable() -> object:
    """A shutdown service the route can arm: it records the calls and stops nothing."""
    from unittest.mock import MagicMock

    service = MagicMock()
    service.arm_emergency_stop.return_value = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    return service


async def _call(cmd: WASignedCommand, service: object) -> tuple:
    from fastapi import BackgroundTasks

    background = BackgroundTasks()
    response = await emergency.emergency_shutdown(cmd, _request(service), background)  # type: ignore[arg-type]
    return response, background


@pytest.mark.asyncio
async def test_the_200_reports_only_what_the_route_observed(wired: CompositeEngine) -> None:
    service = _armable()
    response, background = await _call(_live_command(wired), service)
    status = response.data
    assert status.command_verified is True
    assert status.shutdown_initiated == service.arm_emergency_stop.return_value  # type: ignore[attr-defined]
    assert status.services_stopped == [] and status.data_persisted is False and status.final_message_sent is False
    assert status.shutdown_completed is None and status.exit_code is None


@pytest.mark.asyncio
async def test_the_route_arms_the_stop_and_starts_it_only_from_the_after_response_task(wired: CompositeEngine) -> None:
    service = _armable()
    _, background = await _call(_live_command(wired), service)
    service.arm_emergency_stop.assert_called_once()  # type: ignore[attr-defined]
    service.release_emergency_stop.assert_not_called()  # type: ignore[attr-defined]
    service.emergency_shutdown.assert_not_called()  # type: ignore[attr-defined]
    await background()  # what Starlette runs once the response has been sent
    service.release_emergency_stop.assert_called_once()  # type: ignore[attr-defined]


@pytest.fixture
def real_service(monkeypatch: pytest.MonkeyPatch, tmp_path: object):  # type: ignore[no-untyped-def]
    """A real ShutdownService in an unowned process with a scratch home; nothing of it outlives the test."""
    from ciris_engine.logic.services.lifecycle.shutdown import ShutdownService
    from ciris_engine.logic.utils import emergency_stop, path_resolution, shutdown_manager

    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    monkeypatch.setattr(path_resolution, "is_managed", lambda: False)
    monkeypatch.setattr(emergency_stop, "_process_owned", False)
    shutdown_manager.reset_global_shutdown_service()
    service = ShutdownService()
    yield service
    if service._emergency_watchdog is not None:
        service._emergency_watchdog.cancel()
    shutdown_manager.reset_global_shutdown_service()


def _app(service: object, events: list) -> object:
    """The real route in a FastAPI app, wrapped so every body chunk that leaves is written to `events`."""
    from types import SimpleNamespace

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(emergency.router)
    app.state.runtime = SimpleNamespace(shutdown_service=service)

    async def recording(scope: dict, receive: object, send: object) -> None:
        async def recorded_send(message: dict) -> None:
            await send(message)  # type: ignore[operator]
            if message["type"] == "http.response.start":
                events.append(("status", message["status"]))
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                events.append(("body_sent", getattr(service, "_emergency_started", None)))

        await app(scope, receive, recorded_send)

    return recording


async def _post(app: object, cmd: WASignedCommand) -> dict:
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:  # type: ignore[arg-type]
        response = await client.post("/emergency/shutdown", content=cmd.model_dump_json(), headers={"content-type": "application/json"})
    assert response.status_code == 200, response.text
    return response.json()["data"]  # type: ignore[no-any-return]


@pytest.mark.asyncio
async def test_the_200_is_sent_before_the_stop_begins(wired: CompositeEngine, real_service, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    events: list = []
    run = real_service._run_emergency_stop

    async def recorded_run() -> None:
        events.append(("stop_began", None))
        await run()

    monkeypatch.setattr(real_service, "_run_emergency_stop", recorded_run)
    body = await _post(_app(real_service, events), _live_command(wired))
    await asyncio.wait_for(real_service._emergency_task, timeout=5)

    assert body["command_verified"] is True and body["shutdown_initiated"] is not None
    # Status, then the whole body with the stop armed but NOT started, and only then the stop.
    assert events == [("status", 200), ("body_sent", False), ("stop_began", None)]
    assert real_service.is_force_shutdown() is True


@pytest.mark.asyncio
async def test_a_repeat_command_gets_the_same_200_and_one_stop(wired: CompositeEngine, real_service, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    events: list = []
    runs = []
    run = real_service._run_emergency_stop

    async def counted_run() -> None:
        runs.append(1)
        await run()

    monkeypatch.setattr(real_service, "_run_emergency_stop", counted_run)
    app = _app(real_service, events)
    first = await _post(app, _live_command(wired))
    second = await _post(app, _live_command(wired))
    await asyncio.wait_for(real_service._emergency_task, timeout=5)
    assert second["command_verified"] is True and second["shutdown_initiated"] == first["shutdown_initiated"]
    assert runs == [1] and real_service._shutdown_emergency_total == 1


@pytest.mark.asyncio
async def test_route_refusals_carry_the_id_in_the_error_body(wired: CompositeEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from ciris_engine.logic.persistence.models import graph

    async def refused(cmd: WASignedCommand, service: object) -> HTTPException:
        with pytest.raises(HTTPException) as exc:
            await _call(cmd, service)
        return exc.value

    good = _live_command(wired)
    stale = await refused(_signed(wired, issued=datetime.now(timezone.utc) - timedelta(minutes=6)), AsyncMock())
    assert stale.status_code == 403 and stale.detail["reason_id"] == "emergency.command_stale"
    no_service = await refused(good, None)
    assert no_service.status_code == 503 and no_service.detail["reason_id"] == "emergency.shutdown_service_unavailable"
    failing = _armable()
    failing.arm_emergency_stop.side_effect = RuntimeError("handler exploded with a secret")  # type: ignore[attr-defined]
    failed = await refused(good, failing)
    assert failed.status_code == 500 and failed.detail == {
        "reason_id": "emergency.shutdown_failed", "message": "Emergency shutdown failed",
    }
    monkeypatch.setattr(graph, "get_persist_engine", lambda: None)
    no_engine = await refused(good, AsyncMock())
    assert no_engine.status_code == 503 and no_engine.detail["reason_id"] == "emergency.engine_unavailable"
