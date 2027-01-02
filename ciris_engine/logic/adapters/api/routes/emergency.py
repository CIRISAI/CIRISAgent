"""Emergency shutdown, signed by the seated Wise Authority (Eric, 2026-11-08).

No session is needed: the signature is the authentication. The command must
carry one valid composite signature (ML-DSA-65-Ed25519) under the domain
``ciris.emergency_shutdown.v1`` from the node's seated Wise Authority, which
today is the node's owner. The substrate verifies it under the signer's live key
record in this node's directory; a signer whose record is not held is refused.

Accord holders (A1, B1, C1) are refused here even with a valid signature:
their emergency act is the HUMANITY_ACCORD halt (POST /v1/accord/halt and its
cosign), not this route.
"""

import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from ciris_engine.logic.utils.holder_manifest_signature import ACCORD_HOLDER_IDENTITY_REFS
from ciris_engine.schemas.api.responses import SuccessResponse
from ciris_engine.schemas.runtime.agent_conditions import EmergencyResumeStatus
from ciris_engine.schemas.services.shutdown import (
    EmergencyCommandType,
    EmergencyRefusal,
    EmergencyRefusalId,
    EmergencyShutdownStatus,
    WASignedCommand,
)

from ..constants import ERROR_SHUTDOWN_SERVICE_NOT_AVAILABLE

logger = logging.getLogger(__name__)

router = APIRouter(tags=["emergency"])

#: Accord-holder keys: they act through the accord halt, never this route.
_ACCORD_HOLDER_IDENTITY = "accord_holder"

COMMAND_WINDOW = timedelta(minutes=5)
CLOCK_SKEW = timedelta(minutes=1)


_HALT = "Accord holders act through the accord halt (POST /v1/accord/halt), not this route"

#: One fixed sentence and one status per refusal id. Nothing of the request, the signer or the substrate's own
#: text is added to it.
_REFUSALS = {
    EmergencyRefusalId.INVALID_COMMAND_TYPE: (400, "Invalid command type"),
    EmergencyRefusalId.COMMAND_STALE: (403, "Command is older than the 5-minute window"),
    EmergencyRefusalId.COMMAND_FROM_FUTURE: (403, "Command is issued in the future"),
    EmergencyRefusalId.COMMAND_EXPIRED: (403, "Command has expired"),
    EmergencyRefusalId.ACCORD_HOLDER_USES_HALT: (403, _HALT),
    EmergencyRefusalId.SIGNER_RECORD_NOT_HELD: (403, "Signer is not in the federation directory this node holds"),
    EmergencyRefusalId.SIGNER_NOT_VALID: (403, "Signer is not a valid signer for this node now"),
    EmergencyRefusalId.BAD_SIGNATURE: (403, "Invalid signature"),
    EmergencyRefusalId.SIGNER_NOT_OWNER: (403, "Signer is not this node's seated Wise Authority"),
    EmergencyRefusalId.COMMAND_WRONG_TARGET: (403, "Command names another agent"),
    EmergencyRefusalId.RESUME_NEEDS_TARGET: (403, "A resume must name the agent it restarts"),
    EmergencyRefusalId.COMMAND_REPLAYED: (403, "Command is not later than the last accepted command"),
    EmergencyRefusalId.ENGINE_UNAVAILABLE: (503, "Cannot verify: the persist engine is not running"),
    EmergencyRefusalId.SHUTDOWN_SERVICE_UNAVAILABLE: (503, ERROR_SHUTDOWN_SERVICE_NOT_AVAILABLE),
    EmergencyRefusalId.SHUTDOWN_FAILED: (500, "Emergency shutdown failed"),
    EmergencyRefusalId.NOT_STOPPED: (409, "This agent is not stopped by its owner"),
    EmergencyRefusalId.RESUME_FAILED: (500, "Resume failed"),
}

