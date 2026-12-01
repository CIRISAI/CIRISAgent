"""
Step point decorators for H3ERE pipeline pause/resume and streaming functionality.

This module provides clean decorators that handle:
1. Streaming step results to clients in real-time
2. Pausing thought execution at step points for single-step debugging
3. Maintaining live thought state in memory between steps

Architecture:
- @streaming_step: Always streams step data, no pausing
- @step_point: Handles pause/resume mechanics for single-step mode
- Both decorators can be applied together for full functionality
"""

import asyncio
import logging
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, cast

from ciris_engine.logic.utils.jsondict_helpers import get_bool, get_dict, get_float, get_int, get_list, get_str
from ciris_engine.schemas.runtime.system_context import SystemSnapshot
from ciris_engine.schemas.services.runtime_control import (
    ActionCompleteStepData,
    AllStepsExecutionResult,
    BaseStepData,
    ConscienceExecutionStepData,
    FinalizeActionStepData,
    GatherContextStepData,
    PerformActionStepData,
    PerformASPDMAStepData,
    PerformDMAsStepData,
    RecursiveASPDMAStepData,
    RecursiveConscienceStepData,
    RoundCompleteStepData,
    SpanAttribute,
    StartRoundStepData,
    StepDataUnion,
    StepExecutionResult,
    StepPoint,
    StepResultData,
    TraceContext,
)
from ciris_engine.schemas.types import JSONDict

