"""
CIRIS Accord Metrics Adapter — the reasoning-observability spine.

2.9.6+ (CIRISAgent#866 LensCore fold): this adapter is REQUIRED and always
loaded at bootstrap (runtime/bootstrap_helpers.py), like ciris_verify — an
agent that cannot witness its own reasoning is non-conformant, not merely
unconfigured. The trace-emit pipeline is orchestrated by the ciris-lens-core
substrate (LensClient: capture → seal → Ed25519-sign → receive_and_persist),
composing against the required persist Engine + edge runtime (both block
boot in their own init paths).

CONSENT MODEL on ciris-server 0.6 (the agent writes no consent row):
1. CAPTURE is the owner's switch in node configuration, key
   `traces.capture`, set by the owner on the node
   (PUT /v1/config/traces.capture). The service reads it at boot and
   follows it while running; unreadable means nothing is captured.
2. SHARING is the owner's `analyze:capacity` grant, signed with the
   owner's own key on the node. The agent reads the stance.
   The CIRIS_ACCORD_METRICS_CONSENT* env vars and the adapter's
   `consent_given` arm capture for a run only while the owner's switch
   is unset (a harness or an operator); an owner's off overrides them.

Example importing for custom usage:
    from ciris_adapters.ciris_accord_metrics import (
        Adapter,  # BaseAdapterProtocol-compliant wrapper
        AccordMetricsAdapter,
        AccordMetricsService,
    )
"""

from .adapter import AccordMetricsAdapter
from .services import AccordMetricsService, TraceDetailLevel

# Export as Adapter for load_adapter() compatibility
Adapter = AccordMetricsAdapter

__all__ = [
    "Adapter",  # Primary export for dynamic loading
    "AccordMetricsAdapter",
    "AccordMetricsService",
    "TraceDetailLevel",
]
