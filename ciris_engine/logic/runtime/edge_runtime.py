"""Node identity readers. The node owns the mesh (server 0.6).

Through 2.24 the agent brought up its own Edge transport here, provisioned the
node key, registered its own key in the directory, primed federation delivery
and probed it. Server 0.6 does all of that in the node the fold boots
(`serve_with_python_adapter` composes onto this process's Engine and starts its
own mesh), so the agent stops doing it. What is left is reading who we are.

THE ACTOR/NODE SPLIT (CC 3.4.7.3). Two identities, two readers:

* `get_node_key_id()`: the NODE identity, which carries transport and owner
  binding. The node's own answer, `ciris_server.signer_key_id()`.
* `get_federation_address()`: the ACTOR identity, which authors traces,
  attestations and on_behalf_of. Persist's `local_derived_key_id()` on the
  shared Engine, which the transport cannot move.

Both answer None when there is nothing to read (no substrate, no Engine yet,
fold off), and never raise.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def get_node_key_id() -> Optional[str]:
    """The NODE identity-ref, as the node reports it; None when it cannot say."""
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        key_id = ciris_server.signer_key_id()
    except Exception as exc:  # noqa: BLE001 -- a reader, never the failure
        logger.debug("node key id unavailable: %s", type(exc).__name__)
        return None
    return key_id if isinstance(key_id, str) and key_id else None


def get_federation_address() -> Optional[str]:
    """The ACTOR key id (authorship); None before the Engine is wired.

    Named for its history: every caller means "which key authored this".
    """
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    if engine is None:
        return None
    try:
        key_id = engine.local_derived_key_id()
    except Exception as exc:  # noqa: BLE001 -- a reader, never the failure
        logger.debug("actor key id unavailable: %s", type(exc).__name__)
        return None
    return key_id if isinstance(key_id, str) and key_id else None


def federation_peer_count() -> int:
    """How many keyed mesh links the node lists; 0 when it cannot say."""
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        peers = ciris_server.list_peers()
    except Exception as exc:  # noqa: BLE001
        logger.debug("peer list unavailable: %s", type(exc).__name__)
        return 0
    return len(peers) if isinstance(peers, list) else 0


def read_delivery_receipt(agent_id_hash: Optional[str] = None) -> Optional[str]:
    """Ask each canonical whether it holds the newest trace this node authored.

    Returns the accessor's verbatim JSON, or None when this build has no
    `delivery_receipt` (ciris-server < 0.5.208).

    IN-PROCESS BY NECESSITY, the same reason `delivery_status()` is logged from
    here rather than called by the QA runner: the accessor reads this node's own
    engine handle, so a separate process gets
    `{"error": "no engine handle ..."}` no matter how healthy the node is.

    ONCE, AT THE END — never in a wait loop. It makes an HTTP round-trip per
    canonical, which is exactly why upstream kept it out of `delivery_status()`.
    That is also why this is a plain function and not another probe tick: the
    caller decides when the run is over, because only the caller knows.

    NAME THE HASH. Given one, the node asks about that agent directly; without
    one it discovers agents from its own signing key, which is correct for an
    embedded agent but slower and capped.
    """
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except Exception as exc:  # noqa: BLE001
        logger.debug("[DELIVERY-RECEIPT] ciris_server unavailable: %s", exc)
        return None
    fn = getattr(ciris_server, "delivery_receipt", None)
    if fn is None:
        logger.info("[DELIVERY-RECEIPT] unavailable (ciris_server <0.5.208 — no delivery_receipt accessor)")
        return None
    try:
        raw = fn(agent_id_hash=agent_id_hash) if agent_id_hash else fn()
    except Exception as exc:  # noqa: BLE001 — diagnostics must never take the caller down
        logger.warning("[DELIVERY-RECEIPT] accessor raised: %s", exc)
        return None
    text = raw if isinstance(raw, str) else _json_dumps_safe(raw)
    logger.info("[DELIVERY-RECEIPT] %s", text)
    return text


def _json_dumps_safe(value: Any) -> str:
    import json as _json

    try:
        return _json.dumps(value, default=str)
    except Exception:  # noqa: BLE001
        return str(value)
