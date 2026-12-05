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

from fastapi import APIRouter, HTTPException, Request

from ciris_engine.logic.utils.holder_manifest_signature import ACCORD_HOLDER_IDENTITY_REFS
from ciris_engine.schemas.api.responses import SuccessResponse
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
    EmergencyRefusalId.ENGINE_UNAVAILABLE: (503, "Cannot verify: the persist engine is not running"),
    EmergencyRefusalId.SHUTDOWN_SERVICE_UNAVAILABLE: (503, ERROR_SHUTDOWN_SERVICE_NOT_AVAILABLE),
    EmergencyRefusalId.SHUTDOWN_FAILED: (500, "Emergency shutdown failed"),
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


def verify_command(engine: Any, command: WASignedCommand, now: Optional[datetime] = None) -> None:
    """Raise EmergencyRefused unless the command is in date, from the seated WA, and its composite signature verifies."""
    from ciris_engine.logic.utils import substrate_signing

    if command.command_type != EmergencyCommandType.SHUTDOWN_NOW:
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
    seated = _seated_wa(engine)
    if seated is None or command.signer_key_id != seated:
        raise EmergencyRefused(EmergencyRefusalId.SIGNER_NOT_OWNER)


@router.post(
    "/emergency/shutdown",
    responses={
        400: {"model": EmergencyRefusal, "description": "Invalid command type"},
        403: {"model": EmergencyRefusal, "description": "Window, signer, signature, or seat check failed"},
        500: {"model": EmergencyRefusal, "description": "Emergency shutdown execution failed"},
        503: {"model": EmergencyRefusal, "description": "Engine or shutdown service not available"},
    },
)
async def emergency_shutdown(command: WASignedCommand, request: Request) -> SuccessResponse[EmergencyShutdownStatus]:
    """Shut the agent down now, on a command signed by the seated Wise Authority.

    Every refusal's body is ``{"detail": {"reason_id", "message"}}`` (``EmergencyRefusalId``).

    **What a 200 means, and whether one arrives.** The route reports only what it observed: the command verified
    (``command_verified``) and when it asked the shutdown service (``shutdown_initiated``). It does not know that
    data was saved, that a final message went out, or an exit code, and sets none of them.

    ``ShutdownService.emergency_shutdown`` does not return in the ordinary case: it runs the registered shutdown
    handlers (bounded at half its 5-second grace), starts a timer that sends this process SIGKILL 5 seconds later,
    then raises ``SystemExit`` inside this request. So the process is normally on its way out BEFORE any response
    is written, and the caller sees the connection close with no 200. A 200 is sent only when the shutdown service
    returns without exiting; the process is then still alive when the 200 is sent, and ends within about 5 seconds
    if the force-kill timer was started. A caller must therefore read "connection closed after a verified command"
    as the expected outcome and confirm the stop by the agent no longer answering, not by this body.
    """
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    logger.critical("Emergency shutdown requested, signer %s", command.signer_key_id)
    status = EmergencyShutdownStatus(command_received=datetime.now(timezone.utc), command_verified=False)
    engine = get_persist_engine()
    if engine is None:
        raise EmergencyRefused(EmergencyRefusalId.ENGINE_UNAVAILABLE).http()
    try:
        verify_command(engine, command)
    except EmergencyRefused as refused:
        logger.error("[EMERGENCY] refused: %s", refused.reason_id.value)
        raise refused.http()
    status.command_verified = True

    runtime = getattr(request.app.state, "runtime", None)
    shutdown_service = getattr(runtime, "shutdown_service", None) if runtime else None
    if shutdown_service is None:
        raise EmergencyRefused(EmergencyRefusalId.SHUTDOWN_SERVICE_UNAVAILABLE).http()
    status.shutdown_initiated = datetime.now(timezone.utc)
    try:
        # SystemExit (how the service ends the process) is not an Exception: it passes through here untouched.
        await shutdown_service.emergency_shutdown(f"EMERGENCY: {command.reason} (WA: {command.signer_key_id})")
    except Exception as e:
        logger.error("Emergency shutdown failed: %s", e)
        raise EmergencyRefused(EmergencyRefusalId.SHUTDOWN_FAILED).http()
    logger.critical("Emergency shutdown requested of the shutdown service; it returned without exiting")
    return SuccessResponse(data=status)