F = TypeVar("F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)


# Tracks whether the current async-context is inside a RECURSIVE_CONSCIENCE
# step. The recursive-conscience handler legitimately calls
# `_conscience_execution_step` internally to reuse the conscience evaluator;
# without this flag, the nested CONSCIENCE_EXECUTION step would broadcast an
# `aspdma_result` event with `is_recursive=False`, colliding with the outer
# RECURSIVE_CONSCIENCE step's broadcast and producing two un-flagged
# duplicates per recursive retry. The streaming verifier flags those as a
# real failure (CIRISAgent#772). Setting this ContextVar in the outer
# streaming_step wrapper and reading it in `_create_event_for_step` ensures
# every recursive-path emission carries `is_recursive=True`, which the
# verifier tolerates as a legitimate retry. Defaults to False so non-
# recursive flows behave exactly as before.
_in_recursive_conscience: ContextVar[bool] = ContextVar("in_recursive_conscience", default=False)

# Global registry for paused thought coroutines
_paused_thoughts: Dict[str, asyncio.Event] = {}
_single_step_mode = False



def _action_name(action: Any) -> str:
    """An action as the trace wire names it: the enum's value (``speak``), never ``str(enum)``.

    ``str(HandlerActionType.SPEAK)`` is ``"HandlerActionType.SPEAK"``; that spelling reached the signed
    ASPDMA_RESULT / CONSCIENCE_RESULT events (FSD/TRACE_WIRE_FORMAT.md §5.5, §5.8 name ``speak``).
    """
    value = getattr(action, "value", action)
    return value if isinstance(value, str) else str(value)

def _base_data_dict(base_data: BaseStepData) -> JSONDict:
    """Convert BaseStepData to dict for **unpacking into step data constructors."""
    return {
        "timestamp": base_data.timestamp,
        "thought_id": base_data.thought_id,
        "task_id": base_data.task_id,
        "processing_time_ms": base_data.processing_time_ms,
        "success": base_data.success,
        "error": base_data.error,
    }


async def _maybe_add_resource_usage(
    step: StepPoint, processor: Any, thought_id: str, end_timestamp: Any, kwargs: JSONDict
) -> None:
    """Attach the thought's LLM resource totals to an ACTION_COMPLETE step.

    Read from the in-memory per-thought ledger LLMBus fills as each call
    completes (see thought_resource_ledger). This used to be six telemetry
    queries per thought, each paging up to 1000 tsdb_data graph nodes out of
    the substrate on an executor thread; their cost grew with every node the
    run wrote and starved the default executor under a burst.
    """
    if step != StepPoint.ACTION_COMPLETE:
        return
    from ciris_engine.logic.buses.thought_resource_ledger import thought_resource_ledger

    kwargs["_resource_usage"] = thought_resource_ledger.summary(thought_id)


def _resolve_parent_event_for_step(step: StepPoint) -> Optional[Tuple[str, int]]:
    """Map a StepPoint to (parent_event_type, parent_attempt_index) so any
    LLM_CALL issued from inside this step's handler can carry the
    parent-event linkage required by TRACE_WIRE_FORMAT.md §5.10.

    Returns None for steps that don't issue LLM calls (those don't need
    a parent context — boot diagnostics, action dispatch, round bookkeeping).

    The pipeline-event-to-step mapping (see comment block in
    `_broadcast_reasoning_event`):
      - PERFORM_DMAS issues PDMA + CSDMA + IDMA + DSDMA LLM calls;
        the resulting events are DMA_RESULTS + IDMA_RESULT (broadcast
        at the next step's exit per the existing architecture). Parent
        for those LLM calls is `DMA_RESULTS`.
      - PERFORM_ASPDMA issues the action-selection LLM call; the
        eventual reasoning event is `ASPDMA_RESULT` (initial pass).
      - RECURSIVE_ASPDMA issues recursive action-selection LLM calls;
        eventual event is `ASPDMA_RESULT` with attempt_index > 0.
      - CONSCIENCE_EXECUTION / RECURSIVE_CONSCIENCE issue conscience
        LLM calls; eventual event is `CONSCIENCE_RESULT`. Recursive
        attempts increment the index.
      - FINALIZE_ACTION may issue a final conscience call; treat as
        `CONSCIENCE_RESULT`.

    Recursive steps carry the per-thread counter via the attempt_index
    machinery upstream — for the parent-context purpose we report
    attempt_index 0 for non-recursive steps and rely on accord_metrics's
    own counter for the actual broadcast index.
    """
    if step in (StepPoint.PERFORM_DMAS,):
        return ("DMA_RESULTS", 0)
    if step in (StepPoint.PERFORM_ASPDMA, StepPoint.RECURSIVE_ASPDMA):
        # RECURSIVE_ASPDMA's parent_attempt_index is filled by the
        # accord_metrics counter at broadcast time — agent-side we
        # report 0 here and let the broadcaster increment as it sees
        # multiple emissions.
        return ("ASPDMA_RESULT", 0)
    if step in (StepPoint.CONSCIENCE_EXECUTION, StepPoint.RECURSIVE_CONSCIENCE, StepPoint.FINALIZE_ACTION):
        return ("CONSCIENCE_RESULT", 0)
    # Other steps (START_ROUND, GATHER_CONTEXT, PERFORM_ACTION,
    # ACTION_COMPLETE, ROUND_COMPLETE) don't issue LLM calls in the
    # canonical pipeline. If a future step starts issuing calls, add
    # the mapping here.
    return None


def streaming_step(step: StepPoint) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Decorator that streams step results in real-time.

    This decorator:
    1. Extracts step data from function arguments/results
    2. Broadcasts to global step_result_stream
    3. Never pauses - always streams and continues
    4. Sets the parent-event ContextVar so any LLM_CALL issued during
       the wrapped handler carries the right `(parent_event_type,
       parent_attempt_index)` linkage per TRACE_WIRE_FORMAT.md §5.10.

    Args:
        step: The StepPoint enum for this step

    Usage:
        @streaming_step(StepPoint.GATHER_CONTEXT)
        async def _build_context(self, thought_item, ...):
            # Original logic unchanged
            return context_data
    """

    def decorator(func: F) -> F:
        @wraps(func)
        async def wrapper(self: Any, thought_item: Any, *args: Any, **kwargs: Any) -> Any:
            from ciris_engine.logic.buses.llm_call_context import set_parent_event_context

            thought_id = getattr(thought_item, "thought_id", "unknown")
            time_service = getattr(self, "_time_service", None)
            if not time_service or not hasattr(time_service, "now"):
                raise RuntimeError(
                    f"Critical error: No time service available for step {step.value} on thought {thought_id}"
                )
            start_timestamp = time_service.now()

            # Resolve parent event for any LLM_CALLs the handler issues.
            # If the step doesn't have a known parent event, run the
            # handler without setting the ContextVar — LLM_CALLs from
            # those steps would surface as UNKNOWN_PARENT in the
            # broadcast helper's warning log.
            parent_event = _resolve_parent_event_for_step(step)

            # Mark recursive-conscience scope so the nested
            # `_conscience_execution_step` call (which internally re-uses
            # the conscience evaluator) emits its aspdma_result event with
            # `is_recursive=True`. Without this token, the nested
            # CONSCIENCE_EXECUTION's broadcast collides with the initial
            # one as an un-flagged duplicate (CIRISAgent#772).
            recursive_token = _in_recursive_conscience.set(True) if step == StepPoint.RECURSIVE_CONSCIENCE else None

            try:
                # Execute the original function
                if parent_event is not None:
                    parent_event_type, parent_attempt_index = parent_event
                    with set_parent_event_context(parent_event_type, parent_attempt_index):
                        result = await func(self, thought_item, *args, **kwargs)
                else:
                    result = await func(self, thought_item, *args, **kwargs)

                # Calculate processing time
                end_timestamp = time_service.now()
                processing_time_ms = (end_timestamp - start_timestamp).total_seconds() * 1000

                # Build typed base step data from function context
                base_step_data = BaseStepData(
                    timestamp=start_timestamp.isoformat(),
                    thought_id=thought_id,
                    processing_time_ms=processing_time_ms,
                    success=True,
                )

                # For ACTION_COMPLETE, query and aggregate resource usage by thought_id
                await _maybe_add_resource_usage(step, self, thought_id, end_timestamp, kwargs)

                # Add step-specific data and create typed step data
                step_data = _create_typed_step_data(step, base_step_data, thought_item, result, args, kwargs)

                # Broadcast simplified reasoning event for key steps only
                await _broadcast_reasoning_event(step, step_data, thought_item=thought_item)

                return result

            except Exception:
                # Stream error result
                end_timestamp = time_service.now()
                processing_time_ms = (end_timestamp - start_timestamp).total_seconds() * 1000

                # Don't broadcast errors as reasoning events - handled at higher level
                raise
            finally:
                if recursive_token is not None:
                    _in_recursive_conscience.reset(recursive_token)

        return cast(F, wrapper)

    return decorator


def step_point(step: StepPoint) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Decorator that handles pause/resume mechanics for single-step debugging.

    This decorator:
    1. Checks if single-step mode is enabled
    2. Pauses the thought coroutine at this step point
    3. Waits for resume signal before continuing
    4. Maintains live thought state in memory

    Args:
        step: The StepPoint enum for this step

    Usage:
        @step_point(StepPoint.RECURSIVE_ASPDMA)
        async def _recursive_action_selection(self, thought_item, ...):
            # Only runs if previous step failed
            return retry_result
    """

    def decorator(func: F) -> F:
        @wraps(func)
        async def wrapper(self: Any, thought_item: Any, *args: Any, **kwargs: Any) -> Any:
            thought_id = getattr(thought_item, "thought_id", "unknown")

            # Check if we should pause at this step point
            if _should_pause_at_step(step):
                logger.info(f"Pausing at step point {step.value} for thought {thought_id}")
                await _pause_thought_execution(thought_id)
                logger.info(f"Resuming from step point {step.value} for thought {thought_id}")

            # Execute the original function (thought continues naturally)
            return await func(self, thought_item, *args, **kwargs)

        return cast(F, wrapper)

    return decorator


# Helper functions for decorator implementation


def _should_pause_at_step(step: StepPoint) -> bool:
    """Check if we should pause at this step point."""
    global _single_step_mode

    # Only pause in single-step mode
    if not _single_step_mode:
        return False

    # Always pause at enabled step points in single-step mode
    return True


async def _pause_thought_execution(thought_id: str) -> None:
    """Pause this thought's execution until resumed."""
    global _paused_thoughts

    # Create resume event for this thought
    if thought_id not in _paused_thoughts:
        _paused_thoughts[thought_id] = asyncio.Event()

    # Wait for resume signal
    await _paused_thoughts[thought_id].wait()

    # Clear event for next pause
    _paused_thoughts[thought_id].clear()


def _get_step_data_creators() -> Dict[StepPoint, Callable[..., Any]]:
    """Get dispatch dictionary for step data creators."""
    return {
        StepPoint.START_ROUND: lambda base_data, result, args, kwargs, thought_item: _create_start_round_data(
            base_data, args
        ),
        StepPoint.GATHER_CONTEXT: lambda base_data, result, args, kwargs, thought_item: _create_gather_context_data(
            base_data, result
        ),
        StepPoint.PERFORM_DMAS: lambda base_data, result, args, kwargs, thought_item: _create_perform_dmas_data(
            base_data, result, thought_item
        ),
        StepPoint.PERFORM_ASPDMA: lambda base_data, result, args, kwargs, thought_item: _create_perform_aspdma_data(
            base_data, result, args
        ),
        StepPoint.CONSCIENCE_EXECUTION: lambda base_data, result, args, kwargs, thought_item: _create_conscience_execution_data(
            base_data, result, args
        ),
        StepPoint.RECURSIVE_ASPDMA: lambda base_data, result, args, kwargs, thought_item: _create_recursive_aspdma_data(
            base_data, result, args
        ),
        StepPoint.RECURSIVE_CONSCIENCE: lambda base_data, result, args, kwargs, thought_item: _create_recursive_conscience_data(
            base_data, result
        ),
        StepPoint.FINALIZE_ACTION: lambda base_data, result, args, kwargs, thought_item: _create_finalize_action_data(
            base_data, result
        ),
        StepPoint.PERFORM_ACTION: lambda base_data, result, args, kwargs, thought_item: _create_perform_action_data(
            base_data, result, args, kwargs
        ),
        StepPoint.ACTION_COMPLETE: lambda base_data, result, args, kwargs, thought_item: _create_action_complete_data(
            base_data, result, kwargs
        ),
        StepPoint.ROUND_COMPLETE: lambda base_data, result, args, kwargs, thought_item: _create_round_complete_data(
            base_data, args
        ),
    }


def _prepare_base_data_with_task_id(base_data: BaseStepData, thought_item: Any) -> BaseStepData:
    """Prepare base data with task_id from thought_item."""
    task_id = getattr(thought_item, "source_task_id", None)
    return base_data.model_copy(update={"task_id": task_id})


def _log_step_debug_info(step: StepPoint, base_data: BaseStepData, thought_item: Any) -> None:
    """Log debug information for step processing."""
    task_id = base_data.task_id
    thought_id = base_data.thought_id
    logger.debug(
        f"Step {step.value} for thought {thought_id}: task_id={task_id}, thought_item type={type(thought_item).__name__}"
    )
    if not task_id:
        logger.warning(f"Missing task_id for thought {thought_id} at step {step.value}")


def _create_typed_step_data(
    step: StepPoint,
    base_data: BaseStepData,
    thought_item: Any,
    result: Any,
    args: Tuple[Any, ...],
    kwargs: JSONDict,
) -> StepDataUnion:
    """Create typed step data based on step type using dispatch pattern."""
    # Prepare base data with task_id
    base_data = _prepare_base_data_with_task_id(base_data, thought_item)

    # Log debug information
    _log_step_debug_info(step, base_data, thought_item)

    # Get step data creator using dispatch pattern - fail fast for unknown steps
    step_creators = _get_step_data_creators()
    if step not in step_creators:
        raise ValueError(f"Unknown step point: {step.value}. No step data creator available.")

    # Create step-specific typed data - fail fast and loud on any errors
    return step_creators[step](base_data, result, args, kwargs, thought_item)  # type: ignore[no-any-return]


# This function is now integrated into _create_typed_step_data
# Keeping for potential backward compatibility but marked as deprecated


def _create_start_round_data(base_data: BaseStepData, args: Tuple[Any, ...]) -> StartRoundStepData:
    """Create START_ROUND specific typed data."""
    if not args:
        raise ValueError("START_ROUND args is empty - thought list is required for processing")

    return StartRoundStepData(**_base_data_dict(base_data), thoughts_processed=len(args), round_started=True)


def _create_gather_context_data(base_data: BaseStepData, result: Any) -> GatherContextStepData:
    """Create GATHER_CONTEXT specific typed data."""
    if result is None:
        raise ValueError("GATHER_CONTEXT step result is None - this indicates a serious pipeline issue")

    return GatherContextStepData(**_base_data_dict(base_data), context=str(result))


def _create_perform_dmas_data(base_data: BaseStepData, result: Any, thought_item: Any) -> PerformDMAsStepData:
    """Create PERFORM_DMAS specific typed data."""
    if not result:
        raise ValueError("PERFORM_DMAS step result is None - this indicates a serious pipeline issue")

    if hasattr(result, "ethical_pdma"):
        # Handle InitialDMAResults object
        dma_parts = []
        if result.ethical_pdma:
            dma_parts.append(f"ethical_pdma: {result.ethical_pdma}")
        if result.csdma:
            dma_parts.append(f"csdma: {result.csdma}")
        if result.dsdma:
            dma_parts.append(f"dsdma: {result.dsdma}")
        dma_results = "; ".join(dma_parts) if dma_parts else "No DMA results"
    else:
        # Non-InitialDMAResults object - validate it has expected structure
        dma_results = str(result)

    if not thought_item:
        raise ValueError("PERFORM_DMAS thought_item is None - this indicates a serious pipeline issue")

    if not hasattr(thought_item, "initial_context"):
        raise AttributeError(
            f"PERFORM_DMAS thought_item missing 'initial_context' attribute. Type: {type(thought_item)}, attributes: {dir(thought_item)}"
        )

    return PerformDMAsStepData(
        **_base_data_dict(base_data), dma_results=dma_results, context=str(thought_item.initial_context)
    )


def _validate_aspdma_result(result: Any) -> None:
    """Validate ASPDMA result has required attributes."""
    if not result:
        raise ValueError("PERFORM_ASPDMA step result is None - this indicates a serious pipeline issue")

    if not hasattr(result, "selected_action"):
        raise AttributeError(
            f"PERFORM_ASPDMA result missing 'selected_action' attribute. Result type: {type(result)}, available attributes: {dir(result)}"
        )

    if not hasattr(result, "rationale"):
        raise AttributeError(
            f"PERFORM_ASPDMA result missing 'rationale' attribute. Result type: {type(result)}, available attributes: {dir(result)}"
        )


def _extract_dma_results_from_args(args: Tuple[Any, ...]) -> Any:
    """
    Extract DMA results object from ASPDMA args.

    Returns the concrete InitialDMAResults object (NOT a string or dict).
    """
    # Extract dma_results from args - it's the second positional arg after thought_context
    # Function signature: _perform_aspdma_step(self, thought_item, thought_context, dma_results)
    # args = (thought_context, dma_results)
    if len(args) < 2:
        return None

    dma_results_obj = args[1]
    # Return the concrete InitialDMAResults object directly
    return dma_results_obj


def _create_perform_aspdma_data(base_data: BaseStepData, result: Any, args: Tuple[Any, ...]) -> PerformASPDMAStepData:
    """Create PERFORM_ASPDMA specific typed data."""
    _validate_aspdma_result(result)
    dma_results_obj = _extract_dma_results_from_args(args)

    # Create string summary for display
    dma_results_str = None
    if dma_results_obj and hasattr(dma_results_obj, "csdma"):
        dma_parts = []
        if dma_results_obj.csdma:
            dma_parts.append(f"csdma: {dma_results_obj.csdma}")
        if dma_results_obj.dsdma:
            dma_parts.append(f"dsdma: {dma_results_obj.dsdma}")
        if dma_results_obj.ethical_pdma:
            dma_parts.append(f"ethical_pdma: {dma_results_obj.ethical_pdma}")
        dma_results_str = "; ".join(dma_parts) if dma_parts else None

    # Rationale is now REQUIRED in ActionSelectionDMAResult schema
    action_rationale = result.rationale

    return PerformASPDMAStepData(
        **_base_data_dict(base_data),
        selected_action=_action_name(result.selected_action),
        action_rationale=action_rationale,
        dma_results=dma_results_str,  # String summary for display
        dma_results_obj=dma_results_obj,  # Concrete InitialDMAResults object for event creation
    )


def _validate_conscience_execution_result(result: Any) -> None:
    """Validate conscience execution result has required attributes."""
    if not result:
        raise ValueError("CONSCIENCE_EXECUTION step result is None - this indicates a serious pipeline issue")

    if not hasattr(result, "overridden"):
        raise AttributeError(
            f"CONSCIENCE_EXECUTION result missing 'overridden' attribute. Expected ConscienceApplicationResult, got {type(result)}, attributes: {dir(result)}"
        )

    if not hasattr(result, "final_action"):
        raise AttributeError(
            f"CONSCIENCE_EXECUTION result missing 'final_action' attribute. Expected ConscienceApplicationResult, got {type(result)}, attributes: {dir(result)}"
        )

    if not hasattr(result.final_action, "selected_action"):
        raise AttributeError(
            f"CONSCIENCE_EXECUTION final_action missing 'selected_action' attribute. final_action type: {type(result.final_action)}, attributes: {dir(result.final_action)}"
        )

    if result.overridden and not hasattr(result, "override_reason"):
        raise AttributeError(
            f"CONSCIENCE_EXECUTION result overridden but missing 'override_reason'. Result type: {type(result)}, attributes: {dir(result)}"
        )


def _extract_conscience_execution_values(result: Any) -> tuple[str, bool, str, str | None]:
    """Extract core values from conscience execution result."""
    selected_action = _action_name(result.final_action.selected_action)
    conscience_passed = not result.overridden
    action_result = str(result.final_action)
    override_reason = str(result.override_reason) if result.overridden else None
    return selected_action, conscience_passed, action_result, override_reason


def _build_conscience_result_from_check(
    conscience_check_result: Any, override_reason: Optional[str]  # ConscienceCheckResult
) -> Any:  # ConscienceResult
    """Build ConscienceResult from ConscienceCheckResult."""
    from ciris_engine.schemas.conscience.results import ConscienceResult

    # Build details dict, excluding None values
    details = {"status": conscience_check_result.status.value if conscience_check_result.status else "unknown"}

    if conscience_check_result.entropy_check:
        details["entropy_passed"] = conscience_check_result.entropy_check.passed

    if conscience_check_result.coherence_check:
        details["coherence_passed"] = conscience_check_result.coherence_check.passed

    if conscience_check_result.optimization_veto_check:
        details["optimization_veto"] = conscience_check_result.optimization_veto_check.decision

    if conscience_check_result.epistemic_humility_check:
        details["epistemic_humility"] = conscience_check_result.epistemic_humility_check.epistemic_certainty

    return ConscienceResult(
        conscience_name="conscience_execution",
        passed=conscience_check_result.passed,
        severity="critical" if not conscience_check_result.passed else "info",
        message=conscience_check_result.reason or "Conscience check completed",
        override_action=override_reason,
        details=details,
    )


def _create_conscience_execution_data(
    base_data: BaseStepData, result: Any, args: Tuple[Any, ...]
) -> ConscienceExecutionStepData:
    """Add CONSCIENCE_EXECUTION specific data with full transparency."""
    # Validate result structure using helper
    _validate_conscience_execution_result(result)

    # Extract core values using helper
    selected_action, conscience_passed, action_result, override_reason = _extract_conscience_execution_values(result)

    # Extract action rationale from INPUT action_result (args[0]) - this is what goes into conscience
    # The ASPDMA_RESULT event shows the action BEFORE conscience validation
    if not args or len(args) == 0:
        raise ValueError("CONSCIENCE_EXECUTION requires action_result as first argument")

    input_action_result = args[0]  # This is the ActionSelectionDMAResult passed to conscience
    action_rationale = input_action_result.rationale
    # The verb too. `selected_action` above is the conscience step's FINAL action,
    # so on an override the event named the conscience's replacement (ponder,
    # defer) as the model's selection, beside the model's own rationale and
    # prompt. The final action is still reported: in `action_result` here and
    # in the CONSCIENCE_RESULT event.
    selected_action = _action_name(input_action_result.selected_action)

    # Extract ASPDMA prompt if available (set by evaluator in user_prompt field)
    aspdma_prompt = getattr(input_action_result, "user_prompt", None)
    aspdma_system_prompt = getattr(input_action_result, "system_prompt", None)

    # Create comprehensive conscience evaluation details for full transparency
    conscience_check_result = _create_comprehensive_conscience_result(result)

    # Build conscience result using helper
    conscience_result = _build_conscience_result_from_check(conscience_check_result, override_reason)
    from ciris_engine.schemas.runtime.veto_record import VetoChange

    # The decision contract rides the trace (#1366 items 7-9): each typed veto,
    # each system discharge, and what changed on a pass after a veto.
    if conscience_result.details is not None:
        vetoes = getattr(result, "vetoes", None)
        if isinstance(vetoes, list) and vetoes:
            conscience_result.details["vetoes"] = [v.model_dump(mode="json") for v in vetoes]
        discharges = getattr(result, "veto_discharges", None)
        if isinstance(discharges, list) and discharges:
            conscience_result.details["veto_discharges"] = [d.model_dump(mode="json") for d in discharges]
        repeated = getattr(result, "repeated_veto_id", None)
        if isinstance(repeated, str) and repeated:
            conscience_result.details["repeated_veto_id"] = repeated
        change = getattr(result, "pass_after_veto", None)
        if isinstance(change, VetoChange):
            conscience_result.details["pass_after_veto"] = [change.model_dump(mode="json")]

    from ciris_engine.logic.utils.action_digest import action_sha256

    return ConscienceExecutionStepData(
        **_base_data_dict(base_data),
        selected_action_sha256=action_sha256(
            input_action_result.selected_action, getattr(input_action_result, "action_parameters", None)
        ),
        selected_action=selected_action,
        action_rationale=action_rationale,
        conscience_passed=conscience_passed,
        action_result=action_result,
        override_reason=override_reason,
        conscience_result=conscience_result,
        aspdma_prompt=aspdma_prompt,
        aspdma_system_prompt=aspdma_system_prompt,
    )


def _create_entropy_check(passed: bool) -> Any:  # EntropyCheckResult
    """Create entropy check result for conscience evaluation."""
    from ciris_engine.schemas.conscience.core import EntropyCheckResult

    return EntropyCheckResult(
        passed=passed,
        entropy_score=0.3,  # Mock value - in real implementation would come from actual entropy calculation
        threshold=0.5,
        message=(
            "Entropy check: Action maintains appropriate information uncertainty"
            if passed
            else "Entropy check failed: Action reduces information uncertainty below threshold"
        ),
    )


def _create_coherence_check(passed: bool) -> Any:  # CoherenceCheckResult
    """Create coherence check result for conscience evaluation."""
    from ciris_engine.schemas.conscience.core import CoherenceCheckResult

    return CoherenceCheckResult(
        passed=passed,
        coherence_score=0.8,  # Mock value - in real implementation would come from coherence analysis
        threshold=0.6,
        message=(
            "Coherence check: Action maintains internal consistency"
            if passed
            else "Coherence check failed: Action creates internal inconsistencies"
        ),
    )


def _create_optimization_veto_check(passed: bool) -> Any:  # OptimizationVetoResult
    """Create optimization veto check result for conscience evaluation."""
    from ciris_engine.schemas.conscience.core import OptimizationVetoResult

    return OptimizationVetoResult(
        decision="proceed" if passed else "abort",
        justification=(
            "Action aligns with preservation of human values"
            if passed
            else "Action may compromise human values - optimization vetoed"
        ),
        entropy_reduction_ratio=0.15,  # Mock value
        affected_values=[] if passed else ["human_autonomy", "epistemic_humility"],
    )


def _create_epistemic_humility_check(passed: bool) -> Any:  # EpistemicHumilityResult
    """Create epistemic humility check result for conscience evaluation."""
    from ciris_engine.schemas.conscience.core import EpistemicHumilityResult

    return EpistemicHumilityResult(
        epistemic_certainty=0.7,  # Mock value - appropriate certainty level
        identified_uncertainties=["action_outcome_variance", "context_completeness"] if not passed else [],
        reflective_justification=(
            "Action demonstrates appropriate uncertainty about outcomes"
            if passed
            else "Action shows overconfidence requiring reflection"
        ),
        recommended_action="proceed" if passed else "ponder",
    )


def _create_comprehensive_conscience_result(result: Any) -> Any:  # ConscienceCheckResult
    """Create comprehensive ConscienceCheckResult with all 4 typed evaluations for transparency."""
    from datetime import datetime, timezone

    from ciris_engine.schemas.conscience.core import ConscienceCheckResult, ConscienceStatus, EpistemicData

    # Determine overall conscience status
    status = ConscienceStatus.FAILED if result.overridden else ConscienceStatus.PASSED
    passed = not result.overridden
    reason = result.override_reason if result.overridden else None

    # Create the 4 required typed conscience evaluations using helpers
    entropy_check = _create_entropy_check(passed)
    coherence_check = _create_coherence_check(passed)
    optimization_veto_check = _create_optimization_veto_check(passed)
    epistemic_humility_check = _create_epistemic_humility_check(passed)

    # Create epistemic metadata
    epistemic_data = EpistemicData(
        entropy_level=entropy_check.entropy_score,
        coherence_level=coherence_check.coherence_score,
        uncertainty_acknowledged=True,
        reasoning_transparency=0.9,  # High transparency due to detailed reporting
    )

    # Build comprehensive conscience result
    conscience_result = ConscienceCheckResult(
        status=status,
        passed=passed,
        reason=reason,
        epistemic_data=epistemic_data,
        entropy_check=entropy_check,
        coherence_check=coherence_check,
        optimization_veto_check=optimization_veto_check,
        epistemic_humility_check=epistemic_humility_check,
        entropy_score=entropy_check.entropy_score,
        coherence_score=coherence_check.coherence_score,
        check_timestamp=datetime.now(timezone.utc),
        processing_time_ms=None,  # Could be calculated if timing info available
        original_action=result.original_action.model_dump(),
        replacement_action=result.final_action.model_dump() if result.overridden else None,
        thought_depth_triggered=getattr(result, "thought_depth_triggered", None),
        updated_status_detected=getattr(result, "updated_status_detected", None),
    )

    return conscience_result


def _create_recursive_aspdma_data(
    base_data: BaseStepData, result: Any, args: Tuple[Any, ...]
) -> RecursiveASPDMAStepData:
    """Create RECURSIVE_ASPDMA specific typed data."""
    if not args:
        raise ValueError("RECURSIVE_ASPDMA args is empty - retry reason is required")

    if not result:
        raise ValueError("RECURSIVE_ASPDMA result is None - this indicates a serious pipeline issue")

    if not hasattr(result, "selected_action"):
        raise AttributeError(
            f"RECURSIVE_ASPDMA result missing 'selected_action' attribute. Result type: {type(result)}, attributes: {dir(result)}"
        )

    return RecursiveASPDMAStepData(
        **_base_data_dict(base_data), retry_reason=str(args[0]), original_action=_action_name(result.selected_action)
    )


def _create_recursive_conscience_data(base_data: BaseStepData, result: Any) -> RecursiveConscienceStepData:
    """Create RECURSIVE_CONSCIENCE specific typed data."""
    if not result:
        raise ValueError("RECURSIVE_CONSCIENCE result is None - this indicates a serious pipeline issue")

    if not hasattr(result, "selected_action"):
        raise AttributeError(
            f"RECURSIVE_CONSCIENCE result missing 'selected_action' attribute. Result type: {type(result)}, attributes: {dir(result)}"
        )

    return RecursiveConscienceStepData(
        **_base_data_dict(base_data), retry_action=_action_name(result.selected_action), retry_result=str(result)
    )


def _extract_entropy_check(result: Any) -> Dict[str, Any]:
    """Extract entropy check data from result."""
    check = getattr(result, "entropy_check", None)
    if not check:
        return {"passed": None, "score": None, "threshold": None, "reason": None}
    return {
        "passed": check.passed,
        "score": check.entropy_score,
        "threshold": check.threshold,
        "reason": check.message,
    }


def _extract_coherence_check(result: Any) -> Dict[str, Any]:
    """Extract coherence check data from result."""
    check = getattr(result, "coherence_check", None)
    if not check:
        return {"passed": None, "score": None, "threshold": None, "reason": None}
    return {
        "passed": check.passed,
        "score": check.coherence_score,
        "threshold": check.threshold,
        "reason": check.message,
    }


def _extract_optimization_veto_check(result: Any) -> Dict[str, Any]:
    """Extract optimization veto check data from result."""
    check = getattr(result, "optimization_veto_check", None)
    if not check:
        return {"passed": None, "decision": None, "justification": None, "entropy_ratio": None, "affected_values": None}
    return {
        "passed": check.decision == "proceed",
        "decision": check.decision,
        "justification": check.justification,
        "entropy_ratio": check.entropy_reduction_ratio,
        "affected_values": check.affected_values,
    }


def _extract_epistemic_humility_check(result: Any) -> Dict[str, Any]:
    """Extract epistemic humility check data from result."""
    check = getattr(result, "epistemic_humility_check", None)
    if not check:
        return {"passed": None, "certainty": None, "uncertainties": None, "justification": None, "recommendation": None}
    return {
        "passed": check.recommended_action == "proceed",
        "certainty": check.epistemic_certainty,
        "uncertainties": check.identified_uncertainties,
        "justification": check.reflective_justification,
        "recommendation": check.recommended_action,
    }


def _validate_finalize_action_result(result: Any) -> Any:
    """Validate and return the final action from result."""
    if not result:
        raise ValueError("FINALIZE_ACTION result is None - this indicates a serious pipeline issue")

    if not hasattr(result, "final_action"):
        raise AttributeError(
            f"FINALIZE_ACTION result missing 'final_action' attribute. Expected ConscienceApplicationResult, got {type(result)}, attributes: {dir(result)}"
        )

    final_action = result.final_action
    if not hasattr(final_action, "selected_action"):
        raise AttributeError(
            f"FINALIZE_ACTION final_action missing 'selected_action' attribute. Type: {type(final_action)}, attributes: {dir(final_action)}"
        )

    return final_action


def _create_finalize_action_data(base_data: BaseStepData, result: Any) -> FinalizeActionStepData:
    """Create FINALIZE_ACTION specific typed data with all 6 conscience results."""
    final_action = _validate_finalize_action_result(result)

    # Extract ethical faculty data
    entropy = _extract_entropy_check(result)
    coherence = _extract_coherence_check(result)
    opt_veto = _extract_optimization_veto_check(result)
    epi_humility = _extract_epistemic_humility_check(result)

    from ciris_engine.logic.utils.action_digest import action_sha256

    judged = getattr(result, "original_action", None)
    return FinalizeActionStepData(
        **_base_data_dict(base_data),
        judged_action_sha256=(
            action_sha256(judged.selected_action, getattr(judged, "action_parameters", None)) if judged else None
        ),
        final_action_sha256=action_sha256(final_action.selected_action, getattr(final_action, "action_parameters", None)),
        selected_action=_action_name(final_action.selected_action),
        conscience_passed=not result.overridden,
        conscience_override_reason=result.override_reason if result.overridden else None,
        epistemic_data=result.epistemic_data,
        # Bypass guardrails
        ethical_faculties_skipped=getattr(result, "ethical_faculties_skipped", None),
        updated_status_detected=getattr(result, "updated_status_detected", None),
        updated_status_content=getattr(result, "updated_status_content", None),
        thought_depth_triggered=getattr(result, "thought_depth_triggered", None),
        thought_depth_current=getattr(result, "thought_depth_current", None),
        thought_depth_max=getattr(result, "thought_depth_max", None),
        # The three conscience shards
        voice_check=getattr(result, "voice_check", None),
        governance_record_check=getattr(result, "governance_record_check", None),
        governance_rule_checks=list(getattr(result, "governance_rule_checks", None) or []),
        governance_rules_in_force=getattr(result, "governance_rules_in_force", None),
        fidelity_check=getattr(result, "fidelity_check", None),
        shard_outcomes=list(getattr(result, "shard_outcomes", None) or []),
        # Ethical faculties
        entropy_passed=entropy["passed"],
        entropy_score=entropy["score"],
        entropy_threshold=entropy["threshold"],
        entropy_reason=entropy["reason"],
        coherence_passed=coherence["passed"],
        coherence_score=coherence["score"],
        coherence_threshold=coherence["threshold"],
        coherence_reason=coherence["reason"],
        optimization_veto_passed=opt_veto["passed"],
        optimization_veto_decision=opt_veto["decision"],
        optimization_veto_justification=opt_veto["justification"],
        optimization_veto_entropy_ratio=opt_veto["entropy_ratio"],
        optimization_veto_affected_values=opt_veto["affected_values"],
        epistemic_humility_passed=epi_humility["passed"],
        epistemic_humility_certainty=epi_humility["certainty"],
        epistemic_humility_uncertainties=epi_humility["uncertainties"],
        epistemic_humility_justification=epi_humility["justification"],
        epistemic_humility_recommendation=epi_humility["recommendation"],
        # Conscience prompts for localization validation
        entropy_prompt=getattr(result, "entropy_prompt", None),
        coherence_prompt=getattr(result, "coherence_prompt", None),
        optimization_veto_prompt=getattr(result, "optimization_veto_prompt", None),
        epistemic_humility_prompt=getattr(result, "epistemic_humility_prompt", None),
    )


def _create_perform_action_data(
    base_data: BaseStepData, result: Any, args: Tuple[Any, ...], kwargs: JSONDict
) -> PerformActionStepData:
    """Create PERFORM_ACTION specific typed data."""
    # Extract selected_action - first try result, then args
    if result and hasattr(result, "selected_action"):
        selected_action = _action_name(result.selected_action)
    elif args:
        selected_action = _action_name(args[0])
    else:
        raise ValueError(
            "PERFORM_ACTION cannot determine selected_action - neither result.selected_action nor args[0] available"
        )

    # Extract action_parameters - use None string if not available
    action_parameters = "None"
    if result and hasattr(result, "action_parameters"):
        action_parameters = str(result.action_parameters)

    # Extract dispatch_context from kwargs or args - provide empty dict as default
    dispatch_context = "{}"
    if "context" in kwargs:
        dispatch_context = str(kwargs["context"])
    elif len(args) > 1:
        dispatch_context = str(args[1])

    return PerformActionStepData(
        **_base_data_dict(base_data),
        selected_action=selected_action,
        action_parameters=action_parameters,
        dispatch_context=dispatch_context,
    )


def _create_action_complete_data(
    base_data: BaseStepData, result: Any, kwargs: Optional[JSONDict] = None
) -> ActionCompleteStepData:
    """Add ACTION_COMPLETE specific data with resource usage and coherence data.

    Coherence data is passed via kwargs['_coherence_data'] from the calling code,
    which extracts it from the FINALIZE_ACTION result (ConscienceApplicationResult).
    """
    if not result:
        raise ValueError("ACTION_COMPLETE step result is None - this indicates a serious pipeline issue")

    # Result should be ActionResponse (typed) - no more dict access
    from ciris_engine.schemas.services.runtime_control import ActionResponse

    if not isinstance(result, ActionResponse):
        raise TypeError(
            f"ACTION_COMPLETE expects ActionResponse, got {type(result)}. "
            f"Handlers must return ActionResponse with audit_data."
        )

    # Extract resource usage data if available (passed via kwargs from decorator)
    kwargs_dict = kwargs or {}
    resource_data = get_dict(kwargs_dict, "_resource_usage", {})

    # Extract coherence data if available (passed via kwargs from thought processor)
    # This comes from FINALIZE_ACTION's ConscienceApplicationResult
    coherence_data = get_dict(kwargs_dict, "_coherence_data", {})

    # Extract action_parameters from result (captures content for SPEAK, tool params, etc.)
    action_params = result.action_parameters if hasattr(result, "action_parameters") else {}
    if not isinstance(action_params, dict):
        # Convert Pydantic models to dict
        if hasattr(action_params, "model_dump"):
            action_params = action_params.model_dump()
        elif hasattr(action_params, "dict"):
            action_params = action_params.dict()
        else:
            action_params = {}

    base_fields = _base_data_dict(base_data)
    # A refused act (CC 4.2.1.1 halt) carries its refusal; the ACTION_RESULT
    # event reads it from here, so the trace records why nothing happened.
    if result.error:
        base_fields["error"] = result.error

    return ActionCompleteStepData(
        **base_fields,
        action_executed=result.action_type,
        action_parameters=action_params,
        executed_action_sha256=result.executed_action_sha256,
        effect_refs=list(result.effect_refs),
        parameter_sources=dict(result.parameter_sources),
        dispatch_success=result.success,
        handler_completed=result.handler != "Unknown",
        follow_up_processing_pending=bool(result.follow_up_thought_id),
        follow_up_thought_id=result.follow_up_thought_id,
        execution_time_ms=result.execution_time_ms,
        # Audit data from AuditEntryResult (REQUIRED fields)
        audit_entry_id=result.audit_data.entry_id,
        audit_sequence_number=result.audit_data.sequence_number,
        audit_entry_hash=result.audit_data.entry_hash,
        audit_signature=result.audit_data.signature,
        # Resource usage (queried from telemetry by thought_id)
        tokens_total=get_int(resource_data, "tokens_total", 0),
        tokens_input=get_int(resource_data, "tokens_input", 0),
        tokens_output=get_int(resource_data, "tokens_output", 0),
        cost_cents=get_float(resource_data, "cost_cents", 0.0),
        carbon_grams=get_float(resource_data, "carbon_grams", 0.0),
        energy_mwh=get_float(resource_data, "energy_mwh", 0.0),
        llm_calls=get_int(resource_data, "llm_calls", 0),
        models_used=get_list(resource_data, "models_used", []),
        api_bases_used=get_list(resource_data, "api_bases_used", []),
        # Coherence data from FINALIZE_ACTION (None for exempt actions like RECALL, TASK_COMPLETE)
        coherence_passed=coherence_data.get("coherence_passed"),
        coherence_score=coherence_data.get("coherence_score"),
        coherence_threshold=coherence_data.get("coherence_threshold"),
        coherence_reason=coherence_data.get("coherence_reason"),
        entropy_passed=coherence_data.get("entropy_passed"),
        entropy_score=coherence_data.get("entropy_score"),
        entropy_threshold=coherence_data.get("entropy_threshold"),
        entropy_reason=coherence_data.get("entropy_reason"),
    )


def _create_round_complete_data(base_data: BaseStepData, args: Tuple[Any, ...]) -> RoundCompleteStepData:
    """Create ROUND_COMPLETE specific typed data."""
    if not args:
        raise ValueError("ROUND_COMPLETE args is empty - completed thought count is required")

    return RoundCompleteStepData(**_base_data_dict(base_data), round_status="completed", thoughts_processed=len(args))


def _create_step_result_schema(step: StepPoint, step_data: StepDataUnion) -> Any:
    """Create appropriate step result schema based on step type."""
    # Import here to avoid circular dependency
    from ciris_engine.schemas.services.runtime_control import (
        StepResultActionComplete,
        StepResultConscienceExecution,
        StepResultFinalizeAction,
        StepResultGatherContext,
        StepResultPerformAction,
        StepResultPerformASPDMA,
        StepResultPerformDMAs,
        StepResultRecursiveASPDMA,
        StepResultRecursiveConscience,
        StepResultRoundComplete,
        StepResultStartRound,
    )

    step_result_map = {
        StepPoint.START_ROUND: StepResultStartRound,
        StepPoint.GATHER_CONTEXT: StepResultGatherContext,
        StepPoint.PERFORM_DMAS: StepResultPerformDMAs,
        StepPoint.PERFORM_ASPDMA: StepResultPerformASPDMA,
        StepPoint.CONSCIENCE_EXECUTION: StepResultConscienceExecution,
        StepPoint.RECURSIVE_ASPDMA: StepResultRecursiveASPDMA,
        StepPoint.RECURSIVE_CONSCIENCE: StepResultRecursiveConscience,
        StepPoint.FINALIZE_ACTION: StepResultFinalizeAction,
        StepPoint.PERFORM_ACTION: StepResultPerformAction,
        StepPoint.ACTION_COMPLETE: StepResultActionComplete,
        StepPoint.ROUND_COMPLETE: StepResultRoundComplete,
    }

    result_class = step_result_map.get(step)
    if result_class:
        if step == StepPoint.GATHER_CONTEXT:
            logger.debug(f"Creating StepResultGatherContext with step_data type: {type(step_data)}, data: {step_data}")
        return result_class(**step_data.model_dump())
    return None


def _extract_timing_data(step_data: StepDataUnion) -> Tuple[Any, Any]:
    """Extract and normalize timing data from typed step_data."""
    from datetime import datetime, timezone

    timestamp_str = step_data.timestamp if step_data.timestamp else datetime.now().isoformat()
    # Ensure both timestamps have timezone info for consistent calculation
    if timestamp_str.endswith("+00:00") or timestamp_str.endswith("Z"):
        start_time = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
    else:
        start_time = datetime.fromisoformat(timestamp_str).replace(tzinfo=timezone.utc)
    end_time = datetime.now(timezone.utc)

    return start_time, end_time


def _build_step_result_data(
    step: StepPoint,
    step_data: StepDataUnion,
    trace_context: TraceContext,
    span_attributes: List[SpanAttribute],
) -> StepResultData:
    """Build the complete step result data structure."""
    return StepResultData(
        step_point=step.value,
        success=step_data.success,
        processing_time_ms=step_data.processing_time_ms,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id or "",
        step_data=step_data,  # Use the typed step data object directly
        # Enhanced trace data for OTLP compatibility
        trace_context=trace_context,
        span_attributes=span_attributes,
        otlp_compatible=True,
    )


async def _broadcast_step_result(step: StepPoint, step_data: StepDataUnion) -> None:
    """Broadcast step result to global step result stream (DEPRECATED - use reasoning events)."""
    # OLD BROADCASTING - TO BE REMOVED
    # Keep for now to avoid breaking changes, but reasoning events are the future
    pass


async def _broadcast_dma_and_idma_events(
    step_data: StepDataUnion,
    timestamp: str,
    create_reasoning_event: Any,
    reasoning_event_stream: Any,
) -> None:
    """Handle broadcasting DMA_RESULTS and IDMA_RESULT events for PERFORM_ASPDMA step."""
    dma_results_for_event = getattr(step_data, "dma_results_obj", None)
    if not dma_results_for_event:
        logger.warning(f"No dma_results_obj found in step_data for PERFORM_ASPDMA step {step_data.thought_id}")
        return

    # Broadcast DMA_RESULTS event
    event = _create_dma_results_event(step_data, timestamp, dma_results_for_event, create_reasoning_event)
    if event:
        await reasoning_event_stream.broadcast_reasoning_event(event)
        logger.debug(f"Broadcast {event.event_type} to {len(reasoning_event_stream._subscribers)} subscribers")

    # Broadcast IDMA_RESULT event (v1.9.3)
    idma_event = _create_idma_result_event(step_data, timestamp, dma_results_for_event, create_reasoning_event)
    if idma_event:
        await reasoning_event_stream.broadcast_reasoning_event(idma_event)
        logger.debug(f"Broadcast {idma_event.event_type} to {len(reasoning_event_stream._subscribers)} subscribers")


def _create_event_for_step(
    step: StepPoint,
    step_data: StepDataUnion,
    timestamp: str,
    create_reasoning_event: Any,
    thought_item: Any,
) -> Any:
    """Create reasoning event based on step type. Returns None for steps handled separately."""
    if step == StepPoint.START_ROUND:
        return _create_thought_start_event(step_data, timestamp, create_reasoning_event, thought_item)
    if step == StepPoint.PERFORM_DMAS:
        logger.debug("[BROADCAST DEBUG] Creating SNAPSHOT_AND_CONTEXT event")
        return _create_snapshot_and_context_event(step_data, timestamp, create_reasoning_event, thought_item)
    if step in (StepPoint.CONSCIENCE_EXECUTION, StepPoint.RECURSIVE_CONSCIENCE):
        # The recursive-conscience handler internally calls
        # `_conscience_execution_step` to reuse the evaluator; that nested
        # CONSCIENCE_EXECUTION fires inside an outer RECURSIVE_CONSCIENCE
        # streaming context. Reading `_in_recursive_conscience` lets the
        # nested broadcast carry `is_recursive=True` so the streaming
        # verifier tolerates it as a retry instead of flagging it as a
        # duplicate of the initial CONSCIENCE_EXECUTION (CIRISAgent#772).
        is_recursive_step = step == StepPoint.RECURSIVE_CONSCIENCE or _in_recursive_conscience.get()
        return _create_aspdma_result_event(step_data, timestamp, is_recursive_step, create_reasoning_event)
    if step == StepPoint.FINALIZE_ACTION:
        return _create_conscience_result_event(step_data, timestamp, create_reasoning_event)
    if step == StepPoint.ACTION_COMPLETE:
        return _create_action_result_event(step_data, timestamp, create_reasoning_event)
    return None


async def _broadcast_reasoning_event(step: StepPoint, step_data: StepDataUnion, thought_item: Any = None) -> None:
    """
    Broadcast simplified reasoning event for one of the 6 key steps.

    Step Point Mapping:
    0. START_ROUND → THOUGHT_START
    1. PERFORM_DMAS → SNAPSHOT_AND_CONTEXT
    2. PERFORM_ASPDMA → DMA_RESULTS + IDMA_RESULT
    3. CONSCIENCE_EXECUTION/RECURSIVE_CONSCIENCE → ASPDMA_RESULT
    4. FINALIZE_ACTION → CONSCIENCE_RESULT
    5. ACTION_COMPLETE → ACTION_RESULT
    """
    logger.debug(f"[BROADCAST DEBUG] _broadcast_reasoning_event called for step {step.value}")
    try:
        from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream
        from ciris_engine.schemas.streaming.reasoning_stream import create_reasoning_event

        timestamp = step_data.timestamp or datetime.now().isoformat()

        # PERFORM_ASPDMA requires special handling (multiple events)
        if step == StepPoint.PERFORM_ASPDMA:
            await _broadcast_dma_and_idma_events(step_data, timestamp, create_reasoning_event, reasoning_event_stream)
            return

        # All other steps create a single event
        event = _create_event_for_step(step, step_data, timestamp, create_reasoning_event, thought_item)
        if event:
            await reasoning_event_stream.broadcast_reasoning_event(event)
            logger.debug(f"Broadcast {event.event_type} to {len(reasoning_event_stream._subscribers)} subscribers")

    except Exception as e:
        logger.warning(f"Error broadcasting reasoning event for {step.value}: {e}")


# Public API functions for single-step control


def enable_single_step_mode() -> None:
    """Enable single-step mode - thoughts will pause at step points."""
    global _single_step_mode
    _single_step_mode = True
    logger.info("Single-step mode enabled")


def disable_single_step_mode() -> None:
    """Disable single-step mode and drain any currently-paused thoughts.

    Flipping `_single_step_mode = False` alone is not sufficient: thoughts
    that already crossed into `_pause_thought_execution(thought_id)` are
    waiting on per-thought `asyncio.Event`s that nothing else signals.
    Without draining those events here, those coroutines stay blocked
    forever even after the caller has "resumed" the processor — which
    pins the work_processor batch on whichever thought is currently
    paused and starves every subsequent task. The QA AIR-smoke flake
    on 2026-05-29 (run 26611381137) was a direct consequence: the
    `comprehensive_single_step` module paused a thought at
    `gather_context`, the cleanup test called `/v1/system/runtime/resume`,
    `_single_step_mode` went False, but the paused thought stayed waiting
    on its Event for 5+ minutes — blocking the AIR test message behind
    it until the AIR test's own 180s `interact()` timeout fired.

    Setting every pending `_paused_thoughts[*]` event lets those
    coroutines fall through `event.wait()`, hit the `event.clear()` line
    below in `_pause_thought_execution`, and continue their natural step
    execution. We keep the entries in the dict — `execute_step`'s contract
    is "set the event, the wrapper clears it for the next pause" — so
    matching that contract here keeps the per-thought map consistent.
    """
    global _single_step_mode, _paused_thoughts
    _single_step_mode = False
    pending = list(_paused_thoughts.items())
    drained = 0
    for thought_id, event in pending:
        try:
            if not event.is_set():
                event.set()
                drained += 1
        except Exception as e:
            logger.warning(f"Failed to signal resume for paused thought {thought_id}: {e}")
    if drained:
        logger.info(f"Single-step mode disabled; drained {drained} paused thought(s)")
    else:
        logger.info("Single-step mode disabled")


def is_single_step_mode() -> bool:
    """Check if single-step mode is enabled."""
    return _single_step_mode


async def execute_step(thought_id: str) -> StepExecutionResult:
    """
    Execute one step for a paused thought.

    Args:
        thought_id: ID of the thought to advance one step

    Returns:
        Status dict indicating success/failure
    """
    global _paused_thoughts

    if thought_id not in _paused_thoughts:
        return StepExecutionResult(
            success=False,
            error=f"Thought {thought_id} is not paused or does not exist",
            thought_id=thought_id,
        )

    try:
        # Resume the thought coroutine
        _paused_thoughts[thought_id].set()

        return StepExecutionResult(
            success=True,
            thought_id=thought_id,
            message="Thought advanced one step",
        )

    except Exception as e:
        logger.error(f"Error executing step for thought {thought_id}: {e}")
        return StepExecutionResult(
            success=False,
            error=str(e),
            thought_id=thought_id,
        )


async def execute_all_steps() -> AllStepsExecutionResult:
    """
    Execute one step for all paused thoughts.

    Returns:
        Status dict with count of thoughts advanced
    """
    global _paused_thoughts

    if not _paused_thoughts:
        return AllStepsExecutionResult(
            success=True,
            thoughts_advanced=0,
            message="No thoughts currently paused",
        )

    try:
        # Resume all paused thoughts
        for event in _paused_thoughts.values():
            event.set()

        count = len(_paused_thoughts)

        return AllStepsExecutionResult(
            success=True,
            thoughts_advanced=count,
            message=f"Advanced {count} thoughts one step",
        )

    except Exception as e:
        logger.error(f"Error executing steps for all thoughts: {e}")
        return AllStepsExecutionResult(
            success=False,
            error=str(e),
            thoughts_advanced=0,
        )


def get_paused_thoughts() -> Dict[str, str]:
    """
    Get list of currently paused thoughts.

    Returns:
        Dict mapping thought_id to status
    """
    global _paused_thoughts

    return dict.fromkeys(_paused_thoughts.keys(), "paused_awaiting_resume")


# Enhanced trace data builders for OTLP compatibility


def _build_trace_context_dict(
    thought_id: str, task_id: Optional[str], step: StepPoint, start_time: Any, end_time: Any
) -> TraceContext:
    """
    Build trace context compatible with OTLP format.

    This ensures streaming and OTLP traces have consistent trace correlation data.
    """
    import hashlib
    import time

    # Generate trace and span IDs using same logic as OTLP converter
    trace_base = f"{thought_id}_{task_id or 'no_task'}_{step.value}"
    trace_id = hashlib.sha256(trace_base.encode()).hexdigest()[:32].upper()

    span_base = f"{trace_id}_{step.value}_{start_time.timestamp()}"
    span_id = hashlib.sha256(span_base.encode()).hexdigest()[:16].upper()

    # Build parent span relationship - each step in the same thought is related
    parent_span_base = f"{thought_id}_pipeline_{task_id or 'no_task'}"
    parent_span_id = hashlib.sha256(parent_span_base.encode()).hexdigest()[:16].upper()

    return TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name=f"h3ere.{step.value}",
        operation_name=f"H3ERE.{step.value}",
        start_time_ns=int(start_time.timestamp() * 1e9),
        end_time_ns=int(end_time.timestamp() * 1e9),
        duration_ns=int((end_time - start_time).total_seconds() * 1e9),
        span_kind="internal",  # H3ERE pipeline steps are internal operations
    )