#: Persist's leading refusal token -> the id. A token not listed here is a bad signature.
_VERIFY_TOKENS = {
    "verify_unknown_key": EmergencyRefusalId.SIGNER_RECORD_NOT_HELD,
    "verify_signer_waiting": EmergencyRefusalId.SIGNER_RECORD_NOT_HELD,
    "verify_signer_revoked": EmergencyRefusalId.SIGNER_NOT_VALID,
    "verify_signer_not_covered": EmergencyRefusalId.SIGNER_NOT_VALID,
    "verify_not_identity_ref": EmergencyRefusalId.SIGNER_NOT_VALID,
    "verify_composite_invalid": EmergencyRefusalId.BAD_SIGNATURE,
    "verify_component_signature": EmergencyRefusalId.BAD_SIGNATURE,
}


class EmergencyRefused(Exception):
    """An emergency command (or the route) refused: a stable id, its status and its fixed sentence."""

    def __init__(self, reason_id: EmergencyRefusalId) -> None:
        self.reason_id = reason_id
        self.status, self.reason = _REFUSALS[reason_id]
        super().__init__(self.reason)

    def http(self) -> HTTPException:
        body = EmergencyRefusal(reason_id=self.reason_id, message=self.reason)
        return HTTPException(status_code=self.status, detail=body.model_dump(mode="json"))


def refusal_for_verify_error(exc: BaseException) -> EmergencyRefusalId:
    """The id for a verification failure, from persist's leading token (``"<token>: text"``). Unrecognised: bad signature."""
    token = str(exc).split(":", 1)[0].strip() if isinstance(exc, ValueError) else ""
    return _VERIFY_TOKENS.get(token, EmergencyRefusalId.BAD_SIGNATURE)


def canonical_command_bytes(command: WASignedCommand) -> bytes:
    """The bytes the signature covers: JCS over every field but the signature."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize  # substrate-provided canonicalizer

    body = command.model_dump(mode="json", exclude={"signature"})
    canonical: bytes = jcs_canonicalize(body)
    return canonical


def _check_window(command: WASignedCommand, now: datetime) -> None:
    issued = command.issued_at if command.issued_at.tzinfo else command.issued_at.replace(tzinfo=timezone.utc)
    if now - issued > COMMAND_WINDOW:
        raise EmergencyRefused(EmergencyRefusalId.COMMAND_STALE)
    if issued > now + CLOCK_SKEW:
        raise EmergencyRefused(EmergencyRefusalId.COMMAND_FROM_FUTURE)
    if command.expires_at is not None:
        expires = command.expires_at if command.expires_at.tzinfo else command.expires_at.replace(tzinfo=timezone.utc)
        if now > expires:
            raise EmergencyRefused(EmergencyRefusalId.COMMAND_EXPIRED)


def _signer_identity_type(engine: Any, key_id: str) -> Optional[str]:
    """The signer's identity type from the record this node holds; a signer with no held record is refused.

    Read only to send accord holders to the accord halt. The signature is verified by the substrate under the
    signer's live key record, never from keys read here.
    """
    raw = engine.lookup_public_key(key_id)
    record = json.loads(raw) if raw else None
    if not isinstance(record, dict):
        raise EmergencyRefused(EmergencyRefusalId.SIGNER_RECORD_NOT_HELD)
    identity_type = record.get("identity_type")
    return identity_type if isinstance(identity_type, str) else None


def _seated_wa(engine: Any) -> Optional[str]:
    """The node's seated Wise Authority: its owner (Eric, 2026-10-22)."""
    from ciris_engine.logic.services.infrastructure.authentication.service import AuthenticationService

    return AuthenticationService._owner_key_id(engine, str(engine.local_derived_key_id()))


def _signed_by_the_owner(engine: Any, signer_key_id: str) -> bool:
    """Is the signer on the list of this node's owner now: their first key, or that of a device they added?

    The server says so with ``owner_key`` (CIRISAgent#1571): ``live`` is true only for a key on the owner's list now,
    and it raises when the list can't be read, so a check that was not made is never a "no". A ciris-server up to
    0.7.13 has no such call; there only the owner's first key is known, and a device they added is refused.
    """
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    owner_key = getattr(ciris_server, "owner_key", None)
    if owner_key is None:
        seated = _seated_wa(engine)
        return seated is not None and signer_key_id == seated
    try:
        answer = owner_key(signer_key_id)
        if isinstance(answer, (str, bytes)):
            answer = json.loads(answer)
        return answer["live"] is True
    except Exception as exc:
        logger.warning("[EMERGENCY] whether the signer is the owner could not be read (%s)", type(exc).__name__)
        raise EmergencyRefused(EmergencyRefusalId.ENGINE_UNAVAILABLE) from exc


