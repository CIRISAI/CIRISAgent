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


def _signed(
    engine: CompositeEngine, signer: str = OWNER, issued: datetime = NOW, domain: str = DOMAIN, *,
    target: str | None = None, command_id: str = "c1", **over,
):
    """What the person's client sends: the composite over the JCS of every field but ``signature``."""
    cmd = WASignedCommand(
        command_id=command_id, command_type="SHUTDOWN_NOW", signer_key_id=signer, issued_at=issued, reason="test",
        target_agent_id=target, signature="",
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


def _live_resume(engine: CompositeEngine) -> WASignedCommand:
    return _resume(engine, issued=datetime.now(timezone.utc))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> CompositeEngine:
    from ciris_engine.logic.persistence.models import graph
    from ciris_engine.logic.utils import emergency_stop

    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))  # the stop and last-command records live here
    monkeypatch.setattr(emergency_stop, "_unrecorded_command", None)
    monkeypatch.setattr(emergency_stop, "_unrecorded_stop", None)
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
    # The owner's stop HOLDS: the record stands, and the runtime is not shut down (the resume needs a listener).
    from ciris_engine.logic.utils import emergency_stop, shutdown_manager

    record = emergency_stop.read_emergency_stop()
    assert record is not None and record.stopped_by == OWNER and record.reason == "test"
    assert real_service.is_force_shutdown() is False and shutdown_manager.is_global_shutdown_requested() is False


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
    assert runs == [1]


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


# ------------------------------------------------------------------- RESUME: the signed command that ends the stop


_THIS_AGENT = object()  # the default target: this agent's own key URN


def _resume(
    engine: CompositeEngine, signer: str = OWNER, issued: datetime = NOW, target: object = _THIS_AGENT, command_id: str = "r1"
) -> WASignedCommand:
    named = str(engine.local_derived_key_id()) if target is _THIS_AGENT else target
    cmd = WASignedCommand(
        command_id=command_id, command_type="RESUME", signer_key_id=signer, issued_at=issued, reason="back on",
        target_agent_id=named, signature="",  # type: ignore[arg-type]
    )
    signature = engine.sign_as(signer, DOMAIN, emergency.canonical_command_bytes(cmd))
    return cmd.model_copy(update={"signature": base64.b64encode(signature).decode()})


def test_the_resume_canonical_bytes_are_pinned() -> None:
    """Server composes the RESUME command, so these bytes must not drift (handed to Server 2026-12-04)."""
    import hashlib

    ref = "urn:ietf:params:oauth:ckt:sha-256:" + "A" * 43
    issued = datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)
    bare = WASignedCommand(
        command_id="resume-vector-0001", command_type="RESUME", signer_key_id=ref, issued_at=issued,
        reason="owner resumes the agent", signature="x",
    )
    assert emergency.canonical_command_bytes(bare) == (
        b'{"command_id":"resume-vector-0001","command_type":"RESUME","expires_at":null,"issued_at":"2026-12-05T00:00:00Z",'
        b'"reason":"owner resumes the agent","signer_key_id":"' + ref.encode() + b'","target_agent_id":null}'
    )
    assert hashlib.sha256(emergency.canonical_command_bytes(bare)).hexdigest() == (
        "3a0692f183913d1859a57d0038e4b8b533fed4251e0b808ec11a2ceb83cc7d83"
    )
    full = bare.model_copy(update={"expires_at": issued + timedelta(minutes=5), "target_agent_id": "datum"})
    assert hashlib.sha256(emergency.canonical_command_bytes(full)).hexdigest() == (
        "ec9cd43948b2999a7f9bd16847e58e481e9d16df389047ca6d1f7dad92fe4199"
    )


def test_a_stop_is_never_a_resume_and_a_resume_is_never_a_stop() -> None:
    from ciris_engine.schemas.services.shutdown import EmergencyCommandType

    engine = _engine(OWNER)
    emergency.verify_command(engine, _resume(engine), now=NOW, expected=EmergencyCommandType.RESUME)
    with pytest.raises(emergency.EmergencyRefused) as as_stop:
        emergency.verify_command(engine, _resume(engine), now=NOW)
    with pytest.raises(emergency.EmergencyRefused) as as_resume:
        emergency.verify_command(engine, _signed(engine), now=NOW, expected=EmergencyCommandType.RESUME)
    assert as_stop.value.reason_id.value == as_resume.value.reason_id.value == "emergency.invalid_command_type"
    # A stop's signature under a relabelled type does not verify: the type is inside the signed bytes.
    relabelled = _signed(engine).model_copy(update={"command_type": EmergencyCommandType.RESUME})
    with pytest.raises(emergency.EmergencyRefused) as forged:
        emergency.verify_command(engine, relabelled, now=NOW, expected=EmergencyCommandType.RESUME)
    assert forged.value.reason_id.value == "emergency.bad_signature"