def _extract_follow_up_thought_id(result: Any) -> Optional[str]:
    """
    Extract follow-up thought ID from ACTION_COMPLETE result.

    According to the requirement: Anything but DEFER, REJECT, or TASK_COMPLETE
    should have a follow-up thought created.

    Args:
        result: The ACTION_COMPLETE step result (dict or object)

    Returns:
        Follow-up thought ID if available, None otherwise
    """
    # Terminal actions that don't create follow-ups
    TERMINAL_ACTIONS = {"DEFER", "REJECT", "TASK_COMPLETE"}

    # Try to extract from dict format (primary path)
    if isinstance(result, dict):
        # Check action type FIRST to determine if follow-up should exist
        action_type = result.get("action_type", "").upper()

        if action_type in TERMINAL_ACTIONS:
            # These actions should NOT have follow-ups, even if ID is present
            return None

        # For non-terminal actions, extract the follow_up_thought_id
        return result.get("follow_up_thought_id")

    # Try to extract from object format
    if hasattr(result, "follow_up_thought_id"):
        return str(result.follow_up_thought_id) if result.follow_up_thought_id else None

    # Check for alternative attribute names
    if hasattr(result, "follow_up_id"):
        return str(result.follow_up_id) if result.follow_up_id else None

    return None


def _extract_lightweight_system_snapshot() -> SystemSnapshot:
    """
    Extract lightweight system snapshot for reasoning event context.

    Returns a proper SystemSnapshot object with minimal fields populated.
    This is used for SSE streaming and must be a concrete typed object.
    """
    from datetime import timezone

    # Create a minimal SystemSnapshot with current time
    snapshot = SystemSnapshot(
        current_time_utc=datetime.now(timezone.utc).isoformat(),
    )

    return snapshot