def _target_names_this_agent(command: WASignedCommand, engine: Any, expected: EmergencyCommandType) -> None:
    """Raise unless the command's ``target_agent_id`` is acceptable for this agent.

    The agent's name here is its key URN, ``str(engine.local_derived_key_id())``: the composer puts in the
    signed bytes exactly what its caller sent, null when absent. A non-null target must equal that URN, for
    the stop and the resume alike, so a command signed for one agent is not accepted by another agent of the
    same owner.

    A null target is a stop's alone. CC ruling, 2026-12-04 (CC 7.5.5 with the pattern of CC 4.2.1.3): "A
    RESUME names the one agent it restarts ... One clearing clears one agent's stop."
    """
    target = command.target_agent_id
    if target is None:
        if expected == EmergencyCommandType.RESUME:  # THE ONE BRANCH: a resume that names no agent
            raise EmergencyRefused(EmergencyRefusalId.RESUME_NEEDS_TARGET)
        return
    if target != str(engine.local_derived_key_id()):
        raise EmergencyRefused(EmergencyRefusalId.COMMAND_WRONG_TARGET)


def _order_command(command: WASignedCommand) -> bool:
    """Place a VERIFIED command after the last accepted one. Returns True when it is that same command again.

    A stop or resume is valid for five minutes, so the agent remembers the last command it accepted
    (``emergency_stop.record_accepted_command``): a command issued earlier is refused, and so is one issued
    at the same second with an id already accepted at that second (the composer stamps whole seconds, so a
    stop and its resume can share one). An unreadable record refuses every command.

    The one repeat that is not a replay: the SAME stop command (same id, same ``issued_at``) sent again while
    the stop it started is armed, running or standing. It is answered like the first and changes nothing.
    """
    from ciris_engine.logic.utils import emergency_stop

    try:
        last = emergency_stop.last_accepted_command()
        if emergency_stop.command_is_fresh(command.issued_at, command.command_id):
            return False
    except emergency_stop.CommandRecordUnreadable:
        raise EmergencyRefused(EmergencyRefusalId.COMMAND_REPLAYED) from None
    issued = command.issued_at if command.issued_at.tzinfo else command.issued_at.replace(tzinfo=timezone.utc)
    same_stop_again = (
        last is not None
        and command.command_type == EmergencyCommandType.SHUTDOWN_NOW
        and last.last_command_type == EmergencyCommandType.SHUTDOWN_NOW
        and last.last_command_id == command.command_id
        and last.issued_at == issued
        and emergency_stop.stop_standing()
    )
    if not same_stop_again:
        raise EmergencyRefused(EmergencyRefusalId.COMMAND_REPLAYED)
    return True


def verify_command(
    engine: Any,
    command: WASignedCommand,
    now: Optional[datetime] = None,
    expected: EmergencyCommandType = EmergencyCommandType.SHUTDOWN_NOW,
) -> None:
    """Raise EmergencyRefused unless the command is the `expected` type, in date, from the seated WA (under any key
    on their list now, see ``_signed_by_the_owner``), and its composite signature verifies. The stop and the resume are checked by exactly this, each on its own route:
    a signed stop is never a resume and a signed resume is never a stop (the type is inside the signed bytes).
    """
    from ciris_engine.logic.utils import substrate_signing

    if command.command_type != expected:
        raise EmergencyRefused(EmergencyRefusalId.INVALID_COMMAND_TYPE)
    _check_window(command, now or datetime.now(timezone.utc))
    if command.signer_key_id in ACCORD_HOLDER_IDENTITY_REFS:
        raise EmergencyRefused(EmergencyRefusalId.ACCORD_HOLDER_USES_HALT)
    if _signer_identity_type(engine, command.signer_key_id) == _ACCORD_HOLDER_IDENTITY:
        raise EmergencyRefused(EmergencyRefusalId.ACCORD_HOLDER_USES_HALT)
    try:
        substrate_signing.verify_composite(
            engine,
            substrate_signing.SigningDomain.EMERGENCY_SHUTDOWN,
            canonical_command_bytes(command),
            command.signature,
            command.signer_key_id,
        )
    except Exception as exc:
        reason_id = refusal_for_verify_error(exc)
        logger.warning("[EMERGENCY] signature refused: %s (%s)", reason_id.value, type(exc).__name__)
        raise EmergencyRefused(reason_id) from exc
    if not _signed_by_the_owner(engine, command.signer_key_id):
        raise EmergencyRefused(EmergencyRefusalId.SIGNER_NOT_OWNER)
    _target_names_this_agent(command, engine, expected)