def test_only_the_owner_resumes() -> None:
    from ciris_engine.schemas.services.shutdown import EmergencyCommandType

    engine = _engine(OWNER, "another-wa")
    with pytest.raises(emergency.EmergencyRefused) as refused:
        emergency.verify_command(engine, _resume(engine, signer="another-wa"), now=NOW, expected=EmergencyCommandType.RESUME)
    assert refused.value.reason_id.value == "emergency.signer_not_owner"
    stale = _resume(engine, issued=NOW - timedelta(minutes=6))
    with pytest.raises(emergency.EmergencyRefused) as old:
        emergency.verify_command(engine, stale, now=NOW, expected=EmergencyCommandType.RESUME)
    assert old.value.reason_id.value == "emergency.command_stale"


async def _post_resume(app: object, cmd: WASignedCommand, path: str = "/v1/emergency/resume"):  # type: ignore[no-untyped-def]
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:  # type: ignore[arg-type]
        return await client.post(path, content=cmd.model_dump_json(), headers={"content-type": "application/json"})


@pytest.mark.asyncio
async def test_stop_then_resume_through_the_routes(wired: CompositeEngine, real_service) -> None:  # type: ignore[no-untyped-def]
    """Stop holds, a non-owner and a wrong-type command do not lift it, the owner's RESUME does; both are audited."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from ciris_engine.logic.utils import emergency_stop

    audit = SimpleNamespace(log_event=AsyncMock())
    processor = SimpleNamespace(release_owner_stop=AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(emergency.router)
    app.include_router(emergency.router, prefix="/v1")
    app.state.runtime = SimpleNamespace(shutdown_service=real_service, audit_service=audit, agent_processor=processor)

    not_stopped = await _post_resume(app, _live_resume(wired))
    assert not_stopped.status_code == 409 and not_stopped.json()["detail"]["reason_id"] == "emergency.not_stopped"

    await _post(app, _live_command(wired))
    await asyncio.wait_for(real_service._emergency_task, timeout=5)
    assert emergency_stop.stop_standing() is True

    wrong_type = await _post_resume(app, _live_command(wired))
    assert wrong_type.status_code == 400 and emergency_stop.stop_standing() is True
    processor.release_owner_stop.assert_not_called()

    resumed = await _post_resume(app, _live_resume(wired))
    assert resumed.status_code == 200, resumed.text
    data = resumed.json()["data"]
    assert data["command_verified"] is True and data["processor_resumed"] is True and data["resumed_at"]
    assert "stopped_by_owner" not in [c["kind"] for c in data["conditions"]["conditions"]]
    assert isinstance(data["conditions"]["revision"], int)
    assert emergency_stop.stop_standing() is False
    processor.release_owner_stop.assert_awaited_once()
    assert [call.args[0] for call in audit.log_event.await_args_list] == [emergency_stop.AUDIT_RESUME]
    assert audit.log_event.await_args_list[0].args[1].actor == OWNER

    again = await _post_resume(app, _live_resume(wired), path="/emergency/resume")
    assert again.status_code == 409


def test_nothing_but_the_verified_resume_clears_the_record() -> None:
    """`clear_emergency_stop()` has one caller in the product: the helper the RESUME route reaches after verifying."""
    import pathlib
    import re

    root = pathlib.Path(emergency.__file__).resolve().parents[4]
    callers = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"(?<!`)clear_emergency_stop\(", text):
            line = text[: match.start()].count("\n") + 1
            if "def clear_emergency_stop" not in text.splitlines()[line - 1]:
                callers.append(f"{path.relative_to(root)}:{line}")
    assert len(callers) == 1 and callers[0].startswith("logic/adapters/api/routes/emergency.py:"), callers
    source = pathlib.Path(emergency.__file__).read_text(encoding="utf-8")
    route = source[source.index("async def emergency_resume") : source.index("def _clear_stop_on_verified_resume")]
    assert route.index("verify_command(engine, command, expected=EmergencyCommandType.RESUME)") < route.index(
        "_clear_stop_on_verified_resume()"
    )


# ------------------------------------------------------------------- the target, and the order of commands


def test_the_target_must_be_this_agent_and_a_resume_must_name_it() -> None:
    """CC ruling 2026-12-04: 'A RESUME names the one agent it restarts ... One clearing clears one agent's stop.'"""
    from ciris_engine.schemas.services.shutdown import EmergencyCommandType

    engine = _engine(OWNER)
    me = str(engine.local_derived_key_id())
    resume = EmergencyCommandType.RESUME
    emergency.verify_command(engine, _signed(engine, target=me), now=NOW)  # a stop that names this agent
    emergency.verify_command(engine, _signed(engine, target=None), now=NOW)  # a stop that names none
    emergency.verify_command(engine, _resume(engine, target=me), now=NOW, expected=resume)
    for cmd, expected in ((_signed(engine, target="urn:other-agent"), EmergencyCommandType.SHUTDOWN_NOW),
                          (_resume(engine, target="urn:other-agent"), resume)):
        with pytest.raises(emergency.EmergencyRefused) as other:
            emergency.verify_command(engine, cmd, now=NOW, expected=expected)
        assert other.value.reason_id.value == "emergency.command_wrong_target" and other.value.status == 403
    with pytest.raises(emergency.EmergencyRefused) as unnamed:
        emergency.verify_command(engine, _resume(engine, target=None), now=NOW, expected=resume)
    assert unnamed.value.reason_id.value == "emergency.resume_needs_target" and unnamed.value.status == 403
    # The target is checked after the signature: a forged command learns nothing about this agent's name.
    forged = _resume(engine, target="urn:other-agent").model_copy(update={"reason": "changed"})
    with pytest.raises(emergency.EmergencyRefused) as bad:
        emergency.verify_command(engine, forged, now=NOW, expected=resume)
    assert bad.value.reason_id.value == "emergency.bad_signature"


