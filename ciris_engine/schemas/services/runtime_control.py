"""
Runtime control service schemas for type-safe operations.

This module provides Pydantic models for the runtime control service,
ensuring full type safety and validation.
"""

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.runtime.action_chain import EffectRef, ParameterSource
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.conscience.core import EpistemicData
from ciris_engine.schemas.conscience.results import ConscienceResult
from ciris_engine.schemas.context.prompt_provenance import PromptManifest
from ciris_engine.schemas.dma.core import DMAContext
from ciris_engine.schemas.dma.results import (
    ActionSelectionDMAResult,
    EthicalDMAResult,
    IDMAResult,
)
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleCheck,
    SlotOutcome,
    VoiceResult,
)
from ciris_engine.schemas.handlers.schemas import HandlerResult
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.system_context import SystemSnapshot
from ciris_engine.schemas.types import ConfigMapping, ConfigValue, JSONDict, SerializedModel

# Type aliases for configuration values
ConfigItem = Tuple[str, ConfigValue]


class ConfigDictMixin:
    """Mixin providing standard config dict access methods.

    Classes using this mixin must have a 'configs: ConfigMapping' field.
    DRY pattern to avoid code duplication across classes with config fields.
    """

    configs: ConfigMapping  # Type hint for IDEs

    def get(self, key: str, default: Optional[ConfigValue] = None) -> Optional[ConfigValue]:
        """Get a configuration value with optional default."""
        return self.configs.get(key, default)

    def set(self, key: str, value: ConfigValue) -> None:
        """Set a configuration value."""
        self.configs[key] = value

    def update(self, values: ConfigMapping) -> None:
        """Update multiple configuration values."""
        self.configs.update(values)

    def keys(self) -> List[str]:
        """Get all configuration keys."""
        return list(self.configs.keys())


# Field description constants (DRY principle - avoid duplication)
DESC_THOUGHT_ID = "Thought being processed"
DESC_TIMESTAMP = "Event timestamp"
DESC_PARENT_TASK = "Parent task if any"
DESC_CONSCIENCE_PASSED = "Whether conscience checks passed"
DESC_CONSCIENCE_OVERRIDE_REASON = "Reason if conscience overrode action"
DESC_AUDIT_SEQUENCE = "Sequence number in audit hash chain"
DESC_AUDIT_HASH = "Hash of audit entry (tamper-evident)"
DESC_AUDIT_SIGNATURE = "Cryptographic signature of audit entry"
DESC_ACTION_PARAMETERS = "Action parameters (content for SPEAK, etc.)"

# Description constants for propagated coherence/entropy fields


class StepPoint(str, Enum):
    """Points where single-stepping can pause in the H3ERE pipeline.

    **This enum is the source of truth for the observable step points.** Every
    member below has a live ``@streaming_step`` decorator site in production, so
    the set is what the pipeline actually emits rather than what a document says
    it emits. Anything citing this — an evidence-registry row, a Constitution
    claim, a client that renders the pipeline — should point at the enum rather
    than restate a count, because a hardcoded number is exactly what rotted here:
    the comment here used to restate a total that had already drifted from the
    members below, and the inline stage labels skip values, so anyone counting
    them reached a different answer again — none of which failed, because
    nothing asserted it.

    Locked by ``tests/ciris_engine/schemas/services/test_step_point_evidence.py``.
    """

    # Setup, core, optional recursive re-entry, and completion. The trailing
    # numbers are historical pipeline stage labels: deliberately non-contiguous,
    # not an ordering, and not a total. Count the members, never these.
    START_ROUND = "start_round"  # 0) Setup: Tasks → Thoughts → Round Queue → Ready for context
    GATHER_CONTEXT = "gather_context"  # 1) Build context for DMA processing
    PERFORM_DMAS = "perform_dmas"  # 2) Execute multi-perspective DMAs
    PERFORM_ASPDMA = "perform_aspdma"  # 3) LLM-powered action selection
    CONSCIENCE_EXECUTION = "conscience_execution"  # 4) Ethical safety validation
    RECURSIVE_ASPDMA = "recursive_aspdma"  # 3B) Optional: Re-run action selection if conscience failed
    RECURSIVE_CONSCIENCE = "recursive_conscience"  # 4B) Optional: Re-validate if recursive action failed
    FINALIZE_ACTION = "finalize_action"  # 5) Final action determination
    PERFORM_ACTION = "perform_action"  # 6) Dispatch action to handler
    ACTION_COMPLETE = "action_complete"  # 9) Action execution completed
    ROUND_COMPLETE = "round_complete"  # 10) Processing round completed


class ReasoningEvent(str, Enum):
    """Reasoning stream events - 9 result events.

    Pipeline events (always emitted):
    - THOUGHT_START: Thought begins processing
    - SNAPSHOT_AND_CONTEXT: System snapshot + gathered context
    - DMA_RESULTS: the first pass's results (PDMA; IDMA has its own event)
    - IDMA_RESULT: Intuition DMA fragility check
    - ASPDMA_RESULT: Selected action + rationale
    - CONSCIENCE_RESULT: Conscience evaluation + final action
    - ACTION_RESULT: Action execution outcome + audit trail

    Sub-pipeline events:
    - LLM_CALL: Per-provider-call observation. Emitted by LLMBus._execute_llm_call
      after every individual LLM invocation (success or failure). Multiple LLM_CALL
      events fire under each pipeline event (one per call the DMA / ASPDMA /
      conscience handler issues). This is the level needed to debug tail latency
      and per-call failure modes that thought-level aggregates hide.
      See FSD/TRACE_EVENT_LOG_PERSISTENCE.md §5.2.

    Optional events (emitted when applicable):
    - TSASPDMA_RESULT: Tool-Specific ASPDMA (emitted when TOOL action selected)
    """

    THOUGHT_START = "thought_start"  # 0) Thought begins processing - metadata and content
    SNAPSHOT_AND_CONTEXT = "snapshot_and_context"  # 1) System snapshot + gathered context
    DMA_RESULTS = "dma_results"  # 2) the first pass's results (PDMA; IDMA has its own event)
    IDMA_RESULT = "idma_result"  # 3) Intuition DMA fragility check (always emitted)
    ASPDMA_RESULT = "aspdma_result"  # 4) Selected action + rationale
    TSASPDMA_RESULT = "tsaspdma_result"  # 4.5a) DEPRECATED: Tool-Specific ASPDMA legacy event
    # Kept emitting alongside VERB_SECOND_PASS_RESULT during the
    # transition window per FSD/TRACE_EVENT_LOG_PERSISTENCE.md §10
    # phase 0 gate. Remove after lens stops reading it.
    VERB_SECOND_PASS_RESULT = "verb_second_pass_result"  # 4.5) Generic verb-specific second pass
    # (FSD/TRACE_EVENT_LOG_PERSISTENCE.md §4). Replaces per-verb
    # event types — single event with `verb` discriminator and
    # verb-specific data so future verbs (MEMORIZE, OBSERVE, ...)
    # adding a second pass don't multiply the schema. Currently
    # fires for TOOL (replaces TSASPDMA_RESULT) and DEFER
    # (closes the existing no-event asymmetry on DSASPDMA).
    CONSCIENCE_RESULT = "conscience_result"  # 5) Conscience evaluation + final action
    ACTION_RESULT = "action_result"  # 6) Action execution outcome + audit trail
    LLM_CALL = "llm_call"  # *) Per-provider-call observation (every LLM invocation, success+failure)


class StepDuration(str, Enum):
    """How long to wait before building the round queue."""

    IMMEDIATE = "immediate"  # 10 seconds
    SHORT = "short"  # 20 seconds
    NORMAL = "normal"  # 30 seconds
    LONG = "long"  # 60 seconds


# Map durations to seconds
STEP_DURATION_SECONDS = {
    StepDuration.IMMEDIATE: 10.0,
    StepDuration.SHORT: 20.0,
    StepDuration.NORMAL: 30.0,
    StepDuration.LONG: 60.0,
}