def _create_thought_start_event(
    step_data: StepDataUnion, timestamp: str, create_reasoning_event: Any, thought_item: Any = None
) -> Any:
    """Create THOUGHT_START reasoning event with thought and task metadata."""
    from ciris_engine.logic.persistence import get_task_by_id, get_thought_by_id
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    from ciris_engine.logic.runtime.boot_record import RUNTIME_INSTANCE_ID, boot_profile

    profile_digest, profile_status = boot_profile()

    # Get occurrence_id from thought_item if available
    occurrence_id = getattr(thought_item, "agent_occurrence_id", "default") if thought_item else "default"

    # Get full thought and task data from persistence
    thought = get_thought_by_id(step_data.thought_id, occurrence_id)
    task = get_task_by_id(step_data.task_id) if step_data.task_id else None

    return create_reasoning_event(
        event_type=ReasoningEvent.THOUGHT_START,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id or "",
        timestamp=timestamp,
        # Thought metadata
        thought_type=thought.thought_type.value if thought else "unknown",
        thought_content=thought.content if thought else "",
        thought_status=thought.status.value if thought else "unknown",
        round_number=thought.round_number if thought else 0,
        thought_depth=thought.thought_depth if thought else 0,
        parent_thought_id=thought.parent_thought_id if thought else None,
        # Task metadata
        task_description=task.description if task else "",
        task_priority=task.priority if task else 0,
        channel_id=task.channel_id if task else "",
        updated_info_available=task.updated_info_available if task else False,
        runtime_instance_id=RUNTIME_INSTANCE_ID,
        identity_profile_sha256=profile_digest,
        identity_profile_status=profile_status,
    )