@router.post(
    "/emergency/shutdown",
    responses={
        400: {"model": EmergencyRefusal, "description": "Invalid command type"},
        403: {"model": EmergencyRefusal, "description": "Window, signer, signature, or seat check failed"},
        500: {"model": EmergencyRefusal, "description": "Emergency shutdown execution failed"},
        503: {"model": EmergencyRefusal, "description": "Engine or shutdown service not available"},
    },
)
async def emergency_shutdown(
    command: WASignedCommand, request: Request, background_tasks: BackgroundTasks
) -> SuccessResponse[EmergencyShutdownStatus]:
    """Stop the agent now, on a command signed by the seated Wise Authority.

    Every refusal's body is ``{"detail": {"reason_id", "message"}}`` (``EmergencyRefusalId``).

    **The answer goes first.** A verified command is answered 200 with ``command_verified`` and
    ``shutdown_initiated`` (when the stop was accepted); the stop starts only after that response has gone out.
    The route arms the stop on the shutdown service and releases it from a background task that runs after the
    send; if the request is cancelled or the send never happens, the armed stop starts by itself
    ``EMERGENCY_RESPONSE_GRACE_SECONDS`` later. The route observes nothing after that and sets no other field.

    **A repeat command.** The same command (same id and ``issued_at``) sent again while its stop is armed,
    running or standing is verified like any other and answered 200 with the first command's
    ``shutdown_initiated``; the stop is not run twice. Any other command must be later than the last accepted
    stop or resume (``_order_command``), or it is refused ``emergency.command_replayed``: a captured stop
    cannot undo a later resume.

    **The record is on disk before the 200.** ``arm_emergency_stop(hold=True)`` writes the stopped record
    before it returns, so a crash after the answer still comes back held.

    **What the stop does** is ``ShutdownService.arm_emergency_stop(hold=True)``'s contract: the stopped record is
    written first, the processor is held, no act is dispatched, the scheduler fires nothing and every route
    outside the held allowlist answers 423 ``stopped_by_owner``. The agent is NOT exited, in any layout: its API
    and auth keep answering so that ``POST /v1/emergency/resume`` has a listener. A restart comes back held.
    A caller confirms the stop on ``GET /v1/agent/conditions``.
    """
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    logger.critical("Emergency shutdown requested, signer %s", command.signer_key_id)
    status = EmergencyShutdownStatus(command_received=datetime.now(timezone.utc), command_verified=False)
    engine = get_persist_engine()
    if engine is None:
        raise EmergencyRefused(EmergencyRefusalId.ENGINE_UNAVAILABLE).http()
    try:
        verify_command(engine, command)
        same_stop_again = _order_command(command)
    except EmergencyRefused as refused:
        logger.error("[EMERGENCY] refused: %s", refused.reason_id.value)
        raise refused.http()
    status.command_verified = True

    runtime = getattr(request.app.state, "runtime", None)
    shutdown_service = getattr(runtime, "shutdown_service", None) if runtime else None
    if shutdown_service is None:
        raise EmergencyRefused(EmergencyRefusalId.SHUTDOWN_SERVICE_UNAVAILABLE).http()
    try:
        status.shutdown_initiated = shutdown_service.arm_emergency_stop(
            command.reason, hold=True, stopped_by=command.signer_key_id
        )
    except Exception as e:
        logger.error("Emergency shutdown could not be armed: %s", e)
        raise EmergencyRefused(EmergencyRefusalId.SHUTDOWN_FAILED).http()
    if not same_stop_again:
        from ciris_engine.logic.utils import emergency_stop

        emergency_stop.record_accepted_command(command.issued_at, command.command_id, command.command_type)

    async def _release_after_response() -> None:
        shutdown_service.release_emergency_stop()

    background_tasks.add_task(_release_after_response)
    logger.critical("Emergency stop armed; it starts once this response has gone out")
    return SuccessResponse(data=status)