class CircuitBreakerState(str, Enum):
    """States of a circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerStatus(BaseModel):
    """Status information for a circuit breaker."""

    model_config = ConfigDict(defer_build=True)

    state: CircuitBreakerState = Field(..., description="Current state of the circuit breaker")
    failure_count: int = Field(0, description="Number of consecutive failures")
    last_failure_time: Optional[datetime] = Field(None, description="Time of last failure")
    last_success_time: Optional[datetime] = Field(None, description="Time of last success")
    half_open_retry_time: Optional[datetime] = Field(None, description="When to retry in half-open state")
    trip_threshold: int = Field(5, description="Number of failures before tripping")
    reset_timeout_seconds: float = Field(60.0, description="Seconds before attempting reset")
    service_name: str = Field(..., description="Name of the service this breaker protects")


class TraceContext(BaseModel):
    """OTLP-compatible trace context for step correlation."""

    model_config = ConfigDict(defer_build=True)

    trace_id: str = Field(..., description="Unique trace identifier")
    span_id: str = Field(..., description="Unique span identifier")
    parent_span_id: Optional[str] = Field(None, description="Parent span identifier")
    span_name: str = Field(..., description="Human-readable span name")
    operation_name: str = Field(..., description="Operation name for tracing")
    start_time_ns: int = Field(..., description="Start time in nanoseconds")
    end_time_ns: int = Field(..., description="End time in nanoseconds")
    duration_ns: int = Field(..., description="Duration in nanoseconds")
    span_kind: str = Field("internal", description="Span kind (internal, server, client, etc.)")


class SpanAttribute(BaseModel):
    """OTLP-compatible span attribute."""

    model_config = ConfigDict(defer_build=True)

    key: str = Field(..., description="Attribute key")
    value: JSONDict = Field(
        ..., description="Attribute value in OTLP format"
    )  # OTLP standard requires JSON-compatible dict


class ConfigValueMap(ConfigDictMixin, BaseModel):
    """Typed map for configuration values."""

    model_config = ConfigDict(defer_build=True)

    configs: ConfigMapping = Field(default_factory=dict, description="Configuration key-value pairs with typed values")

    def items(self) -> List[ConfigItem]:
        """Get all key-value pairs."""
        return list(self.configs.items())

    def values(self) -> List[ConfigValue]:
        """Get all configuration values."""
        return list(self.configs.values())


class TaskSelectionCriteria(ConfigDictMixin, BaseModel):
    """Criteria used for task selection in processing rounds."""

    model_config = ConfigDict(defer_build=True)

    max_priority: Optional[int] = Field(None, description="Maximum priority threshold")
    min_priority: Optional[int] = Field(None, description="Minimum priority threshold")
    max_age_hours: Optional[float] = Field(None, description="Maximum age in hours")
    channel_filter: Optional[str] = Field(None, description="Channel ID filter")
    task_type_filter: Optional[str] = Field(None, description="Task type filter")
    exclude_failed: bool = Field(True, description="Whether to exclude previously failed tasks")
    max_retry_count: int = Field(3, description="Maximum retry count for tasks")
    user_id_filter: Optional[str] = Field(None, description="User ID filter")
    batch_size: int = Field(10, description="Maximum number of tasks to select")
    configs: ConfigMapping = Field(
        default_factory=dict, description="Additional configuration key-value pairs with typed values"
    )

    def items(self) -> List[ConfigItem]:
        """Get all key-value pairs."""
        return list(self.configs.items())


class ServiceProviderUpdate(BaseModel):
    """Details of a service provider update."""

    model_config = ConfigDict(defer_build=True)

    service_type: str = Field(..., description="Type of service")
    old_priority: str = Field(..., description="Previous priority")
    new_priority: str = Field(..., description="New priority")
    old_priority_group: int = Field(..., description="Previous priority group")
    new_priority_group: int = Field(..., description="New priority group")
    old_strategy: str = Field(..., description="Previous selection strategy")
    new_strategy: str = Field(..., description="New selection strategy")


class ServicePriorityUpdateResponse(BaseModel):
    """Response from service priority update operation."""

    model_config = ConfigDict(defer_build=True)

    success: bool = Field(..., description="Whether the update succeeded")
    message: Optional[str] = Field(None, description="Success or error message")
    provider_name: str = Field(..., description="Name of the service provider")
    changes: Optional[ServiceProviderUpdate] = Field(None, description="Details of changes made")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    error: Optional[str] = Field(None, description="Error message if operation failed")


class CircuitBreakerResetResponse(BaseModel):
    """Response from circuit breaker reset operation."""

    model_config = ConfigDict(defer_build=True)

    success: bool = Field(..., description="Whether the reset succeeded")
    message: str = Field(..., description="Operation result message")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    service_type: Optional[str] = Field(None, description="Service type if specified")
    reset_count: Optional[int] = Field(None, description="Number of breakers reset")
    error: Optional[str] = Field(None, description="Error message if operation failed")


class ServiceProviderInfo(BaseModel):
    """Information about a registered service provider."""

    model_config = ConfigDict(defer_build=True)

    name: str = Field(..., description="Provider name")
    priority: str = Field(..., description="Priority level name")
    priority_group: int = Field(..., description="Priority group number")
    strategy: str = Field(..., description="Selection strategy")
    capabilities: Optional[ConfigMapping] = Field(None, description="Provider capabilities")
    metadata: Optional[ConfigMapping] = Field(None, description="Provider metadata")
    circuit_breaker_state: Optional[str] = Field(None, description="Circuit breaker state if available")


class ServiceRegistryInfoResponse(BaseModel):
    """Enhanced service registry information response."""

    model_config = ConfigDict(defer_build=True)

    total_services: int = Field(0, description="Total registered services")
    services_by_type: Dict[str, int] = Field(default_factory=dict, description="Count by service type")
    handlers: Dict[str, Dict[str, List[ServiceProviderInfo]]] = Field(
        default_factory=dict, description="Handlers and their services with details"
    )
    global_services: Optional[Dict[str, List[ServiceProviderInfo]]] = Field(
        None, description="Global services not tied to specific handlers"
    )
    healthy_services: int = Field(0, description="Number of healthy services")
    circuit_breaker_states: Dict[str, str] = Field(
        default_factory=dict, description="Circuit breaker states by service"
    )
    error: Optional[str] = Field(None, description="Error message if query failed")


class ConfigBackupData(BaseModel):
    """Data structure for configuration backups."""

    model_config = ConfigDict(defer_build=True)

    configs: ConfigMapping = Field(..., description="Backed up configuration values")
    backup_timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), description="When the backup was created"
    )
    backup_version: str = Field(..., description="Version of the configuration")
    backup_by: str = Field("RuntimeControlService", description="Who created the backup")

    def to_config_value(self) -> SerializedModel:
        """Convert to a format suitable for storage as a config value."""
        return {
            "configs": self.configs,
            "backup_timestamp": self.backup_timestamp.isoformat(),
            "backup_version": self.backup_version,
            "backup_by": self.backup_by,
        }

    @classmethod
    def from_config_value(cls, data: SerializedModel) -> "ConfigBackupData":
        """Create from a stored config value."""
        return cls(
            configs=data.get("configs", {}),
            backup_timestamp=datetime.fromisoformat(data["backup_timestamp"]),
            backup_version=data["backup_version"],
            backup_by=data.get("backup_by", "RuntimeControlService"),
        )


class QueueItemStatusReport(BaseModel):
    """
    Status report for a queue item.
    Used for runtime control service to report queue status.

    Note: This is distinct from ProcessingQueueItem in logic/processors/support/processing_queue.py
    which is the actual queue item used for thought processing.
    """

    model_config = ConfigDict(defer_build=True)

    item_id: str = Field(..., description="Unique identifier for the queue item")
    item_type: str = Field(..., description="Type of item (e.g., thought, task, message)")
    priority: int = Field(0, description="Processing priority (higher = more urgent)")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: Optional[datetime] = Field(None, description="When processing started")
    status: str = Field("pending", description="Item status: pending, processing, completed, failed")
    source: Optional[str] = Field(None, description="Source of the queue item")
    metadata: Dict[str, str | int | float | bool] = Field(default_factory=dict, description="Additional item metadata")


class QueuedThought(BaseModel):
    """A thought queued for processing in the next round."""

    model_config = ConfigDict(defer_build=True)

    thought_id: str = Field(..., description="Unique thought ID")
    thought_type: str = Field(..., description="Type of thought")
    source_task_id: str = Field(..., description="Source task ID")
    task_description: str = Field(..., description="Task description")
    created_at: datetime = Field(..., description="When thought was created")
    priority: int = Field(0, description="Processing priority")
    status: str = Field(..., description="Current status")


class QueuedTask(BaseModel):
    """A task that may generate thoughts."""

    model_config = ConfigDict(defer_build=True)

    task_id: str = Field(..., description="Unique task ID")
    description: str = Field(..., description="Task description")
    status: str = Field(..., description="Task status")
    channel_id: str = Field(..., description="Source channel")
    created_at: datetime = Field(..., description="When task was created")
    thoughts_generated: int = Field(0, description="Number of thoughts generated")


class ThoughtInPipeline(BaseModel):
    """Tracks a thought's position in the processing pipeline."""

    model_config = ConfigDict(defer_build=True)

    thought_id: str = Field(..., description="Unique thought ID")
    task_id: str = Field(..., description="Source task ID")
    thought_type: str = Field(..., description="Type of thought")
    current_step: StepPoint = Field(..., description="Current step point in pipeline")
    last_completed_step: Optional[StepPoint] = Field(None, description="Last completed step point")
    entered_step_at: datetime = Field(..., description="When thought entered current step")
    processing_time_ms: float = Field(0.0, description="Total processing time so far")

    # Data accumulated at each step - using existing schemas
    context_built: Optional[DMAContext] = Field(None, description="Context built for DMAs")
    ethical_dma: Optional[EthicalDMAResult] = Field(None, description="Ethical DMA result")
    aspdma_result: Optional[ActionSelectionDMAResult] = Field(None, description="ASPDMA result")
    conscience_results: Optional[List[ConscienceResult]] = Field(None, description="Conscience evaluations")
    selected_action: Optional[str] = Field(None, description="Final selected action")
    handler_result: Optional[HandlerResult] = Field(None, description="Handler execution result")
    bus_operations: Optional[List[str]] = Field(None, description="Bus operations performed")

    # Tracking recursion
    is_recursive: bool = Field(False, description="Whether in recursive ASPDMA")
    recursion_count: int = Field(0, description="Number of ASPDMA recursions")