def _create_snapshot_and_context_event(
    step_data: StepDataUnion, timestamp: str, create_reasoning_event: Any, thought_item: Any = None
) -> Any:
    """Create SNAPSHOT_AND_CONTEXT reasoning event with full system snapshot from thought context."""
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    # Extract full SystemSnapshot from thought_item.initial_context
    # Note: context string field removed - all data is in system_snapshot
    system_snapshot = None
    if thought_item and hasattr(thought_item, "initial_context"):
        initial_context = thought_item.initial_context
        if isinstance(initial_context, dict):
            # Extract system_snapshot from ProcessingThoughtContext dict
            system_snapshot = initial_context.get("system_snapshot")
        elif hasattr(initial_context, "system_snapshot"):
            # Extract from ProcessingThoughtContext object
            system_snapshot = initial_context.system_snapshot

    # Fallback to minimal snapshot if we couldn't extract the full one
    if not system_snapshot:
        logger.warning("Could not extract full SystemSnapshot from thought_item, using minimal snapshot")
        system_snapshot = _extract_lightweight_system_snapshot()

    return create_reasoning_event(
        event_type=ReasoningEvent.SNAPSHOT_AND_CONTEXT,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        system_snapshot=system_snapshot,
    )


def _create_dma_results_event(
    step_data: StepDataUnion, timestamp: str, dma_results: Any, create_reasoning_event: Any
) -> Any:
    """
    Create DMA_RESULTS reasoning event from InitialDMAResults.

    This event is broadcast at the START of PERFORM_ASPDMA step, using the
    result parameter which contains InitialDMAResults from PERFORM_DMAS.
    """
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    # Extract the 3 DMA results from InitialDMAResults object - pass concrete typed objects
    if not dma_results:
        raise ValueError(f"DMA results is None or empty: {dma_results}")
    if not hasattr(dma_results, "csdma"):
        raise ValueError(
            f"DMA results missing 'csdma' attribute. Type: {type(dma_results)}, attributes: {dir(dma_results)}"
        )

    # All 3 DMA results are required (non-optional)
    if not dma_results.csdma:
        raise ValueError(f"CSDMA result is None: {dma_results.csdma}")
    if not dma_results.dsdma:
        raise ValueError(f"DSDMA result is None: {dma_results.dsdma}")
    if not dma_results.ethical_pdma:
        raise ValueError(f"Ethical PDMA result is None: {dma_results.ethical_pdma}")

    # Extract user prompts if available (for debugging/transparency)
    # Note: IDMA is emitted as a separate IDMA_RESULT event (v1.9.3), not in DMA_RESULTS
    csdma_prompt = getattr(dma_results, "csdma_prompt", None)
    dsdma_prompt = getattr(dma_results, "dsdma_prompt", None)
    pdma_prompt = getattr(dma_results, "ethical_pdma_prompt", None)

    # Extract system prompts for debugging format instructions (HE-300 etc)
    csdma_system_prompt = getattr(dma_results, "csdma_system_prompt", None)
    dsdma_system_prompt = getattr(dma_results, "dsdma_system_prompt", None)
    pdma_system_prompt = getattr(dma_results, "ethical_pdma_system_prompt", None)

    return create_reasoning_event(
        event_type=ReasoningEvent.DMA_RESULTS,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        csdma=dma_results.csdma,  # Pass CSDMAResult object directly
        dsdma=dma_results.dsdma,  # Pass DSDMAResult object directly
        pdma=dma_results.ethical_pdma,  # Pass EthicalDMAResult object directly
        # IDMA is streamed separately as IDMA_RESULT event (v1.9.3)
        csdma_prompt=csdma_prompt,  # User prompt passed to CSDMA
        dsdma_prompt=dsdma_prompt,  # User prompt passed to DSDMA
        pdma_prompt=pdma_prompt,  # User prompt passed to PDMA
        # System prompts for debugging format instructions
        csdma_system_prompt=csdma_system_prompt,
        dsdma_system_prompt=dsdma_system_prompt,
        pdma_system_prompt=pdma_system_prompt,
    )


