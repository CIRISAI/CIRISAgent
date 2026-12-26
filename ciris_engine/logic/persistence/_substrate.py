"""Single substrate seam: the agent's one import boundary to the fabric node.

#896 / CIRISServer ``FSD/CIRISAGENT_ADOPTION.md``: the agent is the
``ciris-server wheel + brain``. The persist ``Engine`` the agent opens is the
one the node composes onto when the fold boots (server 0.6), so the whole
process has one PyO3 type registry and one writer. The node owns the mesh; the
agent imports no edge constructor. A missing ``ciris_server`` is an install
error and fails at import, loudly, instead of degrading.
"""

from __future__ import annotations

from ciris_server import Conflict, Engine, NotFound, init_tracing, reset_engine  # type: ignore[import-not-found, import-untyped, unused-ignore]

#: Kept for callers and tests that assert which substrate loaded; one value now.
SUBSTRATE_SOURCE = "ciris_server"

__all__ = [
    "Conflict",
    "Engine",
    "NotFound",
    "reset_engine",
    "init_tracing",
    "SUBSTRATE_SOURCE",
]