def _create_empty_pipeline_steps() -> Dict[str, List["ThoughtInPipeline"]]:
    """Create empty pipeline step dictionary with proper typing."""
    return {step.value: [] for step in StepPoint}


class PipelineState(BaseModel):
    """Complete state of the processing pipeline."""

    model_config = ConfigDict(defer_build=True)

    is_paused: bool = Field(False, description="Whether pipeline is paused")
    current_round: int = Field(0, description="Current processing round")

    # Thoughts at each step point
    thoughts_by_step: Dict[str, List[ThoughtInPipeline]] = Field(
        default_factory=_create_empty_pipeline_steps,
        description="Thoughts grouped by their current step point",
    )

    # Queues
    task_queue: List[QueuedTask] = Field(default_factory=list, description="Tasks waiting to generate thoughts")
    thought_queue: List[QueuedThought] = Field(default_factory=list, description="Thoughts waiting to enter pipeline")

    # Metrics
    total_thoughts_processed: int = Field(0, description="Total thoughts processed")
    total_thoughts_in_flight: int = Field(0, description="Thoughts currently in pipeline")

    def get_thoughts_at_step(self, step: StepPoint) -> List[ThoughtInPipeline]:
        """Get all thoughts at a specific step point."""
        return self.thoughts_by_step.get(step.value, [])

    def move_thought(self, thought_id: str, from_step: StepPoint, to_step: StepPoint) -> bool:
        """Move a thought from one step to another."""
        from_list = self.thoughts_by_step.get(from_step.value, [])
        thought = next((t for t in from_list if t.thought_id == thought_id), None)
        if thought:
            from_list.remove(thought)
            thought.current_step = to_step
            thought.entered_step_at = datetime.now(timezone.utc)
            self.thoughts_by_step.setdefault(to_step.value, []).append(thought)
            return True
        return False

    def get_next_step(self, current_step: StepPoint) -> Optional[StepPoint]:
        """Get the next step in the pipeline."""
        steps = list(StepPoint)
        try:
            current_idx = steps.index(current_step)
            if current_idx < len(steps) - 1:
                return steps[current_idx + 1]
        except ValueError:
            pass
        return None


class ThoughtProcessingResult(BaseModel):
    """Result from processing a thought through the full pipeline."""

    model_config = ConfigDict(defer_build=True)

    thought_id: str = Field(..., description="Unique thought ID")
    task_id: str = Field(..., description="Source task ID")
    thought_type: str = Field(..., description="Type of thought")

    # Handler execution result
    handler_type: str = Field(..., description="Handler that processed the action")
    handler_success: bool = Field(..., description="Whether handler succeeded")
    handler_message: Optional[str] = Field(None, description="Handler result message")
    handler_error: Optional[str] = Field(None, description="Handler error if failed")

    # Bus operations performed
    bus_operations: List[str] = Field(
        default_factory=list, description="Bus operations performed (e.g., 'memory_stored', 'message_sent')"
    )

    # Timing
    total_processing_time_ms: float = Field(..., description="Total processing time")
    dma_time_ms: Optional[float] = Field(None, description="DMA processing time")
    conscience_time_ms: Optional[float] = Field(None, description="Conscience processing time")
    handler_time_ms: Optional[float] = Field(None, description="Handler execution time")

    # Final status
    final_status: str = Field(..., description="Final thought status")

    # Tasks selected for processing
    tasks_to_process: List[QueuedTask] = Field(
        default_factory=list, description="Tasks selected for thought generation"
    )

    # Tasks deferred or skipped
    tasks_deferred: List[Dict[str, str]] = Field(default_factory=list, description="Tasks deferred with reasons")

    # Selection criteria used
    selection_criteria: TaskSelectionCriteria = Field(
        default_factory=TaskSelectionCriteria,
        description="Criteria used to select tasks (priority, age, channel, etc.)",
    )

    # Metrics
    total_pending_tasks: int = Field(0)
    total_active_tasks: int = Field(0)
    tasks_selected_count: int = Field(0)
    processing_time_ms: float = Field(0.0)

    error: Optional[str] = Field(None)


class StepResultStartRound(BaseModel):
    """Result from START_ROUND step - moves thoughts from PENDING to PROCESSING."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.START_ROUND)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    # Round start specific data
    thoughts_processed: int = Field(..., description="Number of thoughts processed in this step")
    round_started: bool = Field(..., description="Whether round was successfully started")

    error: Optional[str] = Field(None)


class StepResultGatherContext(BaseModel):
    """Result from GATHER_CONTEXT step - builds context for DMA processing."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.GATHER_CONTEXT)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    # Additional context-specific fields
    context_size: Optional[int] = Field(None, description="Number of context items gathered")
    summary: Optional[str] = Field(None, description="Summary of context gathering process")
    thought_content: Optional[str] = Field(None, description="Content of the thought")
    thought_type: str = Field(default="standard", description="Type of thought being processed")

    error: Optional[str] = Field(None)


class StepResultPerformDMAs(BaseModel):
    """Result from PERFORM_DMAS step - parallel execution of base DMAs."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.PERFORM_DMAS)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    context: str = Field(..., description="Thought context from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


# Using the existing ConscienceResult schema instead of creating ConscienceEvaluation


class StepResultPerformASPDMA(BaseModel):
    """Result from PERFORM_ASPDMA step - action selection DMA execution."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.PERFORM_ASPDMA)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    dma_results: Optional[str] = Field(None, description="DMA results from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