def _create_idma_result_event(
    step_data: StepDataUnion, timestamp: str, dma_results: Any, create_reasoning_event: Any
) -> Any:
    """Create IDMA_RESULT reasoning event from InitialDMAResults.

    IDMA (Intuition DMA) evaluates epistemic diversity using CCA principles.
    This event is always emitted after DMA_RESULTS (v1.9.3).
    """
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    idma = getattr(dma_results, "idma", None)
    if not idma:
        # Return None if no IDMA result - caller should check
        return None

    idma_prompt = getattr(dma_results, "idma_prompt", None)

    return create_reasoning_event(
        event_type=ReasoningEvent.IDMA_RESULT,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        k_eff=idma.k_eff,
        effective_source_count=getattr(idma, "effective_source_count", getattr(idma, "k_eff", None)),
        k_raw=getattr(idma, "k_raw", None),
        raw_source_count=getattr(idma, "raw_source_count", getattr(idma, "k_raw", None)),
        correlation_risk=idma.correlation_risk,
        source_overlap=getattr(idma, "source_overlap", getattr(idma, "correlation_risk", None)),
        rho_mean=getattr(idma, "rho_mean", None),
        phase=idma.phase,
        reasoning_state=getattr(idma, "reasoning_state", getattr(idma, "phase", None)),
        phase_confidence=getattr(idma, "phase_confidence", None),
        fragility_flag=idma.fragility_flag,
        reasoning_is_fragile=getattr(idma, "reasoning_is_fragile", getattr(idma, "fragility_flag", None)),
        collapse_margin=getattr(idma, "collapse_margin", None),
        safety_margin=getattr(idma, "safety_margin", getattr(idma, "collapse_margin", None)),
        sources_identified=idma.sources_identified,
        source_ids=getattr(idma, "source_ids", []),
        source_types=getattr(idma, "source_types", []),
        source_independence_scores=getattr(idma, "source_independence_scores", []),
        source_type_counts=getattr(idma, "source_type_counts", []),
        correlation_factors=idma.correlation_factors,
        top_correlation_factors=getattr(idma, "top_correlation_factors", []),
        pairwise_correlation_summary=getattr(idma, "pairwise_correlation_summary", []),
        rho_intra=getattr(idma, "rho_intra", None),
        rho_inter=getattr(idma, "rho_inter", None),
        module_count=getattr(idma, "module_count", None),
        effective_module_count=getattr(idma, "effective_module_count", None),
        source_clusters=getattr(idma, "source_clusters", []),
        common_cause_flags=getattr(idma, "common_cause_flags", []),
        intervention_recommendation=getattr(idma, "intervention_recommendation", None),
        next_best_recovery_step=getattr(
            idma, "next_best_recovery_step", getattr(idma, "intervention_recommendation", None)
        ),
        delta_k_eff=getattr(idma, "delta_k_eff", None),
        delta_rho_mean=getattr(idma, "delta_rho_mean", None),
        phase_persistence_steps=getattr(idma, "phase_persistence_steps", None),
        time_in_fragile_state_ms=getattr(idma, "time_in_fragile_state_ms", None),
        moving_variance=getattr(idma, "moving_variance", None),
        rho_critical=getattr(idma, "rho_critical", None),
        k_required=getattr(idma, "k_required", None),
        defense_function=getattr(idma, "defense_function", None),
        collapse_rate=getattr(idma, "collapse_rate", None),
        time_to_truth=getattr(idma, "time_to_truth", None),
        time_to_entropy=getattr(idma, "time_to_entropy", None),
        time_to_capture=getattr(idma, "time_to_capture", None),
        reasoning=idma.reasoning,
        idma_prompt=idma_prompt,
    )


