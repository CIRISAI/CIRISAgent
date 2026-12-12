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
from typing import Optional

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