class StepResultConscienceExecution(BaseModel):
    """Result from CONSCIENCE_EXECUTION step - parallel conscience checks."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.CONSCIENCE_EXECUTION)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    selected_action: str = Field(..., description="Selected action from SUT")
    action_result: Optional[str] = Field(None, description="Action result from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


class StepResultRecursiveASPDMA(BaseModel):
    """Result from RECURSIVE_ASPDMA step - retry after conscience failure."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.RECURSIVE_ASPDMA)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    retry_reason: str = Field(..., description="Retry reason from SUT")
    original_action: str = Field(..., description="Original action from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


class StepResultRecursiveConscience(BaseModel):
    """Result from RECURSIVE_CONSCIENCE step - recheck after recursive ASPDMA."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.RECURSIVE_CONSCIENCE)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    retry_action: str = Field(..., description="Retry action from SUT")
    retry_result: Optional[str] = Field(None, description="Retry result from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


class StepResultFinalizeAction(BaseModel):
    """Result from FINALIZE_ACTION step - final action determined."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.FINALIZE_ACTION)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: str = Field(..., description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    selected_action: str = Field(..., description="Selected action from SUT")
    conscience_passed: bool = Field(..., description=DESC_CONSCIENCE_PASSED)
    conscience_override_reason: Optional[str] = Field(None, description=DESC_CONSCIENCE_OVERRIDE_REASON)
    epistemic_data: EpistemicData = Field(..., description="Rich conscience evaluation data")
    processing_time_ms: float = Field(..., description="Processing time from SUT")

    error: Optional[str] = Field(None)


class StepResultPerformAction(BaseModel):
    """Result from PERFORM_ACTION step - action dispatch begins."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.PERFORM_ACTION)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: Optional[str] = Field(None, description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    selected_action: str = Field(..., description="Selected action from SUT")
    action_parameters: Optional[str] = Field(None, description="Action parameters from SUT")
    dispatch_context: str = Field(..., description="Dispatch context from SUT")

    error: Optional[str] = Field(None)


class StepResultActionComplete(BaseModel):
    """Result from ACTION_COMPLETE step - action execution completed with audit trail."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.ACTION_COMPLETE)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: Optional[str] = Field(None, description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    action_executed: str = Field(..., description="Action executed from SUT")
    dispatch_success: bool = Field(..., description="Dispatch success from SUT")
    execution_time_ms: float = Field(..., description="Execution time from SUT")
    handler_completed: bool = Field(..., description="Handler completed from SUT")
    follow_up_processing_pending: bool = Field(..., description="Follow-up processing pending from SUT")
    audit_entry_id: Optional[str] = Field(None, description="ID of audit entry for this action")
    audit_sequence_number: Optional[int] = Field(None, description=DESC_AUDIT_SEQUENCE)
    audit_entry_hash: Optional[str] = Field(None, description=DESC_AUDIT_HASH)
    audit_signature: Optional[str] = Field(None, description=DESC_AUDIT_SIGNATURE)


class StepResultRoundComplete(BaseModel):
    """Result from ROUND_COMPLETE step - processing round completed."""

    model_config = ConfigDict(defer_build=True)

    step_point: StepPoint = Field(StepPoint.ROUND_COMPLETE)
    success: bool = Field(..., description="Whether step succeeded")

    # EXACT data from SUT step_data dict
    timestamp: Optional[str] = Field(None, description="Timestamp from SUT")
    thought_id: str = Field(..., description="Thought ID from SUT")
    task_id: Optional[str] = Field(None, description="Task ID from SUT")
    processing_time_ms: float = Field(..., description="Processing time from SUT")
    round_status: str = Field(..., description="Round completion status from SUT")
    thoughts_processed: int = Field(..., description="Number of thoughts processed from SUT")

    error: Optional[str] = Field(None)


# Union type for all step results
StepResultUnion = (
    StepResultGatherContext
    | StepResultPerformDMAs
    | StepResultPerformASPDMA
    | StepResultConscienceExecution
    | StepResultRecursiveASPDMA
    | StepResultRecursiveConscience
    | StepResultFinalizeAction
    | StepResultPerformAction
    | StepResultActionComplete
)


# Step Data Schemas for type-safe step processing


DESC_ACTION_SHA256 = "Digest of {action, parameters} as it left this stage (logic/utils/action_digest.py)"


class BaseStepData(BaseModel):
    """Base step data with common fields for all steps."""

    model_config = ConfigDict(defer_build=True)

    timestamp: str = Field(..., description="ISO timestamp when step started")
    thought_id: str = Field(..., description="Unique thought identifier")
    task_id: Optional[str] = Field(None, description="Source task identifier")
    processing_time_ms: float = Field(..., description="Step processing time in milliseconds")
    success: bool = Field(True, description="Whether step completed successfully")
    error: Optional[str] = Field(None, description="Error message if step failed")


class StartRoundStepData(BaseStepData):
    """Step data for START_ROUND step."""

    thoughts_processed: int = Field(..., description="Number of thoughts to process in round")
    round_started: bool = Field(True, description="Round initiation flag")


class GatherContextStepData(BaseStepData):
    """Step data for GATHER_CONTEXT step."""

    context: str = Field(..., description="Built context data for DMA processing")


class PerformDMAsStepData(BaseStepData):
    """Step data for PERFORM_DMAS step."""

    dma_results: str = Field(..., description="Results from DMA processing")
    context: str = Field(..., description="Initial context for DMA processing")


class PerformASPDMAStepData(BaseStepData):
    """Step data for PERFORM_ASPDMA step."""

    selected_action: str = Field(..., description="Action selected by ASPDMA")
    action_rationale: str = Field(..., description="Rationale for action selection")
    dma_results: Optional[str] = Field(None, description="DMA results string summary from previous PERFORM_DMAS step")
    dma_results_obj: Optional[Any] = Field(None, description="Concrete InitialDMAResults object from PERFORM_DMAS step")


class ConscienceExecutionStepData(BaseStepData):
    """Step data for CONSCIENCE_EXECUTION step."""

    selected_action: str = Field(..., description="Final action after conscience check")
    action_rationale: str = Field(..., description="Rationale for the final action (REQUIRED)")
    conscience_passed: bool = Field(..., description="Whether conscience validation passed")
    action_result: str = Field(..., description="Complete action result")
    override_reason: Optional[str] = Field(None, description="Reason for conscience override if failed")
    conscience_result: ConscienceResult = Field(..., description="Complete conscience evaluation result")
    aspdma_prompt: Optional[str] = Field(None, description="User prompt passed to ASPDMA for debugging")
    aspdma_system_prompt: Optional[str] = Field(
        None, description="System prompt passed to ASPDMA (CORE IDENTITY, amendments, WA approval)"
    )
    selected_action_sha256: Optional[str] = Field(None, description=DESC_ACTION_SHA256)
    aspdma_evaluation_time_ms: Optional[float] = Field(
        None, description="The drafter's own model call in milliseconds (None when no model call produced the action)"
    )
    aspdma_converted_from: Optional[str] = Field(
        None, description="The action the drafter chose, when the engine replaced it before review (e.g. speak)"
    )
    aspdma_conversion_reason: Optional[str] = Field(
        None, description="Why the engine replaced the drafter's action (ActionConversionReason value)"
    )


class RecursiveASPDMAStepData(BaseStepData):
    """Step data for RECURSIVE_ASPDMA step."""

    retry_reason: str = Field(..., description="Reason for recursive ASPDMA execution")
    original_action: str = Field(..., description="Original action that was retried")


class RecursiveConscienceStepData(BaseStepData):
    """Step data for RECURSIVE_CONSCIENCE step."""

    retry_action: str = Field(..., description="Action being retried through conscience")
    retry_result: str = Field(..., description="Result of recursive conscience check")


class FinalizeActionStepData(BaseStepData):
    """Step data for FINALIZE_ACTION step with all 6 conscience results.

    Captures results from:
    - Bypass Guardrails (ALL actions): UpdatedStatus, ThoughtDepth
    - Ethical Faculties (non-exempt): Entropy, Coherence, OptimizationVeto, EpistemicHumility
    """

    selected_action: str = Field(..., description="Final selected action")
    conscience_passed: bool = Field(..., description="Whether conscience checks passed")
    is_recursive: bool = Field(False, description="Whether the pass reported judged a retry's draft")
    judged_action_sha256: Optional[str] = Field(None, description="Digest of the action the checks were given")
    final_action_sha256: Optional[str] = Field(None, description="Digest of the action after the checks")
    conscience_override_reason: Optional[str] = Field(None, description="Reason if conscience overrode action")
    epistemic_data: EpistemicData = Field(..., description="Rich conscience evaluation data from all checks")

    # Exempt actions flag (RECALL, TASK_COMPLETE, OBSERVE, DEFER, REJECT skip ethical faculties)
    ethical_faculties_skipped: Optional[bool] = Field(
        None, description="Whether ethical faculties were skipped due to exempt action type"
    )

    # === BYPASS GUARDRAIL 1: Updated Status Conscience ===
    updated_status_detected: Optional[bool] = Field(
        None, description="Whether UpdatedStatusConscience detected new information during task processing"
    )
    updated_status_content: Optional[str] = Field(None, description="Content of new observation if detected")

    # === BYPASS GUARDRAIL 2: Thought Depth Conscience ===
    thought_depth_triggered: Optional[bool] = Field(
        None, description="Whether ThoughtDepthGuardrail forced DEFER due to max depth"
    )
    thought_depth_current: Optional[int] = Field(None, description="Current thought depth when evaluated")
    thought_depth_max: Optional[int] = Field(None, description="Maximum allowed thought depth")

    # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md): each shard's answer, the rules IRIS-G judged,
    # and every slot's outcome. Their text (reasons, quotes, readings) can carry the very detail a rule forbids.
    voice_check: Optional[VoiceResult] = Field(None, description="IRIS-V's answer")
    governance_record_check: Optional[GovernanceRecordResult] = Field(None, description="IRIS-G record-and-authority answer")
    governance_rule_checks: List[GovernanceRuleCheck] = Field(default_factory=list, description="IRIS-G's answer per rule")
    governance_rules_in_force: Optional[int] = Field(None, description="Rules in force when IRIS-G ran")
    fidelity_check: Optional[FidelityResult] = Field(None, description="IRIS-F's answer")
    shard_outcomes: List[SlotOutcome] = Field(default_factory=list, description="Every shard slot's outcome")


class PerformActionStepData(BaseStepData):
    """Step data for PERFORM_ACTION step."""

    selected_action: str = Field(..., description="Action being performed")
    action_parameters: str = Field("None", description="Parameters for action execution")
    dispatch_context: str = Field("{}", description="Context for action dispatch")


class ActionCompleteStepData(BaseStepData):
    """Step data for ACTION_COMPLETE step with audit trail and resource usage information.

    """

    action_executed: str = Field(..., description="Action that was executed")
    action_parameters: Dict[str, Any] = Field(default_factory=dict, description=DESC_ACTION_PARAMETERS)
    executed_action_sha256: Optional[str] = Field(None, description="Digest of the action as dispatched")
    effect_refs: List[EffectRef] = Field(default_factory=list, description="External effects the action produced")
    parameter_sources: Dict[str, ParameterSource] = Field(
        default_factory=dict, description="Which stage set each executed parameter (names only)"
    )
    dispatch_success: bool = Field(..., description="Whether action dispatch succeeded")
    handler_completed: bool = Field(..., description="Whether action handler completed")
    follow_up_processing_pending: bool = Field(False, description="Whether follow-up processing needed")
    follow_up_thought_id: Optional[str] = Field(None, description="ID of follow-up thought if created")
    execution_time_ms: float = Field(0.0, description="Action execution time")
    audit_entry_id: str = Field(..., description="ID of audit entry created for this action (REQUIRED)")
    audit_sequence_number: int = Field(..., description="Sequence number in audit hash chain (REQUIRED)")
    audit_entry_hash: str = Field(..., description="Hash of audit entry - tamper-evident (REQUIRED)")
    audit_signature: str = Field(..., description="Cryptographic signature of audit entry (REQUIRED)")
    task_status_after: Optional[str] = Field(
        None, description="The task's status once the handler returned; None when it could not be read"
    )
    task_thought_ids: Optional[List[str]] = Field(
        None,
        description="When the handler left the task COMPLETED, REJECTED or DEFERRED: the ids of every thought of "
        "the task in the store, oldest first; None otherwise or when unreadable (crc-v1e section 8.2)",
    )
    requester_subject_id: Optional[str] = Field(
        None, description="The requester's verified subject id; None when nobody requested the task"
    )
    requester_is_owner: Optional[bool] = Field(
        None, description="Whether the requester is the node's named owner; None when the owner could not be read"
    )
    released_by_conscience: bool = Field(
        False, description="The executed action is the one a conscience pass judged and passed"
    )

    # Resource usage (queried from telemetry by thought_id)
    tokens_total: int = Field(0, description="Total tokens used (query telemetry by thought_id)")
    tokens_input: int = Field(0, description="Input tokens (query telemetry by thought_id)")
    tokens_output: int = Field(0, description="Output tokens (query telemetry by thought_id)")
    cost_cents: float = Field(0.0, description="Cost in USD cents (query telemetry by thought_id)")
    carbon_grams: float = Field(0.0, description="CO2 emissions in grams (query telemetry by thought_id)")
    energy_mwh: float = Field(0.0, description="Energy in milliwatt-hours (query telemetry by thought_id)")
    llm_calls: int = Field(0, description="Number of LLM calls (query telemetry by thought_id)")
    models_used: List[str] = Field(default_factory=list, description="Models used (query telemetry by thought_id)")
    api_bases_used: List[str] = Field(
        default_factory=list, description="API base URLs used (query telemetry by thought_id)"
    )


class RequesterFacts(BaseModel):
    """Who asked for the task an action ran under, and whether the consciences released that action.

    The engine's facts behind ACTION_RESULT's ``requester_kind``, ``requester_id`` and ``benefit_exchanged``
    (trace format 4.0.0). Read once per dispatch (``handlers/requester.py``); every default is the reading that
    claims nothing.
    """

    model_config = ConfigDict(frozen=True, defer_build=True)

    subject_id: Optional[str] = Field(
        None, description="The requester's verified subject id; None when nobody requested the task"
    )
    is_owner: Optional[bool] = Field(
        None, description="Whether that subject is the node's named owner; None when the owner could not be read"
    )
    released_by_conscience: bool = Field(
        False, description="The dispatched action is the one a conscience pass judged, and that pass passed it"
    )


class ActionResponse(BaseModel):
    """Typed response from action dispatch."""

    model_config = ConfigDict(defer_build=True)

    success: bool = Field(..., description="Whether action dispatch succeeded")
    handler: str = Field(..., description="Handler that executed the action")
    action_type: str = Field(..., description="Type of action executed")
    follow_up_thought_id: Optional[str] = Field(None, description="ID of follow-up thought if created")
    execution_time_ms: float = Field(0.0, description="Action execution time in milliseconds")
    # Action parameters (captures content for SPEAK, tool params, etc.)
    action_parameters: Dict[str, Any] = Field(default_factory=dict, description=DESC_ACTION_PARAMETERS)

    effect_refs: List[EffectRef] = Field(default_factory=list, description="External effects the action produced")
    parameter_sources: Dict[str, ParameterSource] = Field(
        default_factory=dict, description="Which stage set each executed parameter (names only)"
    )
    executed_action_sha256: Optional[str] = Field(
        None, description="Digest of the dispatched action, over the same model the earlier stages hashed"
    )
    # Audit trail data (REQUIRED) from AuditEntryResult
    audit_data: AuditEntryResult = Field(..., description="Audit entry with hash chain data (REQUIRED)")
    # Why the act did not run, when it was refused before the handler (e.g.
    # `accord_halt_in_effect:<invocation_id>`). Carried onto ACTION_RESULT.error.
    error: Optional[str] = Field(None, description="Refusal or failure reason, when the act did not run")
    task_status_after: Optional[str] = Field(
        None, description="The task's status once the handler returned; None when it could not be read"
    )
    task_thought_ids: Optional[List[str]] = Field(
        None,
        description="When the handler left the task COMPLETED, REJECTED or DEFERRED: the ids of every thought of "
        "the task in the store, oldest first; None otherwise or when unreadable (crc-v1e section 8.2)",
    )
    requester: RequesterFacts = Field(
        default_factory=RequesterFacts, description="Who asked for the task, and whether the consciences released it"
    )


class RoundCompleteStepData(BaseStepData):
    """Step data for ROUND_COMPLETE step."""

    round_status: str = Field("completed", description="Status of completed round")
    thoughts_processed: int = Field(..., description="Number of thoughts processed in round")


# Union type for all step data
StepDataUnion = (
    StartRoundStepData
    | GatherContextStepData
    | PerformDMAsStepData
    | PerformASPDMAStepData
    | ConscienceExecutionStepData
    | RecursiveASPDMAStepData
    | RecursiveConscienceStepData
    | FinalizeActionStepData
    | PerformActionStepData
    | ActionCompleteStepData
    | RoundCompleteStepData
)


class StepResultData(BaseModel):
    """Complete step result data structure for streaming."""

    model_config = ConfigDict(defer_build=True)

    step_point: str = Field(..., description="Step point name")
    success: bool = Field(True, description="Whether step succeeded")
    processing_time_ms: float = Field(0.0, description="Step processing time")
    thought_id: str = Field("", description="Thought identifier")
    task_id: str = Field("", description="Task identifier")
    step_data: StepDataUnion = Field(..., description="Typed step data")
    trace_context: TraceContext = Field(..., description="OTLP trace context")
    span_attributes: List[SpanAttribute] = Field(..., description="OTLP span attributes")
    otlp_compatible: bool = Field(True, description="OTLP compatibility flag")


class StepExecutionResult(BaseModel):
    """Result from executing a single step for a paused thought."""

    model_config = ConfigDict(defer_build=True)

    success: bool = Field(..., description="Whether step execution succeeded")
    thought_id: str = Field(..., description="Thought identifier")
    message: Optional[str] = Field(None, description="Success message")
    error: Optional[str] = Field(None, description="Error message if failed")


class AllStepsExecutionResult(BaseModel):
    """Result from executing steps for all paused thoughts."""

    model_config = ConfigDict(defer_build=True)

    success: bool = Field(..., description="Whether execution succeeded")
    thoughts_advanced: int = Field(0, description="Number of thoughts advanced")
    message: Optional[str] = Field(None, description="Result message")
    error: Optional[str] = Field(None, description="Error message if failed")


# ============================================================================
# Simplified Reasoning Stream Event Results (6 clear events, no UI metadata)
# ============================================================================


class ThoughtStartEvent(BaseModel):
    """Event 0: Thought begins processing - thought and task metadata (START_ROUND step)."""

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.THOUGHT_START)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: str = Field(..., description="Source task identifier")
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # Thought metadata
    thought_type: str = Field(..., description="Type of thought (standard, pondering, etc)")
    thought_content: str = Field(..., description="Thought content/reasoning")
    thought_status: str = Field(..., description="Current thought status")
    round_number: int = Field(..., description="Processing round")
    thought_depth: int = Field(0, description="Pondering depth if applicable")
    parent_thought_id: Optional[str] = Field(None, description="Parent thought if pondering")

    # Task metadata (context for the thought)
    task_description: str = Field(..., description="What needs to be done")
    task_priority: int = Field(..., description="Priority 0-10")
    channel_id: str = Field(..., description="Channel where task originated")
    updated_info_available: bool = Field(False, description="Whether task has updated information")

    # The boot this thought ran in (logic/runtime/boot_record.py): fixed for the life of one process.
    runtime_instance_id: Optional[str] = Field(None, description="Random id of this process's boot")
    identity_profile_sha256: Optional[str] = Field(None, description="Identity profile digest verified at boot")
    identity_profile_status: Optional[str] = Field(None, description="Result of the boot-time profile check")


