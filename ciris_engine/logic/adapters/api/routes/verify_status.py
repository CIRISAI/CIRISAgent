"""`GET /v1/system/verify-status` on the agent's listener: the node's key and custody, the AGENT's attestation.

WHY THE ROUTE IS HERE. 2.9.14 moved `/v1/auth/*` to the node, whose attestation route is POST-only, so the app's
agent-mode read (`GET /v1/auth/attestation`) became a 405 on every poll and verify never loaded. The node's
read-only `GET /v1/system/verify-status` was exposed on this listener for it, and the app has read this one path
in both modes since.

WHAT WAS WRONG. Since 2.9.14 this route relayed the node's answer untouched. The node does not run device
attestation. It describes its own key and how that key is held, and most of the rest of its answer is literals,
`"level_pending": false` among them (ciris-server 0.6.13 `src/health.rs`). The agent is the one that runs the
attestation and so the one that knows the level, whether it is still pending, and the device check. On a real
phone its result has been `level=1, level_pending=true` ("no device attestation cached yet") on every start,
waiting for the app to bring a Play Integrity / App Attest token. The app reads THIS route to learn that, was told
`level_pending: false` by a literal, and never asked the host for the token. So the level never rose.

WHAT THIS DOES. It still asks the node (its fields stay its own), then answers the attestation fields from the
agent's last result. It reads; it never starts an attestation and never waits for one.

WHO WINS WHICH FIELD.

  * The node's value stands for what the node says about itself, :data:`NODE_OWNED`: that verify is linked and up
    (`loaded`, `version`), its key (`key_status`, `key_id`,
    `ed25519_fingerprint`), its custody (`hardware_type`, `hardware_backed`, `key_storage_mode`, and
    `boundary_degraded` when it sends one: Verify's finding that a key is in software for lack of a hardware key
    store, which nobody here works out from `hardware_backed`), its registration
    and audit chain (`registry_ok`, `audit_ok`), its platform (`platform_os`, `platform_arch`) and its own `checks`
    map. Keys the agent's result has no field for (`role`, `disclaimer`, anything the node adds later) pass through.
  * The agent's value stands for every other field of its :class:`AttestationResult`, including the binary
    self-check (`binary_ok`, `binary_self_check`): the app derives the level it draws on the trust card from the
    same per-check fields that make `max_level`, so every input to the level must be the agent's. The node writes
    `binary_self_check: "ok"` while the app passes Level 1 only on `"verified"` (the agent's word), so a node value
    there drew "Level 0/5" on the card beside a "1/5" badge. Then: `max_level`, `level_pending`,
    `attestation_status`, `attestation_mode`, `agent_version`, the device check (`play_integrity_ok`,
    `play_integrity_verdict`, `device_attestation`), file, Python, module and function integrity, the trust-root
    sources, the hardware-trust findings, `error` and `cached_at`. Of the keys the node sends at 0.6.13 that is
    five: `max_level`, `level_pending`, `attestation_status`, `attestation_mode`, `agent_version` (where the node
    writes its own package version).
  * A node-owned field the node did not send is filled from the agent's result when the agent has it. Never one of
    :data:`KEY_FIELDS`: they describe ONE key, and half of each would be a key that nobody has.
  * `key_owner` says whose key these fields describe: `node`, or `assistant` when the node did not answer.
  * `assistant_key` is the agent's own signing key, whoever owns the top level: its `fingerprint`, `hardware_backed`,
    `key_storage_mode` and, when Verify said it, `boundary_degraded`. Absent when the agent holds none or does not know yet. The two keys can be kept in two
    places, and the app, which shows the node's alone, was read as if it spoke of the assistant's (2026-12-31). The
    fingerprints are of two forms: the node's is the end of its key id, the
    agent's the SHA-256 of its public key.
  * `details` is left out: it is the raw attestation, a second copy of everything above, and the app does not
    draw it. `/v1/setup/verify-status` still serves it.
  * A field the agent has no value for is absent, never `null`: the app's parser reads a JSON null as the text
    "null".

TWO PATHS, ONE ANSWER. Since 3.0.13 the app talks to the node on :4243, and the node serves
`/v1/system/verify-status` itself, so the app was back on the node's `level_pending: false` and stopped asking for the
device check: a phone that read 4/5 on 3.0.11 read 1/5 on 3.0.13 (logs of 2026-12-21). `/v1/agent/verify-status` is
the same answer at a path the node does not serve and therefore passes on to the agent. An app in agent mode reads
that one. The old path stays for the app versions that ask this listener directly; the node must not pass it on,
because this handler asks the node for it.

THE NODE DID NOT ANSWER (not listening yet, gone, an error status, a body that is not `{"data": {...}}`): the
answer is the agent's result alone. NO RESULT YET (the first attestation is still running): the answer says so,
`level_pending: true` and `attestation_status: "pending"` at level 0, never the node's `false`. Neither: the same
pending answer with `loaded: false`, which the app treats as not read and asks again.
"""