def _resume_app(service: object) -> object:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(emergency.router)
    app.include_router(emergency.router, prefix="/v1")
    app.state.runtime = SimpleNamespace(
        shutdown_service=service,
        audit_service=SimpleNamespace(log_event=AsyncMock()),
        agent_processor=SimpleNamespace(release_owner_stop=AsyncMock(return_value=True)),
    )
    return app


async def _post_stop_raw(app: object, cmd: WASignedCommand):  # type: ignore[no-untyped-def]
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent") as client:  # type: ignore[arg-type]
        return await client.post("/emergency/shutdown", content=cmd.model_dump_json(), headers={"content-type": "application/json"})


@pytest.mark.asyncio
async def test_a_captured_resume_does_not_lift_a_later_stop_and_a_captured_stop_does_not_undo_a_resume(
    wired: CompositeEngine, real_service
) -> None:  # type: ignore[no-untyped-def]
    from ciris_engine.logic.utils import emergency_stop

    app = _resume_app(real_service)
    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=30)
    stop1 = _signed(wired, issued=t0, command_id="s1")
    resume1 = _resume(wired, issued=t0 + timedelta(seconds=5), command_id="r1")
    stop2 = _signed(wired, issued=t0 + timedelta(seconds=10), command_id="s2")

    assert (await _post_stop_raw(app, stop1)).status_code == 200
    await asyncio.wait_for(real_service._emergency_task, timeout=5)
    assert (await _post_resume(app, resume1)).status_code == 200 and emergency_stop.stop_standing() is False

    # The captured first stop, still inside its five minutes, does not stop the agent again.
    replayed_stop = await _post_stop_raw(app, stop1)
    assert replayed_stop.status_code == 403 and replayed_stop.json()["detail"] == {
        "reason_id": "emergency.command_replayed", "message": "Command is not later than the last accepted command",
    }
    assert emergency_stop.stop_standing() is False

    assert (await _post_stop_raw(app, stop2)).status_code == 200
    await asyncio.wait_for(real_service._emergency_task, timeout=5)
    # The captured first resume does not lift the second stop.
    replayed = await _post_resume(app, resume1)
    assert replayed.status_code == 403 and replayed.json()["detail"]["reason_id"] == "emergency.command_replayed"
    assert emergency_stop.stop_standing() is True
    # The record outlives the stop record and a restart (it is a file beside it).
    assert emergency_stop.emergency_command_path().exists()
    assert emergency_stop.last_accepted_command().last_command_id == "s2"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_the_same_second_takes_a_new_id_once_and_the_same_stop_again_changes_nothing(
    wired: CompositeEngine, real_service
) -> None:  # type: ignore[no-untyped-def]
    """The composer stamps whole seconds and keeps no memory: a stop and its resume can share an ``issued_at``."""
    from ciris_engine.logic.utils import emergency_stop

    app = _resume_app(real_service)
    second = datetime.now(timezone.utc).replace(microsecond=0)
    stop = _signed(wired, issued=second, command_id="s1")
    first = await _post_stop_raw(app, stop)
    again = await _post_stop_raw(app, stop)  # the same command while its stop is armed or standing
    assert first.status_code == again.status_code == 200
    assert again.json()["data"]["shutdown_initiated"] == first.json()["data"]["shutdown_initiated"]
    await asyncio.wait_for(real_service._emergency_task, timeout=5)

    resume = _resume(wired, issued=second, command_id="r1")
    assert (await _post_resume(app, resume)).status_code == 200  # same second, an id not accepted at it
    assert (await _post_resume(app, resume)).status_code == 403  # the same id again at that second
    assert (await _post_stop_raw(app, stop)).status_code == 403  # and the stop of that second is spent too
    assert emergency_stop.stop_standing() is False
    assert emergency_stop.last_accepted_command().command_ids == ["s1", "r1"]  # type: ignore[union-attr]
    earlier = _signed(wired, issued=second - timedelta(seconds=1), command_id="s0")
    assert (await _post_stop_raw(app, earlier)).status_code == 403