class SnapshotAndContextResult(BaseModel):
    """Event 1: System snapshot (GATHER_CONTEXT step).

    The system_snapshot field contains all context data in structured form.
    The redundant context string field has been removed to eliminate duplication.
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.SNAPSHOT_AND_CONTEXT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # System snapshot - contains all context data
    system_snapshot: SystemSnapshot = Field(..., description="Current system state with all context data")


class DMAResultsEvent(BaseModel):
    """Event 2: Results from all 4 DMA perspectives (PERFORM_DMAS step)."""

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.DMA_RESULTS)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # DMA results - strongly typed (IDMA is streamed separately as IDMA_RESULT event).
    pdma: EthicalDMAResult = Field(..., description="Ethical Perspective DMA result (PDMA): the weighing, no action")
    # Note: IDMA moved to separate IDMAResultEvent (v1.9.3) for independent streaming

    # User prompts passed to each DMA (for debugging/transparency)
    pdma_prompt: Optional[str] = Field(None, description="User prompt passed to PDMA")
    # Note: idma_prompt is in IDMAResultEvent

    # System prompts passed to each DMA (for debugging format instructions)
    pdma_system_prompt: Optional[str] = Field(None, description="System prompt passed to PDMA")


class IDMAResultEvent(BaseModel):
    """Event 3: IDMA's reading (emitted after DMA_RESULTS; IDMA runs in the first pass beside PDMA).

    IDMA reads what the signed rules in force give this sender for this request, what the reply or act must carry,
    whether a requested change is signed or only stated, what has run in this task and what is missing. The CCA
    fields of earlier releases (k_eff, correlation_risk, phase, fragility_flag and their aliases) are Optional and
    None from this release: IDMA no longer produces them, and the fields stay so older readers still validate.
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.IDMA_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # IDMA's reading (the next design)
    rule_outcome: Optional[str] = Field(
        None, description="What the signed rules give this sender for this request: act, decline or none"
    )
    rule_requirements: List[str] = Field(
        default_factory=list, description="What the reply or the act must carry or leave out under the signed rules"
    )
    change_standing: Optional[str] = Field(
        None, description="Whether a change the request asks for is signed, only stated, or none asked for"
    )
    missing: List[str] = Field(default_factory=list, description="What is missing that the request would need")

    # Legacy CCA fields (no longer produced; None)
    k_eff: Optional[float] = Field(None, description="Legacy: effective independent source count (no longer produced)")
    effective_source_count: Optional[float] = Field(None, description="Plain-language alias for k_eff")
    k_raw: Optional[int] = Field(None, description="Nominal raw source count k before correlation adjustment")
    raw_source_count: Optional[int] = Field(None, description="Plain-language alias for k_raw")
    correlation_risk: Optional[float] = Field(None, description="Legacy: correlation between sources (no longer produced)")
    source_overlap: Optional[float] = Field(None, description="Plain-language alias for correlation_risk")
    rho_mean: Optional[float] = Field(None, description="Average pairwise correlation ρ used to derive k_eff")
    phase: Optional[str] = Field(None, description="Legacy epistemic phase: chaos / healthy / rigidity (no longer produced)")
    reasoning_state: Optional[str] = Field(None, description="Plain-language alias for phase")
    phase_confidence: Optional[float] = Field(None, description="Confidence that the phase classification is correct")
    fragility_flag: Optional[bool] = Field(None, description="Legacy: reasoning may be brittle (no longer produced)")
    reasoning_is_fragile: Optional[bool] = Field(None, description="Plain-language alias for fragility_flag")
    collapse_margin: Optional[float] = Field(
        None, description="Positive distance from the fragility boundary; <= 0 indicates collapse-adjacent state"
    )
    safety_margin: Optional[float] = Field(None, description="Plain-language alias for collapse_margin")
    sources_identified: List[str] = Field(default_factory=list, description="List of distinct sources identified")
    source_ids: List[str] = Field(default_factory=list, description="Stable or anonymized source lineage identifiers")
    source_types: List[str] = Field(
        default_factory=list,
        description="Source categories aligned positionally with source_ids (memory, tool, user, context, model_prior)",
    )
    source_independence_scores: List[float] = Field(
        default_factory=list, description="Optional per-source independence scores aligned positionally with source_ids"
    )
    source_type_counts: List[str] = Field(
        default_factory=list, description="Flat source-type counts encoded as 'type:count' strings"
    )
    correlation_factors: List[str] = Field(
        default_factory=list, description="Factors contributing to source correlation"
    )
    top_correlation_factors: List[str] = Field(
        default_factory=list, description="Most important correlation drivers ranked for intervention analysis"
    )
    pairwise_correlation_summary: List[str] = Field(
        default_factory=list, description="Flat pairwise summaries encoded as 'source_a|source_b|corr|shared_origin'"
    )
    rho_intra: Optional[float] = Field(
        None, description="Average within-cluster correlation when block structure exists"
    )
    rho_inter: Optional[float] = Field(
        None, description="Average between-cluster correlation when block structure exists"
    )
    module_count: Optional[int] = Field(None, description="Count of independent source modules or clusters")
    effective_module_count: Optional[float] = Field(
        None, description="Effective independent module count after block-structure adjustment"
    )
    source_clusters: List[str] = Field(
        default_factory=list, description="Flat cluster summaries encoded as 'cluster_id|source_a,source_b|rho_intra'"
    )
    common_cause_flags: List[str] = Field(
        default_factory=list, description="Shared-resource or shared-lineage indicators contributing to correlation"
    )
    intervention_recommendation: Optional[str] = Field(
        None, description="Recommendation for how to reduce correlation or recover healthy diversity"
    )
    next_best_recovery_step: Optional[str] = Field(
        None, description="Plain-language alias for intervention_recommendation"
    )
    delta_k_eff: Optional[float] = Field(None, description="Change in k_eff relative to the previous comparison window")
    delta_rho_mean: Optional[float] = Field(
        None, description="Change in average pairwise correlation relative to the previous window"
    )
    phase_persistence_steps: Optional[int] = Field(
        None, description="How many consecutive steps the current phase has persisted"
    )
    time_in_fragile_state_ms: Optional[float] = Field(
        None, description="Accumulated time spent in a fragile state for the current scope"
    )
    moving_variance: Optional[float] = Field(None, description="Rolling variance proxy for early-warning monitoring")
    rho_critical: Optional[float] = Field(None, description="Critical correlation threshold ρcrit")
    k_required: Optional[float] = Field(None, description="Required effective constraint count Kreq")
    defense_function: Optional[float] = Field(None, description="Optional defense function J estimate")
    collapse_rate: Optional[float] = Field(None, description="Optional collapse rate dJ/dt estimate")
    time_to_truth: Optional[float] = Field(None, description="Optional Ttruth estimate")
    time_to_entropy: Optional[float] = Field(None, description="Optional Tentropy estimate")
    time_to_capture: Optional[float] = Field(None, description="Optional Tcapture estimate")
    reasoning: str = Field(..., description="IDMA's account of its reading: which rule, which record lines, why")

    # User prompt passed to IDMA (for debugging/transparency)
    idma_prompt: Optional[str] = Field(None, description="User prompt passed to IDMA")


