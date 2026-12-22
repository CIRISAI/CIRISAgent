"""
CIRIS SDK for v1 API (Pre-Beta).

**WARNING**: This SDK is for the v1 API which is in pre-beta stage.
The API and SDK interfaces may change without notice.
No backwards compatibility is guaranteed.
"""

from .client import CIRISClient
from .models import (  # Legacy models; Telemetry models; Other models
    AdapterInfo,
    AuditEntriesResponse,
    AuditEntryResponse,
    AuditExportResponse,
    DeferralInfo,
    MemoryEntry,
    MemoryOpResult,
    MemoryScope,
    Message,
    MetricRecord,
    ProcessorControlResponse,
    ProcessorState,
    RuntimeStatus,
    ServiceInfo,
    SystemHealth,
    TelemetryDetailedMetric,
    TelemetryLogEntry,
    TelemetryMetricData,
    TelemetryReasoningTrace,
    TelemetrySystemOverview,
)
from .resources.agent import (
    AgentIdentity,
    AgentStatus,
    ConversationHistory,
    ConversationMessage,
    InteractOutcome,
    InteractResponse,
    MessageRequest,
    MessageSubmissionResponse,
)
from .resources.consent import (
    ConsentAction,
    ConsentRecord,
    ConsentRequest,
    ConsentResponse,
    ConsentScope,
    ConsentStatus,
)
from .resources.memory import GraphNode, MemoryQueryResponse, MemoryStoreResponse, TimelineResponse
from .resources.system import (
    ResourceUsageResponse,
    RuntimeControlResponse,
    ServicesStatusResponse,
    ShutdownResponse,
    SystemHealthResponse,
    SystemTimeResponse,
)
from .websocket import EventChannel, WebSocketClient

__all__ = [
    "CIRISClient",
    "WebSocketClient",
    "EventChannel",
    # Agent interaction types
    "InteractOutcome",
    "InteractResponse",
    "MessageRequest",
    "MessageSubmissionResponse",
    "AgentStatus",
    "AgentIdentity",
    "ConversationHistory",
    "ConversationMessage",
    # Memory types
    "GraphNode",
    "MemoryStoreResponse",
    "MemoryQueryResponse",
    "TimelineResponse",
    # System types
    "SystemHealthResponse",
    "SystemTimeResponse",
    "ResourceUsageResponse",
    "RuntimeControlResponse",
    "ServicesStatusResponse",
    "ShutdownResponse",
    # Consent types
    "ConsentAction",
    "ConsentScope",
    "ConsentStatus",
    "ConsentRequest",
    "ConsentResponse",
    "ConsentRecord",
    # Legacy models
    "MemoryEntry",
    "MemoryScope",
    "MemoryOpResult",
    # Telemetry
    "TelemetryMetricData",
    "TelemetryDetailedMetric",
    "TelemetrySystemOverview",
    "TelemetryReasoningTrace",
    "TelemetryLogEntry",
    # Other models
    "Message",
    "ProcessorControlResponse",
    "AdapterInfo",
    "RuntimeStatus",
    "SystemHealth",
    "ServiceInfo",
    "ProcessorState",
    "MetricRecord",
    "DeferralInfo",
    "AuditEntryResponse",
    "AuditEntriesResponse",
    "AuditExportResponse",
]

# Version indicator for v1 API. A client of a running agent may have no engine beside it.
try:
    from ciris_engine.constants import CIRIS_VERSION as __version__
except ImportError:
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("ciris-sdk")
    except PackageNotFoundError:
        __version__ = "unknown"