@pytest.mark.asyncio
async def test_an_unreadable_last_command_record_refuses_every_command(wired: CompositeEngine, real_service) -> None:  # type: ignore[no-untyped-def]
    from ciris_engine.logic.utils import emergency_stop

    emergency_stop.emergency_command_path().write_text("{not json", encoding="utf-8")
    app = _resume_app(real_service)
    refused = await _post_stop_raw(app, _live_command(wired))
    assert refused.status_code == 403 and refused.json()["detail"]["reason_id"] == "emergency.command_replayed"
    assert emergency_stop.stop_standing() is False
    assert (await _post_resume(app, _live_resume(wired))).status_code == 403


# ------------------------------------------------------------------- the record is on disk before the answer


@pytest.mark.asyncio
async def test_the_stopped_record_is_on_disk_before_the_200_leaves(wired: CompositeEngine, real_service) -> None:  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    from fastapi import FastAPI

    from ciris_engine.logic.utils import emergency_stop

    seen: list = []
    app = FastAPI()
    app.include_router(emergency.router)
    app.state.runtime = SimpleNamespace(shutdown_service=real_service)

    async def recording(scope: dict, receive: object, send: object) -> None:
        async def recorded_send(message: dict) -> None:
            if message["type"] == "http.response.start":  # BEFORE the first byte of the answer goes out
                seen.append((emergency_stop.emergency_stop_path().exists(), real_service._emergency_started))
            await send(message)  # type: ignore[operator]

        await app(scope, receive, recorded_send)

    assert (await _post_stop_raw(recording, _live_command(wired))).status_code == 200
    assert seen == [(True, False)]  # the record is written; the stop itself has not started
    record = emergency_stop.read_emergency_stop()
    assert record is not None and record.stopped_by == OWNER
    await asyncio.wait_for(real_service._emergency_task, timeout=5)