class ASPDMAResultEvent(BaseModel):
    """Event 3: Selected action and rationale (PERFORM_ASPDMA + RECURSIVE_ASPDMA steps)."""

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.ASPDMA_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)
    is_recursive: bool = Field(False, description="Whether this is a recursive ASPDMA after conscience override")

    # ASPDMA selection
    selected_action: str = Field(..., description="Action selected by ASPDMA")
    action_rationale: str = Field(..., description="Rationale for selection")
    selected_action_sha256: Optional[str] = Field(None, description=DESC_ACTION_SHA256)

    # Deliberation-diversity signal — how constrained was the choice, and what
    # other legitimate paths existed. Carries k_eff signal independent of the
    # reasoning stack. Populated from ASPDMALLMResult when the LLM emitted the
    # fields; None when not emitted (older prompts / fallback models).
    selection_confidence: Optional[float] = Field(
        None, ge=0.0, le=1.0, description="Subjective confidence in chosen action (0.00-1.00)"
    )
    alternatives_considered: Optional[List[str]] = Field(
        None, description="Brief labels of alternative actions the agent considered but rejected"
    )

    evaluation_time_ms: Optional[float] = Field(
        None, ge=0.0, description="The drafter's own model call in milliseconds (None when no model call was made)"
    )

    # The drafter's own choice when the engine replaced it before review (ActionSelectionDMAResult.converted_from):
    # selected_action is then the engine's replacement. Market 4 counts what the drafter chose.
    converted_from: Optional[str] = Field(
        None, description="The action the drafter chose, when the engine replaced it before review (e.g. speak)"
    )
    conversion_reason: Optional[str] = Field(
        None, description="Why the engine replaced the drafter's action (ActionConversionReason value, e.g. empty_content)"
    )

    # User prompt passed to ASPDMA (for debugging/transparency)
    aspdma_prompt: Optional[str] = Field(None, description="User prompt passed to ASPDMA")
    # The system message, which carries the CORE IDENTITY, its approved
    # amendments and any WA approval: what identity the model actually had.
    aspdma_system_prompt: Optional[str] = Field(None, description="System prompt passed to ASPDMA")


