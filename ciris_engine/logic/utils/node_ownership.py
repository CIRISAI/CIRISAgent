"""The node-ownership reader: EVERY NODE IS ALWAYS CLAIMED.

An agent cannot run without a named human for its node. The deployer claims
the node with a valid identity (CIRISManager, the wizard, the QA runner); the
agent only reads whether that has happened, and holds until it has.

ONE reader. The processor start hold (`AgentProcessor.start_processing`), the
act gate (`ActionDispatcher._dispatch_inner`), intake (`routes/agent.py`),
setup completion (`routes/setup/complete.py`) and health all call
`node_owned()` and nothing else.

THE SOURCE is the node's own owner-binding, read in process: the node key is
the node's own identity (`ciris_server.signer_key_id()`, the key a claim binds),
and `ciris_server.node_owner()` answers who owns it: persist's owner reading,
which the node composes and owns (server 0.6). The same binding
the node checks when it refuses peering, consent and erasure on an unowned node.

FAIL CLOSED. No node key yet, no engine, a read error (including the
substrate's ambiguous-owner refusal), a timeout and a JSON ``null`` are all
UNCLAIMED. The reads are synchronous calls into the substrate, so they run off
the event loop and are bounded by a timeout.

FOLD OFF. With ``CIRIS_NODE_FOLD=false`` there is no node in the process, so
there is no owner: the reading is `NO_NODE` and the agent holds, exactly as the
halt latch reads fold-off as halted. There are no deployments without nodes and
no bypass. The unit suite runs fold-off and stubs `_read_from_node` with an
explicit "owned" answer in tests/conftest.py, the way the halt latch is stubbed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from ciris_engine.schemas.runtime.node_ownership import (
    CLAIM_PIN_FILE_NAME,
    NODE_UNCLAIMED_ERROR,
    NodeOwnerRecord,
    NodeOwnership,
    NodeOwnershipReading,
    OWNER_STANDING_NO_NODE,
    OWNER_STANDING_UNAVAILABLE,
    OWNER_STANDING_UNREADABLE,
    OwnerStanding,
)

logger = logging.getLogger(__name__)

#: An in-process read of one row. Slower than this and the substrate is not answering.
NODE_OWNERSHIP_READ_TIMEOUT_SECONDS = 2.0

#: Polling callers (health, intake, the start hold) may reuse a reading this old.
#: Decisions (the act gate, setup completion) always read fresh.
NODE_OWNERSHIP_CACHE_TTL_SECONDS = 2.0

#: How often the held processor re-reads ownership.
NODE_OWNERSHIP_HOLD_TICK_SECONDS = 5.0

_cached: Optional[NodeOwnership] = None
_cached_at: float = 0.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def claim_pin_file() -> str:
    """`<CIRIS_HOME>/claim_pin`: the node's home is the agent's CIRIS_HOME (see node_fold._resolve_home)."""
    try:
        from ciris_engine.logic.utils.path_resolution import get_ciris_home

        return str(get_ciris_home() / CLAIM_PIN_FILE_NAME)
    except Exception:  # noqa: BLE001 - the message must still be sayable
        return f"<CIRIS_HOME>/{CLAIM_PIN_FILE_NAME}"


def _state(reading: NodeOwnershipReading, **fields: Optional[str]) -> NodeOwnership:
    return NodeOwnership(reading=reading, read_at=_now(), claim_pin_file=claim_pin_file(), **fields)


def node_owner_identity() -> Optional[str]:
    """The owner's identity reference from this node's owner binding, or None on an unclaimed node.

    ``ciris_server.node_owner()`` (0.6: persist's owner reading). ``Engine.owner_of_json`` is not the reader any
    more: the 0.6.0 engine refuses it with ``federation_ops_proxy_unsupported``, which read as "no owner" and
    turned every owner-signed emergency command into ``signer_not_owner`` (0.6.0 candidate, real engine,
    2026-12-04). Raises when the binding cannot be read: a read not made is not "unclaimed".
    """
    import ciris_server  # type: ignore[import-untyped,import-not-found,unused-ignore]

    owner = ciris_server.node_owner()
    return owner if isinstance(owner, str) and owner else None


def _read_owner_sync() -> NodeOwnership:
    """One uncached read of the node's owner-binding. Blocking; never call on the event loop.

    The node's own answer (server 0.6): `ciris_server.signer_key_id()` names the
    node and `ciris_server.node_owner()` is persist's owner reading for it, None
    on an unclaimed node. The agent no longer resolves `owner_of` itself.
    """
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    from ciris_engine.logic.runtime.edge_runtime import get_node_key_id

    node_key_id = get_node_key_id()
    if not node_key_id:
        return _state(NodeOwnershipReading.NO_NODE_KEY, read_error="the node has not named its key yet")
    owner = ciris_server.node_owner()
    if isinstance(owner, str) and owner:
        return _state(NodeOwnershipReading.OWNED, node_key_id=node_key_id, owner_key_id=owner)
    from ciris_engine.logic.runtime.node_fold import node_booting

    if node_booting():
        # A restart names its key from disk before compose reads the owner binding: no owner YET is not unowned.
        return _state(NodeOwnershipReading.NODE_STARTING, node_key_id=node_key_id, read_error="the node is starting")
    return _state(NodeOwnershipReading.UNOWNED, node_key_id=node_key_id)


async def _read_from_node() -> NodeOwnership:
    """One uncached read. Every failure is an unclaimed state, never an exception."""
    from ciris_engine.logic.runtime.node_fold import fold_status

    if fold_status() is None:
        return _state(NodeOwnershipReading.NO_NODE, read_error="no node in this deployment (CIRIS_NODE_FOLD=false)")
    try:
        from ciris_engine.logic.utils.gate_reads import run_gate_read

        # The reserved executor, not the default pool: under a burst the default
        # pool is full and a read queued there timed out as "unclaimed".
        return await asyncio.wait_for(run_gate_read(_read_owner_sync), timeout=NODE_OWNERSHIP_READ_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return _state(
            NodeOwnershipReading.READ_TIMEOUT, read_error=f"no answer in {NODE_OWNERSHIP_READ_TIMEOUT_SECONDS}s"
        )
    except Exception as e:  # noqa: BLE001 - can't tell means unowned
        return _state(NodeOwnershipReading.READ_ERROR, read_error=f"{type(e).__name__}: {e}")


def _log_kind(state: NodeOwnership) -> str:
    if state.reading in (NodeOwnershipReading.NODE_STARTING, NodeOwnershipReading.NO_NODE_KEY):
        return "starting"
    return "unclaimed" if state.unclaimed else "owned"


def _observe(state: NodeOwnership) -> None:
    """Log the edge into and out of unclaimed once, not every read."""
    previous = _cached
    if previous is not None and _log_kind(previous) == _log_kind(state):
        return
    if _log_kind(state) == "starting":
        logger.info("Node ownership: the agent is held. %s", state.unclaimed_message())
    elif state.unclaimed:
        logger.warning("Node ownership: the agent is held. %s", state.unclaimed_message())
    else:
        logger.info("Node ownership: node %s is owned by %s; the agent may run", state.node_key_id, state.owner_key_id)


#: Readings that say the read failed, not that the node has no owner.
_FAILED_READS = frozenset({NodeOwnershipReading.READ_TIMEOUT, NodeOwnershipReading.READ_ERROR})

_inflight: Optional["asyncio.Task[NodeOwnership]"] = None
#: The last OWNED reading a failed read may keep; cleared by invalidation.
_last_owned: Optional[NodeOwnership] = None


async def _shared_read() -> NodeOwnership:
    """One ownership read, shared by every caller that arrives while it is in flight.

    Without it a burst of requests, each finding the cache expired, queued one
    read apiece on the thread pool; they timed out together and the agent told
    every caller the node had no owner (a DoS, 2026-10-29).
    """
    global _inflight
    loop = asyncio.get_running_loop()
    task = _inflight
    if task is None or task.done() or task.get_loop() is not loop:
        task = loop.create_task(_read_from_node())
        _inflight = task
    return await asyncio.shield(task)


async def node_owned(*, fresh: bool = False) -> NodeOwnership:
    """THE reader. Cached for `NODE_OWNERSHIP_CACHE_TTL_SECONDS`; `fresh` always asks the node.

    Ownership changes only by an explicit act (claim, release, transfer), and a
    read that answers is always taken. A read that FAILS (timeout or error) after
    the node was read as OWNED keeps the OWNED reading: a slow read is not the
    owner going away. Before the first OWNED reading a failed read still holds
    the agent (an unclaimed node never runs).
    """
    global _cached, _cached_at, _last_owned
    cached = _cached
    if not fresh and cached is not None and time.monotonic() - _cached_at < NODE_OWNERSHIP_CACHE_TTL_SECONDS:
        return cached
    state = await _shared_read()
    if state.reading in _FAILED_READS and _last_owned is not None:
        logger.debug("Node ownership read failed (%s); keeping the owned reading", state.read_error)
        return _last_owned
    _last_owned = state if state.reading == NodeOwnershipReading.OWNED else None
    _observe(state)
    _cached = state
    _cached_at = time.monotonic()
    return state


async def hold_until_node_owned(stop_event: Optional[asyncio.Event] = None) -> bool:
    """Hold until the binding is in place (:func:`binding_in_place`). False when stopped or shut down first."""
    from ciris_engine.logic.utils.shutdown_manager import is_global_shutdown_requested

    while True:
        if (await binding_in_place(fresh=False)).verifiable is True:
            return True
        if is_global_shutdown_requested() or (stop_event is not None and stop_event.is_set()):
            return False
        if stop_event is None:
            await asyncio.sleep(NODE_OWNERSHIP_HOLD_TICK_SECONDS)
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=NODE_OWNERSHIP_HOLD_TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


def _read_owner_standing_sync() -> OwnerStanding:
    """One read of ``ciris_server.owner_standing()``. Blocking; never call on the event loop.

    The node answers; the agent seeds and fetches no key record. A server without the read (older than 0.6.0)
    is a reading of its own, not verifiable. A raise propagates to the caller, which reports "could not check yet".
    """
    import ciris_server  # type: ignore[import-untyped,import-not-found,unused-ignore]

    read = getattr(ciris_server, "owner_standing", None)
    if read is None:
        return OwnerStanding(verifiable=False, reason=OWNER_STANDING_UNAVAILABLE, checked=False)
    answer = read()
    if not isinstance(answer, dict) or not isinstance(answer.get("verifiable"), bool):
        raise RuntimeError("owner_standing() did not return {identity_ref, verifiable, reason}")
    identity_ref, reason = answer.get("identity_ref"), answer.get("reason")
    return OwnerStanding(
        identity_ref=identity_ref if isinstance(identity_ref, str) and identity_ref else None,
        # Only the literal True is a yes.
        verifiable=answer["verifiable"] is True,
        reason=reason if isinstance(reason, str) and reason else None,
    )


async def _read_standing_from_node() -> OwnerStanding:
    """One uncached read. A failure is "could not check yet" (``checked`` False), never an exception and never a yes."""
    from ciris_engine.logic.runtime.node_fold import fold_status

    if fold_status() is None:
        return OwnerStanding(
            verifiable=False,
            reason=OWNER_STANDING_NO_NODE,
            checked=False,
            detail="no node in this deployment (CIRIS_NODE_FOLD=false)",
        )
    try:
        from ciris_engine.logic.utils.gate_reads import run_gate_read

        return await asyncio.wait_for(
            run_gate_read(_read_owner_standing_sync), timeout=NODE_OWNERSHIP_READ_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        detail = f"no answer in {NODE_OWNERSHIP_READ_TIMEOUT_SECONDS}s"
    except Exception as e:  # noqa: BLE001 - a raise is "not yet"
        detail = f"{type(e).__name__}: {e}"
    return OwnerStanding(verifiable=False, reason=OWNER_STANDING_UNREADABLE, checked=False, detail=detail)


async def owner_standing() -> OwnerStanding:
    """Whether the owner binding is in place and the owner's signature would verify now. Always read fresh.

    The setup-completion gate (Eric, 2026-12-04). Not cached: it is asked once, at the decision.
    """
    standing = await _read_standing_from_node()
    if not standing.verifiable:
        logger.warning("Owner standing: %s", standing.refusal_message())
    return standing


async def binding_in_place(*, fresh: bool = True) -> OwnerStanding:
    """THE decision: may the agent come out of setup, be marked configured, or start processing?

    Eric, 2026-12-04: "agent only comes out of setup after a binding is in place". One function for every path
    that asks: setup completion (POST /v1/setup/complete), a configuration rewrite (PUT /v1/setup/config), the CLI
    wizard, and the processor start hold. Yes only when the node has an owner AND the node reports that owner's
    signature would verify now. ``fresh`` re-reads ownership past the cache; the standing is always read fresh.
    """
    ownership = await node_owned(fresh=fresh)
    if ownership.unclaimed:
        return OwnerStanding(
            verifiable=False,
            reason=NODE_UNCLAIMED_ERROR,
            checked=ownership.reading == NodeOwnershipReading.UNOWNED,
            detail=ownership.read_error,
            claim_message=ownership.unclaimed_message(),
        )
    return await owner_standing()


def binding_in_place_blocking() -> OwnerStanding:
    """:func:`binding_in_place` for a caller with no event loop (the CLI wizard). A failure to ask is "not yet"."""
    try:
        return asyncio.run(binding_in_place())
    except Exception as e:  # noqa: BLE001 - a raise is "not yet", never a yes
        return OwnerStanding(
            verifiable=False, reason=OWNER_STANDING_UNREADABLE, checked=False, detail=f"{type(e).__name__}: {e}"
        )


def _read_owner_record_sync() -> Optional[NodeOwnerRecord]:
    """One read of `ciris_server.owner_record()`. Blocking; never call on the event loop.

    None: no substrate, a substrate older than 0.5.234 (no `owner_record`), or
    the node has no ROOT. An exception (the call raised, or it answered
    something that is not an owner record) means the record could NOT be read,
    which a caller must not report as "no such user". Fold off (CIRIS_NODE_FOLD=false)
    is no node in this process, so no owner: None, as `_read_from_node` reads it.
    """
    from ciris_engine.logic.runtime.node_fold import fold_status

    if fold_status() is None:
        return None
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except ImportError:
        return None
    owner_record = getattr(ciris_server, "owner_record", None)
    if owner_record is None:
        return None
    raw = owner_record()
    if raw is None:
        return None
    return NodeOwnerRecord.model_validate_json(raw)


async def read_owner_record() -> Optional[NodeOwnerRecord]:
    """The node-claimed owner's record, read off the event loop. Raises when it could not be read."""
    return await asyncio.wait_for(
        asyncio.to_thread(_read_owner_record_sync), timeout=NODE_OWNERSHIP_READ_TIMEOUT_SECONDS
    )


#: A node session of the owner carries this before the owner's key reference as its user id (CIRISServer 0.6).
OWNER_SESSION_PREFIX = "wa-root-"


def names_owner(user_id: str, owner_ref: Optional[str], record: Optional[NodeOwnerRecord]) -> bool:
    """Whether ``user_id`` names the owner, given the binding's key reference and the owner record.

    The owner is named three ways: the record's ``wa_id`` (a session's user id), the bound key reference itself,
    and, on 0.6, ``wa-root-`` followed by that reference, which is what an owner session carries.
    """
    if not user_id:
        return False
    refs = {r for r in (owner_ref, record.owner_key_id if record is not None else None) if r}
    if record is not None and user_id == record.wa_id:
        return True
    return any(user_id == ref or user_id == OWNER_SESSION_PREFIX + ref for ref in refs)


async def is_node_owner(user_id: str) -> Optional[bool]:
    """Whether ``user_id`` is this node's owner; None when neither the binding nor the record could be read.

    Either source saying yes is yes. "No" needs an owner named by one of them; an unread owner is unknown.
    """
    owner_ref: Optional[str] = None
    record: Optional[NodeOwnerRecord] = None
    try:
        owner_ref = await asyncio.wait_for(
            asyncio.to_thread(node_owner_identity), timeout=NODE_OWNERSHIP_READ_TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 - the record may still answer
        logger.debug("owner check: the binding could not be read (%s)", type(exc).__name__)
    try:
        record = await read_owner_record()
    except Exception as exc:  # noqa: BLE001 - the binding may have answered
        logger.debug("owner check: the owner record could not be read (%s)", type(exc).__name__)
    if names_owner(user_id, owner_ref, record):
        return True
    if owner_ref is None and record is None:
        return None  # nothing names an owner (unread, unclaimed, or no node here): unknown
    return False


def invalidate_node_ownership_cache() -> None:
    """Force the next read to ask the node; a failed read then holds the agent."""
    global _cached_at, _last_owned
    _cached_at = 0.0
    _last_owned = None


__all__ = [
    "NODE_OWNERSHIP_CACHE_TTL_SECONDS",
    "NODE_OWNERSHIP_HOLD_TICK_SECONDS",
    "NODE_OWNERSHIP_READ_TIMEOUT_SECONDS",
    "claim_pin_file",
    "binding_in_place",
    "binding_in_place_blocking",
    "hold_until_node_owned",
    "invalidate_node_ownership_cache",
    "node_owned",
    "read_owner_record",
]