@pytest.mark.asyncio
async def test_an_owner_stop_is_recorded_while_a_non_hold_stop_is_in_hand_and_after_one(real_service) -> None:  # type: ignore[no-untyped-def]
    """A host replacing its runtime (local-shutdown) arms a stop that leaves no record. The owner's stop that
    lands then must still be recorded, and a service that outlives that stop must take a later one."""
    from ciris_engine.logic.utils import emergency_stop

    real_service.arm_emergency_stop("host replaces its runtime", grace_seconds=60.0)
    assert emergency_stop.stop_standing() is False
    real_service.arm_emergency_stop("owner stop", hold=True, stopped_by=OWNER)
    record = emergency_stop.read_emergency_stop()
    assert record is not None and record.stopped_by == OWNER and record.reason == "owner stop"

    # The non-hold stop runs to its end; the instance is disarmed and does not swallow what comes after.
    real_service.release_emergency_stop()
    await asyncio.wait_for(real_service._emergency_task, timeout=10)
    assert real_service.emergency_stop_initiated_at() is None
    emergency_stop.clear_emergency_stop()
    held: list = []

    async def hook() -> None:
        held.append(1)

    emergency_stop.bind_hold_hook(hook)
    try:
        real_service.arm_emergency_stop("a later owner stop", hold=True, stopped_by=OWNER, grace_seconds=0.0)
        await asyncio.sleep(0)
        real_service.release_emergency_stop()
        await asyncio.wait_for(real_service._emergency_task, timeout=5)
        assert held == [1] and emergency_stop.read_emergency_stop().reason == "a later owner stop"  # type: ignore[union-attr]
    finally:
        emergency_stop._hold_hooks[:] = [h for h in emergency_stop._hold_hooks if h is not hook]
        emergency_stop.clear_emergency_stop()


# ------------------------------------------------------------------- a device the owner added (CIRISAgent#1571)

from ciris_engine.schemas.services.shutdown import EmergencyCommandType  # noqa: E402

DEVICE = "owner-device-2"


def _the_server_knows_the_owners_list(monkeypatch: pytest.MonkeyPatch, *live: str, readable: bool = True) -> None:
    """What ``ciris_server.owner_key`` answers from the release after 0.7.13 on."""
    import ciris_server

    def owner_key(identity_ref: str) -> dict:
        if not readable:
            raise RuntimeError("the owner's list could not be read")
        return {"owner": OWNER, "live": identity_ref in live}

    monkeypatch.setattr(ciris_server, "owner_key", owner_key, raising=False)


def test_a_device_the_owner_added_stops_and_resumes_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(OWNER, DEVICE)
    _the_server_knows_the_owners_list(monkeypatch, OWNER, DEVICE)
    emergency.verify_command(engine, _signed(engine, signer=DEVICE), now=NOW)
    emergency.verify_command(engine, _signed(engine), now=NOW)  # the first key as before
    resume = _resume(engine, signer=DEVICE, issued=NOW)
    emergency.verify_command(engine, resume, now=NOW, expected=EmergencyCommandType.RESUME)


def test_a_device_that_was_taken_off_the_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its key record is still held and its signature still verifies: the list is what says no."""
    engine = _engine(OWNER, DEVICE)
    _the_server_knows_the_owners_list(monkeypatch, OWNER)
    assert _refusal(engine, _signed(engine, signer=DEVICE)).reason_id == Rid.SIGNER_NOT_OWNER
    with pytest.raises(emergency.EmergencyRefused) as told:
        resume = _resume(engine, signer=DEVICE, issued=NOW)
        emergency.verify_command(engine, resume, now=NOW, expected=EmergencyCommandType.RESUME)
    assert told.value.reason_id == Rid.SIGNER_NOT_OWNER


def test_a_list_that_cannot_be_read_is_not_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner themselves is answered 503 then, not "you are not the owner"."""
    engine = _engine(OWNER)
    _the_server_knows_the_owners_list(monkeypatch, OWNER, readable=False)
    refused = _refusal(engine, _signed(engine))
    assert (refused.reason_id, refused.status) == (Rid.ENGINE_UNAVAILABLE, 503)


def test_the_signature_is_checked_before_the_list_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key on the list does not make a changed command pass."""
    engine = _engine(OWNER, DEVICE)
    _the_server_knows_the_owners_list(monkeypatch, OWNER, DEVICE)
    assert _refusal(engine, _signed(engine, signer=DEVICE, reason="other")).reason_id == Rid.BAD_SIGNATURE


def test_a_server_without_the_call_knows_the_first_key_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """ciris-server up to 0.7.13: as before, and a device the owner added is refused."""
    import ciris_server

    monkeypatch.delattr(ciris_server, "owner_key", raising=False)
    engine = _engine(OWNER, DEVICE)
    emergency.verify_command(engine, _signed(engine), now=NOW)
    assert _refusal(engine, _signed(engine, signer=DEVICE)).reason_id == Rid.SIGNER_NOT_OWNER