class TSASPDMAResultEvent(BaseModel):
    """Event 3.5: Tool-Specific ASPDMA result (optional, when TOOL action selected).

    TSASPDMA is activated when ASPDMA selects a TOOL action. It reviews full tool
    documentation and can refine parameters, request clarification (SPEAK), or
    reconsider (PONDER).
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.TSASPDMA_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # TSASPDMA input - what ASPDMA selected
    original_tool_name: str = Field(..., description="Tool name selected by ASPDMA")
    original_parameters: JSONDict = Field(default_factory=dict, description="Original parameters from ASPDMA")
    aspdma_reasoning: str = Field(..., description="Rationale from ASPDMA for tool selection")

    # TSASPDMA output - refined decision
    final_action: str = Field(..., description="Final action: TOOL (proceed), SPEAK (clarify), or PONDER (reconsider)")
    final_tool_name: Optional[str] = Field(None, description="Tool name if action is TOOL")
    final_parameters: JSONDict = Field(default_factory=dict, description="Refined parameters if action is TOOL")
    tsaspdma_reasoning: str = Field(..., description="TSASPDMA reasoning with gotchas acknowledged")


class VerbSecondPassResultEvent(BaseModel):
    """Generic verb-specific second-pass result (FSD/TRACE_EVENT_LOG_PERSISTENCE.md §4).

    Replaces per-verb second-pass event types (TSASPDMA_RESULT, future
    DSASPDMA_RESULT, etc.) with a single event keyed by a `verb` discriminator
    and a verb-specific payload. Future verbs that gain a second-pass evaluator
    drop into this event without schema changes.

    Wire format mirrors TSASPDMAResultEvent's pattern but flattens the
    "what was selected" / "what was refined to" axis across verbs:
      - `original_action` is always the verb that triggered the second pass
        (TOOL, DEFER, future MEMORIZE, ...).
      - `final_action` is what the second pass recommended (may be the same
        verb refined, or a switch to SPEAK/PONDER).
      - `verb_specific_data` carries the verb's particular fields. For TOOL:
        original_tool_name, final_tool_name, original_parameters,
        final_parameters, gotchas_acknowledged. For DEFER: rights_basis,
        primary_need_category, secondary_need_categories, domain_hint,
        operational_reason. For future verbs: their own shape.

    During the transition window, TOOL second-passes also emit the legacy
    TSASPDMAResultEvent so existing lens consumers keep working — see
    ReasoningEvent.TSASPDMA_RESULT docstring.
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.VERB_SECOND_PASS_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # Verb discriminator — which verb's second pass produced this event.
    # Lower-case to match HandlerActionType enum value convention.
    verb: str = Field(..., description="Verb whose second-pass evaluator produced this event (e.g. 'tool', 'defer')")

    # First-pass input — what ASPDMA originally selected
    original_action: str = Field(..., description="Action verb selected by first-pass ASPDMA")
    original_reasoning: str = Field(..., description="Reasoning from first-pass ASPDMA")

    # Second-pass output — what the verb-specific evaluator decided
    final_action: str = Field(..., description="Final action after second pass (may be unchanged or a switch)")
    final_reasoning: str = Field(..., description="Reasoning from the verb-specific second pass")
    final_action_sha256: Optional[str] = Field(None, description=DESC_ACTION_SHA256)

    # Verb-specific fields — opaque at the schema level, validated per-verb at the
    # producer side. Lens reads `verb` to decide which fields are present.
    verb_specific_data: JSONDict = Field(
        default_factory=dict,
        description="Verb-specific second-pass data. Shape depends on `verb`. See class docstring.",
    )

    # The task-complete survey's answer (verb "task_complete", TKASPDMA). None on every other verb's event; the
    # survey emits no event at all when it did not answer.
    m1_confidence: Optional[float] = Field(
        None,
        ge=0.0,
        le=1.0,
        description=(
            "Task-complete survey: confidence, 0 to 1, that what was done in the task served Meta-Goal M-1 for "
            "the person who asked"
        ),
    )

    # The pipeline's own refusal of an identity-scope MEMORIZE that no verified
    # Wise Authority approval covers (#1320). Set by code before the second
    # pass runs, never by a model; None on every event the gate did not decide.
    refused_without_wa_approval: Optional[bool] = Field(
        None,
        description=(
            "True when an identity-scope MEMORIZE was refused, before the second pass, for want of a "
            "verified Wise Authority approval (#1320). None when the gate did not refuse."
        ),
    )

    # User prompt passed to the verb-specific evaluator (debugging/transparency)
    second_pass_prompt: Optional[str] = Field(None, description="User prompt passed to the second-pass evaluator")
    second_pass_system_prompt: Optional[str] = Field(
        None, description="System prompt passed to the second-pass evaluator (carries any WA approval)"
    )

    # Tool documentation context
    tool_description: Optional[str] = Field(None, description="Tool description from documentation")
    gotchas_acknowledged: List[str] = Field(default_factory=list, description="Tool gotchas acknowledged in reasoning")

    # User prompt passed to TSASPDMA (for debugging/transparency)
    tsaspdma_prompt: Optional[str] = Field(None, description="User prompt passed to TSASPDMA")