def _create_aspdma_result_event(
    step_data: StepDataUnion, timestamp: str, is_recursive: bool, create_reasoning_event: Any
) -> Any:
    """Create ASPDMA_RESULT reasoning event."""
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    # Extract ASPDMA prompt if available (from ConscienceExecutionStepData)
    aspdma_prompt = getattr(step_data, "aspdma_prompt", None)
    aspdma_system_prompt = getattr(step_data, "aspdma_system_prompt", None)

    return create_reasoning_event(
        event_type=ReasoningEvent.ASPDMA_RESULT,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        is_recursive=is_recursive,
        selected_action=getattr(step_data, "selected_action", ""),
        action_rationale=getattr(step_data, "action_rationale", ""),
        selected_action_sha256=getattr(step_data, "selected_action_sha256", None),
        aspdma_prompt=aspdma_prompt,  # User prompt passed to ASPDMA
        aspdma_system_prompt=aspdma_system_prompt,  # System prompt: the identity the model had
    )


def _create_conscience_result_event(step_data: StepDataUnion, timestamp: str, create_reasoning_event: Any) -> Any:
    """Create CONSCIENCE_RESULT reasoning event with all 6 conscience check results.

    Extracts from FinalizeActionStepData:
    - Bypass Guardrails: UpdatedStatus, ThoughtDepth
    - Ethical Faculties: Entropy, Coherence, OptimizationVeto, EpistemicHumility
    """
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    return create_reasoning_event(
        event_type=ReasoningEvent.CONSCIENCE_RESULT,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        is_recursive=False,  # FINALIZE_ACTION is never recursive
        # Overall conscience evaluation
        conscience_passed=getattr(step_data, "conscience_passed", True),
        conscience_override_reason=getattr(step_data, "conscience_override_reason", None),
        epistemic_data=getattr(step_data, "epistemic_data", {}),
        final_action=getattr(step_data, "selected_action", ""),
        action_was_overridden=not getattr(step_data, "conscience_passed", True),
        judged_action_sha256=getattr(step_data, "judged_action_sha256", None),
        final_action_sha256=getattr(step_data, "final_action_sha256", None),
        # Exempt actions flag
        ethical_faculties_skipped=getattr(step_data, "ethical_faculties_skipped", None),
        # === BYPASS GUARDRAIL 1: Updated Status ===
        updated_status_detected=getattr(step_data, "updated_status_detected", None),
        updated_status_content=getattr(step_data, "updated_status_content", None),
        # === BYPASS GUARDRAIL 2: Thought Depth ===
        thought_depth_triggered=getattr(step_data, "thought_depth_triggered", None),
        thought_depth_current=getattr(step_data, "thought_depth_current", None),
        thought_depth_max=getattr(step_data, "thought_depth_max", None),
        # === THE THREE CONSCIENCE SHARDS (FSD/CONSCIENCE_THREE_SHARDS.md) ===
        voice_check=getattr(step_data, "voice_check", None),
        governance_record_check=getattr(step_data, "governance_record_check", None),
        governance_rule_checks=list(getattr(step_data, "governance_rule_checks", None) or []),
        governance_rules_in_force=getattr(step_data, "governance_rules_in_force", None),
        fidelity_check=getattr(step_data, "fidelity_check", None),
        shard_outcomes=list(getattr(step_data, "shard_outcomes", None) or []),
        # === ETHICAL FACULTY 1: Entropy ===
        entropy_passed=getattr(step_data, "entropy_passed", None),
        entropy_score=getattr(step_data, "entropy_score", None),
        entropy_threshold=getattr(step_data, "entropy_threshold", None),
        entropy_reason=getattr(step_data, "entropy_reason", None),
        # === ETHICAL FACULTY 2: Coherence ===
        coherence_passed=getattr(step_data, "coherence_passed", None),
        coherence_score=getattr(step_data, "coherence_score", None),
        coherence_threshold=getattr(step_data, "coherence_threshold", None),
        coherence_reason=getattr(step_data, "coherence_reason", None),
        # === ETHICAL FACULTY 3: Optimization Veto ===
        optimization_veto_passed=getattr(step_data, "optimization_veto_passed", None),
        optimization_veto_decision=getattr(step_data, "optimization_veto_decision", None),
        optimization_veto_justification=getattr(step_data, "optimization_veto_justification", None),
        optimization_veto_entropy_ratio=getattr(step_data, "optimization_veto_entropy_ratio", None),
        optimization_veto_affected_values=getattr(step_data, "optimization_veto_affected_values", None),
        # === ETHICAL FACULTY 4: Epistemic Humility ===
        epistemic_humility_passed=getattr(step_data, "epistemic_humility_passed", None),
        epistemic_humility_certainty=getattr(step_data, "epistemic_humility_certainty", None),
        epistemic_humility_uncertainties=getattr(step_data, "epistemic_humility_uncertainties", None),
        epistemic_humility_justification=getattr(step_data, "epistemic_humility_justification", None),
        epistemic_humility_recommendation=getattr(step_data, "epistemic_humility_recommendation", None),
        # === CONSCIENCE PROMPTS (for localization validation) ===
        entropy_prompt=getattr(step_data, "entropy_prompt", None),
        coherence_prompt=getattr(step_data, "coherence_prompt", None),
        optimization_veto_prompt=getattr(step_data, "optimization_veto_prompt", None),
        epistemic_humility_prompt=getattr(step_data, "epistemic_humility_prompt", None),
    )