from __future__ import annotations

import json
import logging
from typing import FrozenSet, Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.adapters.api.forwarded import from_whom
from ciris_engine.logic.utils.tls_context import shared_ssl_context
from ciris_engine.schemas.services.attestation import AttestationResult
from ciris_engine.schemas.types import JSONDict

from . import auth_proxy

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Authentication"])

#: What the node says about itself. For these its value stands; see the module note.
NODE_OWNED: FrozenSet[str] = frozenset(
    {
        "loaded",
        "version",
        "key_status",
        "key_id",
        "ed25519_fingerprint",
        "key_storage_mode",
        "hardware_type",
        "hardware_backed",
        "boundary_degraded",
        "registry_ok",
        "audit_ok",
        "platform_os",
        "platform_arch",
        "checks",
    }
)

#: What describes the key itself and where it is kept. All of it is the node's, or all of it the agent's.
KEY_FIELDS: FrozenSet[str] = frozenset(
    {
        "key_status",
        "key_id",
        "ed25519_fingerprint",
        "key_storage_mode",
        "hardware_type",
        "hardware_backed",
        "boundary_degraded",
    }
)

#: Left out of this answer (the raw attestation: a second copy of the rest).
_NOT_SERVED: FrozenSet[str] = frozenset({"details"})

#: The node is on loopback. This must be well under the app's own 30 s read timeout, or the answer
#: from the agent's result alone would never reach an app whose node has stopped answering.
_NODE_TIMEOUT = httpx.Timeout(5.0, connect=2.0)

#: Shown by the app only when nothing at all could be read.
NOT_YET = "The device check has not finished yet."

#: Whether the node answered the last read. Said once when it changes, not once per poll: the app reads
#: this every 5 s while a level is pending.
_node_answering: Optional[bool] = None


def _note_node(answering: bool, why: str) -> None:
    global _node_answering
    if answering == _node_answering:
        return
    previous, _node_answering = _node_answering, answering
    if answering:
        if previous is False:
            logger.info("[VERIFY-STATUS] the node at %s is answering again", auth_proxy.NODE_UPSTREAM)
        return
    from ciris_engine.logic.runtime.node_fold import node_booting

    # The boot window is not an outage: :8080 serves a few seconds before the node binds.
    log = logger.info if node_booting() else logger.warning
    log(
        "[VERIFY-STATUS] no usable answer from the node at %s (%s); answering from the agent's attestation alone",
        auth_proxy.NODE_UPSTREAM,
        why,
    )