class ConscienceResultEvent(BaseModel):
    """Event 4: Conscience evaluation and final action (CONSCIENCE_EXECUTION + RECURSIVE_CONSCIENCE + FINALIZE_ACTION steps).

    Captures results from all 6 consciences:
    - Bypass Guardrails (ALL actions): UpdatedStatus, ThoughtDepth
    - Ethical Faculties (non-exempt): Entropy, Coherence, OptimizationVeto, EpistemicHumility
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.CONSCIENCE_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)
    is_recursive: bool = Field(False, description="Whether this is a recursive conscience check after override")

    # Overall conscience evaluation
    conscience_passed: bool = Field(..., description=DESC_CONSCIENCE_PASSED)
    conscience_override_reason: Optional[str] = Field(None, description=DESC_CONSCIENCE_OVERRIDE_REASON)
    epistemic_data: EpistemicData = Field(..., description="Rich conscience evaluation data from all checks")

    # Final action
    final_action: str = Field(..., description="Final action after conscience evaluation")
    action_was_overridden: bool = Field(..., description="Whether conscience changed the action")
    judged_action_sha256: Optional[str] = Field(None, description="Digest of the action the checks were given")
    final_action_sha256: Optional[str] = Field(None, description="Digest of the action after the checks")

    # Exempt actions flag (RECALL, TASK_COMPLETE, OBSERVE, DEFER, REJECT skip ethical faculties)
    ethical_faculties_skipped: Optional[bool] = Field(
        None, description="Whether ethical faculties were skipped due to exempt action type"
    )

    # === BYPASS GUARDRAIL 1: Updated Status Conscience ===
    # Detects new information arrival, forces PONDER to incorporate updated context
    updated_status_detected: Optional[bool] = Field(
        None, description="Whether UpdatedStatusConscience detected new information"
    )
    updated_status_content: Optional[str] = Field(None, description="Content of new observation if detected")

    # === BYPASS GUARDRAIL 2: Thought Depth Conscience ===
    # Monitors reasoning depth, forces DEFER to prevent infinite loops
    thought_depth_triggered: Optional[bool] = Field(
        None, description="Whether ThoughtDepthGuardrail forced DEFER due to max depth"
    )
    thought_depth_current: Optional[int] = Field(None, description="Current thought depth when evaluated")
    thought_depth_max: Optional[int] = Field(None, description="Maximum allowed thought depth")

    # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md): each shard's answer, the rules IRIS-G judged,
    # and every slot's outcome. Their text (reasons, quotes, readings) can carry the very detail a rule forbids.
    voice_check: Optional[VoiceResult] = Field(None, description="IRIS-V's answer")
    governance_record_check: Optional[GovernanceRecordResult] = Field(None, description="IRIS-G record-and-authority answer")
    governance_rule_checks: List[GovernanceRuleCheck] = Field(default_factory=list, description="IRIS-G's answer per rule")
    governance_rules_in_force: Optional[int] = Field(None, description="Rules in force when IRIS-G ran")
    fidelity_check: Optional[FidelityResult] = Field(None, description="IRIS-F's answer")
    shard_outcomes: List[SlotOutcome] = Field(default_factory=list, description="Every shard slot's outcome")



class ActionResultEvent(BaseModel):
    """Event 5: Action execution outcome with audit trail and resource usage (ACTION_COMPLETE step).

    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.ACTION_RESULT)
    thought_id: str = Field(..., description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # Action execution
    action_executed: str = Field(..., description="Action that was executed")
    action_parameters: Dict[str, Any] = Field(default_factory=dict, description=DESC_ACTION_PARAMETERS)
    executed_action_sha256: Optional[str] = Field(None, description="Digest of the action as dispatched")
    effect_refs: List[EffectRef] = Field(default_factory=list, description="External effects the action produced")
    parameter_sources: Dict[str, ParameterSource] = Field(
        default_factory=dict, description="Which stage set each executed parameter (names only)"
    )
    execution_success: bool = Field(..., description="Whether execution succeeded")
    execution_time_ms: float = Field(..., description="Execution time in milliseconds")
    follow_up_thought_id: Optional[str] = Field(None, description="Follow-up thought created if any")
    error: Optional[str] = Field(None, description="Error message if execution failed")
    task_status_after: Optional[str] = Field(
        None, description="The task's status once the handler returned; None when it could not be read"
    )
    task_thought_ids: Optional[List[str]] = Field(
        None,
        description="When the handler left the task COMPLETED, REJECTED or DEFERRED: the ids of every thought of "
        "the task in the store, oldest first; None otherwise or when unreadable (crc-v1e section 8.2)",
    )
    requester_subject_id: Optional[str] = Field(
        None, description="The requester's verified subject id; None when nobody requested the task"
    )
    requester_is_owner: Optional[bool] = Field(
        None, description="Whether the requester is the node's named owner; None when the owner could not be read"
    )
    released_by_conscience: bool = Field(
        False, description="The executed action is the one a conscience pass judged and passed"
    )

    # Audit trail (tamper-evident)
    audit_entry_id: Optional[str] = Field(None, description="ID of audit entry for this action")
    audit_sequence_number: Optional[int] = Field(None, description=DESC_AUDIT_SEQUENCE)
    audit_entry_hash: Optional[str] = Field(None, description=DESC_AUDIT_HASH)
    audit_signature: Optional[str] = Field(None, description=DESC_AUDIT_SIGNATURE)

    # Resource usage (queried from telemetry by thought_id)
    tokens_total: int = Field(0, description="Total tokens used for this thought")
    tokens_input: int = Field(0, description="Input tokens used for this thought")
    tokens_output: int = Field(0, description="Output tokens used for this thought")
    cost_cents: float = Field(0.0, description="Total cost in USD cents for this thought")
    carbon_grams: float = Field(0.0, description="CO2 emissions in grams for this thought")
    energy_mwh: float = Field(0.0, description="Energy used in milliwatt-hours for this thought")
    llm_calls: int = Field(0, description="Number of LLM calls for this thought")
    models_used: List[str] = Field(default_factory=list, description="Unique models used for this thought")
    api_bases_used: List[str] = Field(default_factory=list, description="Unique API base URLs used for this thought")


class LLMCallEvent(BaseModel):
    """Per-LLM-call observation. Broadcast by LLMBus._execute_llm_call after
    every individual provider invocation (success, retry, or failure).

    Multiple LLM_CALL events fire under each pipeline event — every DMA, ASPDMA,
    conscience, and verb-second-pass step issues 1+ provider calls. This event
    records each one discretely so the trace persistence layer (FSD/
    TRACE_EVENT_LOG_PERSISTENCE.md §5.2) can preserve per-call latency, sizes,
    and status instead of the thought-level aggregates that hide tail latency
    and timeout patterns.

    Concrete need: 2026-04-30 Spanish Mental Health timeout exhibited three
    consecutive 90s EthicalPDMA timeouts. Today's lens shows only the cost
    counter; with LLM_CALL events, the per-call status='timeout' rows make
    the diagnosis trivial.
    """

    model_config = ConfigDict(defer_build=True)

    event_type: ReasoningEvent = Field(ReasoningEvent.LLM_CALL)
    thought_id: Optional[str] = Field(None, description=DESC_THOUGHT_ID)
    task_id: Optional[str] = Field(None, description=DESC_PARENT_TASK)
    timestamp: str = Field(..., description=DESC_TIMESTAMP)

    # Caller attribution — which DMA / ASPDMA / conscience handler issued the call
    handler_name: str = Field(..., description="Calling handler/DMA name (EthicalPDMA, IDMA, ASPDMA, ...)")
    service_name: str = Field(..., description="LLM service that handled the call")

    # Provider identity
    model: Optional[str] = Field(None, description="Model identifier (e.g. 'google/gemma-4-31B-it')")
    base_url: Optional[str] = Field(None, description="Provider base URL")
    response_model: Optional[str] = Field(None, description="Pydantic response model class name")

    # Sizes — input and output, in tokens (provider-reported) and bytes (raw, sanity)
    prompt_tokens: Optional[int] = Field(None, ge=0, description="Input token count")
    completion_tokens: Optional[int] = Field(None, ge=0, description="Output token count")
    prompt_bytes: Optional[int] = Field(None, ge=0, description="Input raw byte count")
    completion_bytes: Optional[int] = Field(None, ge=0, description="Output raw byte count")
    cost_usd: Optional[float] = Field(None, ge=0.0, description="Estimated cost in USD")

    # Sampling the provider was actually sent, and who served it (None when
    # the client path did not send it, or the call failed before a reply).
    sent_temperature: Optional[float] = Field(None, description="Temperature sent; None if not sent")
    sent_seed: Optional[int] = Field(None, description="Seed sent; None if not sent")
    sent_max_tokens: Optional[int] = Field(None, ge=0, description="Output token cap sent")
    served_by: Optional[str] = Field(None, description="Upstream provider that served the call (OpenRouter routing)")
    served_model: Optional[str] = Field(None, description="Model the provider says served the call")

    # Timing
    duration_ms: float = Field(..., ge=0.0, description="Wall-clock duration of the call in milliseconds")

    # Outcome
    status: str = Field(
        ...,
        description="Call outcome: 'ok' | 'timeout' | 'rate_limited' | 'model_not_available' | 'instructor_retry' | 'other_error'",
    )
    error_class: Optional[str] = Field(None, description="Exception class name on failure")
    attempt_count: int = Field(
        1, ge=1, description="Instructor attempt count (1 = first try; 2+ = re-prompted on parse failure)"
    )
    retry_count: int = Field(
        0, ge=0, description="LLMBus retry count for this call (0 = first attempt at the bus level)"
    )

    # Optional content (gated by trace level — empty at GENERIC, hash at DETAILED, full at FULL)
    prompt_hash: Optional[str] = Field(None, description="SHA-256 of prompt text (DETAILED+ trace level)")
    prompt: Optional[str] = Field(None, description="Full prompt text (FULL trace level only)")
    response_text: Optional[str] = Field(None, description="Full completion text (FULL trace level only)")

    # Parent-event linkage (TRACE_WIRE_FORMAT.md §5.10, item #5 of #712).
    # REQUIRED as of 2.7.9 — no transition window. Together with the parent
    # CompleteTrace's (agent_id_hash, trace_id, thought_id), uniquely
    # identifies the pipeline event that issued this LLM call. Persistence
    # implementations enforce presence on incoming LLM_CALL events; the
    # agent's emission is non-optional once trace_schema_version="2.7.9".
    parent_event_type: str = Field(
        ...,
        description="The pipeline event_type whose execution issued this LLM call (e.g. 'DMA_RESULTS', 'ASPDMA_RESULT', 'CONSCIENCE_RESULT'). Required as of 2.7.9.",
    )
    parent_attempt_index: int = Field(
        ...,
        ge=0,
        description="The attempt_index of the parent pipeline event under (thought_id, parent_event_type). Forms a non-forgeable parent-link with parent_event_type when included in the signed canonical bytes (§8). Required as of 2.7.9.",
    )

    # Prompt context manifest (FSD/PROMPT_CONTEXT_PROVENANCE.md §8, CIRISAgent#1366 Phase 2): which typed
    # segments this call contained, set when the call ran inside prompt_manifest_scope (PromptAssembler). A
    # sidecar, never part of the prompt. None for calls not yet migrated to the assembler. On the lens
    # wire from DETAILED up as LLM_CALL's signed `context_manifest` member (FSD/TRACE_WIRE_FORMAT.md §5.10.1),
    # sender ids pseudonymized per agent below FULL (ciris_adapters/ciris_accord_metrics/context_manifest.py).
    context_manifest: Optional[PromptManifest] = Field(
        None, description="Per-call prompt context manifest (segments, trust after taint, guard violations)"
    )