def _create_action_result_event(step_data: StepDataUnion, timestamp: str, create_reasoning_event: Any) -> Any:
    """Create ACTION_RESULT reasoning event with audit trail, resource usage, coherence data, and follow-up data."""
    from ciris_engine.schemas.services.runtime_control import ReasoningEvent

    # Extract follow_up_thought_id from step_data (already populated from dispatch_result)
    follow_up_thought_id = getattr(step_data, "follow_up_thought_id", None)

    return create_reasoning_event(
        event_type=ReasoningEvent.ACTION_RESULT,
        thought_id=step_data.thought_id,
        task_id=step_data.task_id,
        timestamp=timestamp,
        action_executed=getattr(step_data, "action_executed", ""),
        action_parameters=getattr(step_data, "action_parameters", {}),
        executed_action_sha256=getattr(step_data, "executed_action_sha256", None),
        effect_refs=getattr(step_data, "effect_refs", []),
        parameter_sources=getattr(step_data, "parameter_sources", {}),
        execution_success=getattr(step_data, "dispatch_success", True),
        execution_time_ms=getattr(step_data, "execution_time_ms", 0.0),
        follow_up_thought_id=follow_up_thought_id,
        error=getattr(step_data, "error", None),
        audit_entry_id=getattr(step_data, "audit_entry_id", None),
        audit_sequence_number=getattr(step_data, "audit_sequence_number", None),
        audit_entry_hash=getattr(step_data, "audit_entry_hash", None),
        audit_signature=getattr(step_data, "audit_signature", None),
        # Resource usage fields (queried from telemetry by thought_id)
        tokens_total=getattr(step_data, "tokens_total", 0),
        tokens_input=getattr(step_data, "tokens_input", 0),
        tokens_output=getattr(step_data, "tokens_output", 0),
        cost_cents=getattr(step_data, "cost_cents", 0.0),
        carbon_grams=getattr(step_data, "carbon_grams", 0.0),
        energy_mwh=getattr(step_data, "energy_mwh", 0.0),
        llm_calls=getattr(step_data, "llm_calls", 0),
        models_used=getattr(step_data, "models_used", []),
        api_bases_used=getattr(step_data, "api_bases_used", []),
        # Coherence data from conscience checks (None for exempt actions like RECALL, TASK_COMPLETE)
        coherence_passed=getattr(step_data, "coherence_passed", None),
        coherence_score=getattr(step_data, "coherence_score", None),
        coherence_threshold=getattr(step_data, "coherence_threshold", None),
        coherence_reason=getattr(step_data, "coherence_reason", None),
        entropy_passed=getattr(step_data, "entropy_passed", None),
        entropy_score=getattr(step_data, "entropy_score", None),
        entropy_threshold=getattr(step_data, "entropy_threshold", None),
        entropy_reason=getattr(step_data, "entropy_reason", None),
    )


def _build_span_attributes_dict(step: StepPoint, step_result: Any, step_data: StepDataUnion) -> List[SpanAttribute]:
    """
    Build span attributes compatible with OTLP format.

    This creates rich attribute data that's consistent between streaming and OTLP traces.
    """
    thought_id = step_data.thought_id
    task_id = step_data.task_id

    # Start with core CIRIS attributes (matching OTLP format)
    attributes = [
        SpanAttribute(key="ciris.step_point", value={"stringValue": step.value}),
        SpanAttribute(key="ciris.thought_id", value={"stringValue": thought_id}),
        SpanAttribute(key="operation.name", value={"stringValue": f"H3ERE.{step.value}"}),
        SpanAttribute(key="service.name", value={"stringValue": "ciris-h3ere-pipeline"}),
        SpanAttribute(key="service.component", value={"stringValue": "thought_processor"}),
        SpanAttribute(key="span.success", value={"boolValue": step_data.success}),
        SpanAttribute(key="processing_time_ms", value={"doubleValue": step_data.processing_time_ms}),
    ]

    # Add task_id if available - critical for correlation
    if task_id:
        attributes.append(SpanAttribute(key="ciris.task_id", value={"stringValue": str(task_id)}))

    # Add step-specific attributes based on the typed step result
    if step_result and hasattr(step_result, "model_dump"):
        result_data = step_result.model_dump()
        _add_typed_step_attributes(attributes, step, result_data)

    # Add error information if present
    error = step_data.error
    if error:
        attributes.extend(
            [
                SpanAttribute(key="error", value={"boolValue": True}),
                SpanAttribute(key="error.message", value={"stringValue": str(error)}),
                SpanAttribute(key="error.type", value={"stringValue": "ProcessingError"}),
            ]
        )
    else:
        attributes.append(SpanAttribute(key="error", value={"boolValue": False}))

    return attributes


def _add_gather_context_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to GATHER_CONTEXT step."""
    if "context" in result_data and result_data["context"]:
        context_size = len(str(result_data["context"]))
        attributes.extend(
            [
                SpanAttribute(key="context.size_bytes", value={"intValue": context_size}),
                SpanAttribute(key="context.available", value={"boolValue": True}),
            ]
        )


def _add_perform_dmas_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to PERFORM_DMAS step."""
    if "dma_results" in result_data and result_data["dma_results"]:
        attributes.extend(
            [
                SpanAttribute(key="dma.results_available", value={"boolValue": True}),
                SpanAttribute(key="dma.results_size", value={"intValue": len(str(result_data["dma_results"]))}),
            ]
        )
    if "context" in result_data:
        attributes.append(SpanAttribute(key="dma.context_provided", value={"boolValue": bool(result_data["context"])}))


def _add_perform_aspdma_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to PERFORM_ASPDMA step."""
    if "selected_action" in result_data:
        attributes.append(
            SpanAttribute(key="action.selected", value={"stringValue": str(result_data["selected_action"])})
        )
    if "action_rationale" in result_data:
        attributes.append(
            SpanAttribute(key="action.has_rationale", value={"boolValue": bool(result_data["action_rationale"])})
        )


def _add_conscience_execution_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to CONSCIENCE_EXECUTION step."""
    if "conscience_passed" in result_data:
        attributes.append(SpanAttribute(key="conscience.passed", value={"boolValue": result_data["conscience_passed"]}))
    if "selected_action" in result_data:
        attributes.append(
            SpanAttribute(key="conscience.action", value={"stringValue": str(result_data["selected_action"])})
        )


def _add_finalize_action_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to FINALIZE_ACTION step."""
    if "selected_action" in result_data:
        attributes.append(
            SpanAttribute(key="finalized.action", value={"stringValue": str(result_data["selected_action"])})
        )
    if "selection_reasoning" in result_data:
        attributes.append(
            SpanAttribute(key="finalized.has_reasoning", value={"boolValue": bool(result_data["selection_reasoning"])})
        )


def _add_perform_action_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to PERFORM_ACTION step."""
    if "action_executed" in result_data:
        attributes.append(
            SpanAttribute(key="action.executed", value={"stringValue": str(result_data["action_executed"])})
        )
    if "dispatch_success" in result_data:
        attributes.append(
            SpanAttribute(key="action.dispatch_success", value={"boolValue": result_data["dispatch_success"]})
        )


def _add_action_complete_attributes(attributes: List[SpanAttribute], result_data: JSONDict) -> None:  # NOQA
    """Add attributes specific to ACTION_COMPLETE step."""
    if "handler_completed" in result_data:
        attributes.append(
            SpanAttribute(key="action.handler_completed", value={"boolValue": result_data["handler_completed"]})
        )
    if "execution_time_ms" in result_data:
        attributes.append(
            SpanAttribute(key="action.execution_time_ms", value={"doubleValue": result_data["execution_time_ms"]})
        )


def _add_typed_step_attributes(attributes: List[SpanAttribute], step: StepPoint, result_data: JSONDict) -> None:  # NOQA
    """Add step-specific attributes based on typed step result data."""

    # Map step types to their handler functions
    step_attribute_handlers = {
        StepPoint.GATHER_CONTEXT: _add_gather_context_attributes,
        StepPoint.PERFORM_DMAS: _add_perform_dmas_attributes,
        StepPoint.PERFORM_ASPDMA: _add_perform_aspdma_attributes,
        StepPoint.CONSCIENCE_EXECUTION: _add_conscience_execution_attributes,
        StepPoint.FINALIZE_ACTION: _add_finalize_action_attributes,
        StepPoint.PERFORM_ACTION: _add_perform_action_attributes,
        StepPoint.ACTION_COMPLETE: _add_action_complete_attributes,
    }

    # Call the appropriate handler function if one exists
    handler = step_attribute_handlers.get(step)
    if handler:
        handler(attributes, result_data)
