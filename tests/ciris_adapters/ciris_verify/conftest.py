"""Fixtures for the verify adapter tests."""

# The disclosure tests seal through the trace adapter, which captures only where the node's traces.capture row
# says so (3.0). They build the service with no node, so they need the same stand-in the trace adapter tests use.
from tests.ciris_adapters.ciris_accord_metrics.conftest import node_row_follows_process_config  # noqa: F401