async def _ask_node(request: Request) -> Optional[JSONDict]:
    """The node's `data` object, or None when it gave no answer this route can use."""
    url = f"{auth_proxy.NODE_UPSTREAM}/v1/system/verify-status"
    headers = from_whom(
        {k: v for k, v in request.headers.items() if k.lower() not in auth_proxy._HOP_BY_HOP}, request.client
    )
    try:
        async with httpx.AsyncClient(
            timeout=_NODE_TIMEOUT, follow_redirects=False, verify=shared_ssl_context(), trust_env=False
        ) as client:
            upstream = await client.get(url, params=request.query_params, headers=headers)
    except httpx.RequestError as exc:
        # The UPSTREAM is named, never anything the caller sent (Sonar S5145).
        _note_node(False, type(exc).__name__)
        return None
    if upstream.status_code != 200:
        _note_node(False, f"HTTP {upstream.status_code}")
        return None
    try:
        body = json.loads(upstream.content)
    except ValueError:
        _note_node(False, "a body that is not JSON")
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        _note_node(False, "a body with no data object")
        return None
    _note_node(True, "")
    return data


def _last_attestation(request: Request) -> Optional[AttestationResult]:
    """The agent's last attestation result. A read of what is held: it starts nothing and waits for nothing."""
    state = getattr(getattr(request, "app", None), "state", None)
    auth_service = getattr(state, "authentication_service", None)
    if auth_service is None:
        return None
    try:
        result = auth_service.get_last_attestation()
    except Exception as exc:  # noqa: BLE001 - a status read must not fail on the service's internals
        logger.warning("[VERIFY-STATUS] could not read the agent's attestation: %s: %s", type(exc).__name__, exc)
        return None
    return result if isinstance(result, AttestationResult) else None


def _pending() -> AttestationResult:
    """What the agent can say before its first attestation has finished: the level is not known yet."""
    return AttestationResult(
        loaded=False,
        agent_version=CIRIS_VERSION,
        key_status="none",
        attestation_status="pending",
        max_level=0,
        level_pending=True,
    )


def _assistant_key(result: Optional[AttestationResult]) -> JSONDict:
    """`{"assistant_key": {...}}` for the key the agent signs with, or nothing when it holds none or can't tell."""
    if result is None or not result.ed25519_fingerprint:
        return {}
    key: JSONDict = {"fingerprint": result.ed25519_fingerprint, "hardware_backed": result.hardware_backed}
    if result.key_storage_mode:
        key["key_storage_mode"] = result.key_storage_mode
    if result.boundary_degraded is not None:  # Verify said so; when it did not, nothing is said here either
        key["boundary_degraded"] = result.boundary_degraded
    return {"assistant_key": key}


def merge(node: Optional[JSONDict], result: Optional[AttestationResult]) -> JSONDict:
    """One answer from the node's `data` object and the agent's result. See the module note for who wins."""
    attested = result if result is not None else _pending()
    if node is None and result is None:
        attested = attested.model_copy(update={"error": NOT_YET})
    agent: JSONDict = attested.model_dump(mode="json", exclude_none=True, exclude=set(_NOT_SERVED))
    own = _assistant_key(result)
    nodes_key = node is not None and any(node.get(field) is not None for field in KEY_FIELDS)
    if node is None:
        return {**agent, "key_owner": "assistant", **own}

    agent_fields = AttestationResult.model_fields
    # From the node: what it owns, and whatever the agent's result has no field for.
    merged: JSONDict = {
        key: value
        for key, value in node.items()
        if value is not None and (key in NODE_OWNED or key not in agent_fields)
    }
    for key, value in agent.items():
        if key not in merged and not (nodes_key and key in KEY_FIELDS):
            merged[key] = value
    return {**merged, "key_owner": "node" if nodes_key else "assistant", **own}


@router.get("/agent/verify-status", include_in_schema=False)
@router.get("/system/verify-status", include_in_schema=False)
async def verify_status(request: Request) -> JSONResponse:
    """The node's key and custody with the agent's attestation over it. Reads only; see the module note.

    One exact path, not `/system/*`: that prefix is the agent's own (telemetry, runtime control), and a
    catch-all here would shadow it.
    """
    node = await _ask_node(request)
    return JSONResponse(content={"data": merge(node, _last_attestation(request))})