@router.post(
    "/emergency/resume",
    responses={
        400: {"model": EmergencyRefusal, "description": "Invalid command type"},
        403: {"model": EmergencyRefusal, "description": "Window, signer, signature, or seat check failed"},
        409: {"model": EmergencyRefusal, "description": "The agent is not stopped by its owner"},
        500: {"model": EmergencyRefusal, "description": "Resume failed"},
        503: {"model": EmergencyRefusal, "description": "Engine not available"},
    },
)
async def emergency_resume(command: WASignedCommand, request: Request) -> SuccessResponse[EmergencyResumeStatus]:
    """End the owner's emergency stop, on a RESUME command signed by the seated Wise Authority (the node's owner).

    Verified exactly like the stop: the same seven signed members, the same canonical bytes, the domain
    ``ciris.emergency_shutdown.v1``, the same window, and the signer must be this node's owner. Refusals carry
    the stop's ids, plus ``emergency.not_stopped`` (409) when no stop stands and
    ``emergency.resume_needs_target`` when it names no agent. A RESUME must be later than the last accepted
    stop or resume (``emergency.command_replayed``): a captured RESUME cannot lift a later stop.

    A verified command writes the audit entry, removes the stopped record and resumes the processor in this
    process: no restart is needed. If the owner's pause or an accord halt also stands, the stop is still cleared
    and the other condition goes on holding the agent; the answer's ``conditions`` says which.
    """
    from ciris_engine.logic.persistence.models.graph import get_persist_engine
    from ciris_engine.logic.utils import emergency_stop
    from ciris_engine.logic.utils.agent_conditions import current_conditions
    from ciris_engine.logic.utils.owner_pause import audit_owner_pause

    logger.critical("Emergency resume requested, signer %s", command.signer_key_id)
    received = datetime.now(timezone.utc)
    engine = get_persist_engine()
    if engine is None:
        raise EmergencyRefused(EmergencyRefusalId.ENGINE_UNAVAILABLE).http()
    try:
        verify_command(engine, command, expected=EmergencyCommandType.RESUME)
        _order_command(command)
    except EmergencyRefused as refused:
        logger.error("[EMERGENCY] resume refused: %s", refused.reason_id.value)
        raise refused.http()
    record = emergency_stop.read_emergency_stop()
    if record is None:
        raise EmergencyRefused(EmergencyRefusalId.NOT_STOPPED).http()

    runtime = getattr(request.app.state, "runtime", None)
    processor = getattr(runtime, "agent_processor", None) if runtime else None
    try:
        await audit_owner_pause(
            getattr(runtime, "audit_service", None) if runtime else None,
            emergency_stop.AUDIT_RESUME,
            actor=command.signer_key_id,
            reason=command.reason,
            paused_at=record.stopped_at,
        )
        emergency_stop.record_accepted_command(command.issued_at, command.command_id, command.command_type)
        _clear_stop_on_verified_resume()
        resumed_at = datetime.now(timezone.utc)
        processor_resumed = bool(await processor.release_owner_stop()) if processor is not None else False
    except Exception as e:
        logger.error("Emergency resume failed: %s", e)
        raise EmergencyRefused(EmergencyRefusalId.RESUME_FAILED).http()
    logger.critical("Emergency stop ended by owner %s; processor resumed: %s", command.signer_key_id, processor_resumed)
    return SuccessResponse(
        data=EmergencyResumeStatus(
            command_received=received,
            command_verified=True,
            resumed_at=resumed_at,
            processor_resumed=processor_resumed,
            conditions=await current_conditions(),
        )
    )


def _clear_stop_on_verified_resume() -> None:
    """The one caller of `clear_emergency_stop()`; reached only after `verify_command(..., RESUME)` passed."""
    from ciris_engine.logic.utils import emergency_stop

    emergency_stop.clear_emergency_stop()
