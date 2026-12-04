import asyncio
import logging
import sys
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional, TypeVar, Union

# Python 3.10 compatibility: asyncio.timeout was added in Python 3.11
if sys.version_info >= (3, 11):
    _async_timeout = asyncio.timeout
else:

    @asynccontextmanager
    async def _async_timeout(delay: float) -> AsyncGenerator[None, None]:
        """Python 3.10 compatible timeout context manager."""
        loop = asyncio.get_event_loop()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("No current task")

        timed_out = False

        def timeout_callback() -> None:
            nonlocal timed_out
            timed_out = True
            task.cancel()  # type: ignore[union-attr]

        handle = loop.call_later(delay, timeout_callback)
        try:
            yield
        except asyncio.CancelledError:
            handle.cancel()
            if timed_out:
                raise asyncio.TimeoutError() from None
            else:
                raise  # Re-raise CancelledError if not from timeout
        else:
            handle.cancel()


from ciris_engine.logic import persistence
from ciris_engine.logic.config.llm_budget import (
    MIN_USEFUL_ATTEMPT_S,
    Deadline,
    active_budget,
    attempt_timeout,
    llm_call_deadline,
)
from ciris_engine.logic.conscience.transport import categorize_conscience_error, is_worth_another_attempt
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.processors.support.thought_escalation import escalate_dma_failure
from ciris_engine.logic.utils import hedging
from ciris_engine.schemas.dma.faculty import EnhancedDMAInputs
from ciris_engine.schemas.dma.results import (
    ActionSelectionDMAResult,
    CSDMAResult,
    DSDMAResult,
    EthicalDMAResult,
    IDMAResult,
)
from ciris_engine.schemas.persistence.core import CorrelationUpdateRequest
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.runtime.system_context import ThoughtState
from ciris_engine.schemas.telemetry.core import (
    CorrelationType,
    ServiceCorrelation,
    ServiceCorrelationStatus,
    TraceContext,
)
from ciris_engine.schemas.types import JSONDict

from .action_selection_pdma import ActionSelectionPDMAEvaluator
from .csdma import CSDMAEvaluator
from .dsaspdma import DSASPDMAEvaluator
from .dsdma_base import BaseDSDMA
from .exceptions import DMAFailure
from .idma import IDMAEvaluator
from .fsaspdma import FSASPDMAEvaluator
from .msaspdma import MSASPDMAEvaluator
from .rsaspdma import RSASPDMAEvaluator
from .tkaspdma import TKASPDMAEvaluator, TKASPDMALLMResult
from .pdma import EthicalPDMAEvaluator
from .tsaspdma import TSASPDMAEvaluator

if TYPE_CHECKING:
    from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
    from ciris_engine.schemas.adapters.tools import ToolInfo
    from ciris_engine.logic.dma.conscience_feedback import ConscienceFeedback

logger = logging.getLogger(__name__)


#: The shortest DMA attempt worth starting against a thought deadline. A DMA
#: is one structured LLM call (observed 2-14s on hosted providers), so a try
#: with less than ~10s left is mostly a request we will cancel. When the
#: per-try itself is shorter (tests, an operator override) the per-try is the
#: floor instead.


async def run_dma_with_retries(
    run_fn: Callable[..., Awaitable[Any]],
    *args: Any,
    retry_limit: Optional[int] = None,
    timeout_seconds: Optional[float] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    deadline: Optional[Deadline] = None,
    **kwargs: Any,
) -> Any:
    """Run a DMA function with retry logic.

    `retry_limit` (attempts) and `timeout_seconds` (per try) default to the
    active LLM budget profile, read at call time (CIRISAgent#1186;
    CIRIS_DMA_TIMEOUT / CIRIS_DMA_ATTEMPTS still override through it). With a
    thought `deadline`, each try is clamped to what is left of it and no try
    starts once the remainder is below a useful attempt.

    Attempts follow the deadline: with one, a thought keeps trying while the
    deadline still affords a useful attempt, up to the profile's
    `dma_attempt_cap` (never fewer than `retry_limit`). Without one, exactly
    `retry_limit` attempts, as before.

    ONE retry policy for every DMA and conscience shard
    (``transport.is_worth_another_attempt``): every failure gets another
    attempt, an unrecognised one included, except the ones a fresh request
    cannot fix (auth, model not available, context overflow, an open breaker,
    rate limit, an unfunded account). Either way an exhausted DMA raises
    DMAFailure: nothing here ever fails open.

    A SLOW attempt is hedged, not abandoned: past the DMA's recent p95 latency
    the next attempt starts beside it, the first answer wins and the other is
    cancelled. A late reply to the first attempt is therefore taken rather than
    thrown away. At most two attempts are in flight, every one counts toward the
    attempt cap and stays inside the thought deadline, and a profile with one
    attempt (a local single-slot model) never hedges.
    """
    budget = active_budget()
    if retry_limit is None:
        retry_limit = budget.dma_attempts
    if timeout_seconds is None:
        timeout_seconds = budget.dma_per_try_s
    max_attempts = max(retry_limit, budget.dma_attempt_cap) if deadline is not None else retry_limit
    name = run_fn.__name__
    if time_service and "time_service" not in kwargs:
        kwargs["time_service"] = time_service

    async def one_attempt(this_try_s: float) -> Any:
        async with _async_timeout(this_try_s):
            # The bus reads this to decide whether waiting out an open
            # breaker's recovery fits inside this attempt.
            with llm_call_deadline(this_try_s):
                return await run_fn(*args, **kwargs)

    attempt = 0
    last_error: Optional[Exception] = None
    #: In-flight attempts: task -> (attempt number, monotonic start).
    live: Dict["asyncio.Task[Any]", tuple[int, float]] = {}
    can_launch = True
    may_hedge = max_attempts > 1

    def launch(hedge: bool = False) -> bool:
        """Start the next attempt, or record why the deadline cannot afford one."""
        nonlocal attempt, last_error, can_launch
        if attempt >= max_attempts:
            can_launch = False
            return False
        this_try_s = attempt_timeout(timeout_seconds, deadline)
        if this_try_s is None:
            can_launch = False
            remaining = deadline.remaining() if deadline is not None else 0.0
            if attempt >= retry_limit and last_error is not None:
                # A deadline-bought extra attempt that no longer fits: the
                # failure to report is the real one we already have.
                return False
            if not live:
                logger.error(
                    "DMA %s: thought deadline has %.1fs left, too little for attempt %s/%s -- giving up",
                    name,
                    remaining,
                    attempt + 1,
                    max_attempts,
                )
                last_error = TimeoutError(
                    f"thought deadline exhausted ({remaining:.1f}s left) before attempt {attempt + 1}/{max_attempts}"
                    + (f"; last error: {last_error}" if last_error is not None else "")
                )
            return False
        attempt += 1
        if not hedge:
            hedging.note_attempt()
        live[asyncio.create_task(one_attempt(this_try_s))] = (attempt, time.monotonic())
        return True

    try:
        launch()
        while live:
            # HEDGE, don't abandon (the "tail at scale" pattern). A slow attempt is
            # not cancelled for its retry: the next attempt starts beside it and the
            # first answer wins. A reply that lands after the retry started is taken,
            # and the retry cancelled, instead of being thrown away.
            hedge_in: Optional[float] = None
            hedge_at = hedging.hedge_after_s(name) if may_hedge else None
            if len(live) == 1 and can_launch and hedge_at is not None:
                (only_n, started), = live.values()
                hedge_in = max(0.0, hedge_at - (time.monotonic() - started))
            done, _ = await asyncio.wait(live, timeout=hedge_in, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                # Spent from the process-wide hedge budget; refused, this call
                # waits out its own attempt exactly as before hedging existed.
                if not hedging.try_hedge():
                    may_hedge = False
                    continue
                if launch(hedge=True):
                    logger.warning(
                        "[HEDGE] DMA %s attempt %s has not answered after %.1fs -- attempt %s starts beside it; "
                        "the first answer wins and the other is cancelled",
                        name,
                        only_n,
                        time.monotonic() - started,
                        attempt,
                    )
                continue
            for task in done:
                n, started = live.pop(task)
                error = task.exception() if not task.cancelled() else asyncio.CancelledError()
                if error is None:
                    hedging.record_latency(name, time.monotonic() - started)
                    if live:
                        logger.info(
                            "[HEDGE] DMA %s attempt %s answered first after %.1fs; cancelling attempt(s) %s",
                            name,
                            n,
                            time.monotonic() - started,
                            sorted(other for other, _ in live.values()),
                        )
                    return task.result()
                last_error = error if isinstance(error, Exception) else RuntimeError(repr(error))
                if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
                    logger.error("DMA %s timed out on attempt %s", name, n)
                    retryable = True
                else:
                    category = categorize_conscience_error(last_error)
                    retryable = is_worth_another_attempt(last_error, category)
                    # Ensure we never log empty error messages
                    error_msg = str(error).replace("\n", " ").strip() or f"<{type(error).__name__} with no message>"
                    if not retryable:
                        logger.warning(
                            "DMA %s attempt %s failed (%s, not retried): %s", name, n, category, error_msg[:200]
                        )
                        can_launch = False
                    elif n == 1:
                        logger.warning("DMA %s attempt %s failed (%s): %s", name, n, category, error_msg[:200])
                    elif n == max_attempts:
                        logger.warning(
                            "DMA %s final attempt %s failed (same error repeated %s times)", name, n, n - 1
                        )
                # A failed attempt with nothing else in flight: try again now. With
                # a hedge still running, it keeps going and may yet answer.
                if retryable and not live and can_launch:
                    await asyncio.sleep(0.1)  # 100ms delay
                    launch()
    finally:
        for task in live:
            task.cancel()
        if live:
            await asyncio.gather(*live, return_exceptions=True)

    thought_arg = next(
        (arg for arg in args if isinstance(arg, (Thought, ProcessingQueueItem))),
        None,
    )

    if thought_arg is not None and last_error is not None and time_service is not None:
        escalate_dma_failure(thought_arg, run_fn.__name__, last_error, attempt, time_service)

    # Ensure DMAFailure has meaningful error context
    last_error_msg = str(last_error).strip() if last_error else "unknown error"
    if not last_error_msg:
        last_error_msg = f"<{type(last_error).__name__} with no message>"

    # Emit error to UI (fire and forget - don't block on emission)
    from ciris_engine.logic.utils import error_emitter

    task = asyncio.create_task(
        error_emitter.emit_dma_failure(
            dma_name=run_fn.__name__,
            error_summary=last_error_msg[:80],
        )
    )
    # Register task to prevent garbage collection warnings
    task.add_done_callback(lambda t: None)

    raise DMAFailure(f"{run_fn.__name__} failed after {attempt} attempts: {last_error_msg}")


async def run_pdma(
    evaluator: EthicalPDMAEvaluator,
    thought: ProcessingQueueItem,
    context: Optional[ThoughtState] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> EthicalDMAResult:
    """Run the Ethical PDMA for the given thought."""
    logger.debug(f"[DEBUG TIMING] run_pdma START for thought {thought.thought_id}")
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for PDMA execution
    trace_id = f"task_{thought.source_task_id or 'unknown'}_{thought.thought_id}"
    span_id = f"pdma_{thought.thought_id}"
    parent_span_id = f"thought_processor_{thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_ethical_pdma",
        span_kind="internal",
        baggage={"thought_id": thought.thought_id, "task_id": thought.source_task_id or "", "dma_type": "ethical_pdma"},
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="EthicalPDMAEvaluator",
        action_type="evaluate",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": thought.thought_id,
            "task_id": thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "ethical_pdma",
            "trace_depth": "3",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        ctx = context
        if ctx is None:
            context_data = getattr(thought, "context", None)
            if context_data is None:
                context_data = getattr(thought, "initial_context", None)

            if context_data is None:
                raise DMAFailure(f"No context available for thought {thought.thought_id}")

            if isinstance(context_data, ThoughtState):
                ctx = context_data
            elif isinstance(context_data, dict):
                try:
                    ctx = ThoughtState.model_validate(context_data)
                except Exception as e:  # noqa: BLE001
                    raise DMAFailure(f"Invalid context for thought {thought.thought_id}: {e}") from e
            else:
                raise DMAFailure(f"Unsupported context type {type(context_data)} for thought {thought.thought_id}")

        logger.debug(f"[DEBUG TIMING] About to call evaluator.evaluate for PDMA on thought {thought.thought_id}")
        result = await evaluator.evaluate(thought, context=ctx)

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": (
                        f"Ethical weighing completed: ethical_alignment={result.ethical_alignment_score:.2f}, "
                        f"plausibility={result.plausibility_score:.2f}, domain_alignment={result.domain_alignment:.2f}, "
                        f"weight_alignment={result.weight_alignment_score:.2f}"
                    ),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_csdma(
    evaluator: CSDMAEvaluator,
    thought: ProcessingQueueItem,
    context: Optional[Any] = None,  # Accept Any - CSDMA handles its own context internally
    time_service: Optional["TimeServiceProtocol"] = None,
) -> CSDMAResult:
    """Run the CSDMA for the given thought."""
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for CSDMA execution
    trace_id = f"task_{thought.source_task_id or 'unknown'}_{thought.thought_id}"
    span_id = f"csdma_{thought.thought_id}"
    parent_span_id = f"thought_processor_{thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_csdma",
        span_kind="internal",
        baggage={"thought_id": thought.thought_id, "task_id": thought.source_task_id or "", "dma_type": "csdma"},
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="CSDMAEvaluator",
        action_type="evaluate_thought",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": thought.thought_id,
            "task_id": thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "csdma",
            "trace_depth": "3",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        # Pass context through to CSDMA evaluate() - it handles its own context internally
        result = await evaluator.evaluate(thought, context=context)

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": "CSDMA evaluation completed",
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_dsdma(
    dsdma: BaseDSDMA,
    thought: ProcessingQueueItem,
    context: Optional[JSONDict] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> DSDMAResult:
    """Run the domain-specific DMA using profile-driven configuration."""
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for DSDMA execution
    trace_id = f"task_{thought.source_task_id or 'unknown'}_{thought.thought_id}"
    span_id = f"dsdma_{thought.thought_id}"
    parent_span_id = f"thought_processor_{thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_dsdma",
        span_kind="internal",
        baggage={"thought_id": thought.thought_id, "task_id": thought.source_task_id or "", "dma_type": "dsdma"},
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="BaseDSDMA",
        action_type="evaluate",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": thought.thought_id,
            "task_id": thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "dsdma",
            "trace_depth": "3",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        # Use evaluate method which handles JSONDict to DMAInputData conversion
        result = await dsdma.evaluate(thought, current_context=context)

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": "DSDMA evaluation completed",
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_idma(
    evaluator: IDMAEvaluator,
    thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> IDMAResult:
    """Run the Intuition Decision Making Algorithm (IDMA) for the given thought.

    IDMA runs in the first pass beside PDMA and is shown no other evaluator's output. It reads what the signed
    rules in force give this sender for this request, what the reply or act must carry, whether a requested change
    is signed or only stated, what has already run in this task, and what is missing.
    """
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for IDMA execution
    trace_id = f"task_{thought.source_task_id or 'unknown'}_{thought.thought_id}"
    span_id = f"idma_{thought.thought_id}"
    parent_span_id = f"thought_processor_{thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_idma",
        span_kind="internal",
        baggage={"thought_id": thought.thought_id, "task_id": thought.source_task_id or "", "dma_type": "idma"},
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="IDMAEvaluator",
        action_type="evaluate",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": thought.thought_id,
            "task_id": thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "idma",
            "trace_depth": "3",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        result = await evaluator.evaluate(thought, context=context)

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": (
                        f"IDMA completed: rule_outcome={result.rule_outcome}, "
                        f"change_standing={result.change_standing}, missing={len(result.missing)}"
                    ),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_action_selection_pdma(
    evaluator: ActionSelectionPDMAEvaluator,
    triaged_inputs: Union[JSONDict, EnhancedDMAInputs],
    time_service: Optional["TimeServiceProtocol"] = None,
) -> ActionSelectionDMAResult:
    """Select the next handler action using the triaged DMA results."""

    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Handle both dict and EnhancedDMAInputs
    if isinstance(triaged_inputs, EnhancedDMAInputs):
        original_thought = triaged_inputs.original_thought
    else:
        original_thought = triaged_inputs.get("original_thought", {})

    thought_id = original_thought.thought_id if hasattr(original_thought, "thought_id") else "unknown"
    task_id = original_thought.source_task_id if hasattr(original_thought, "source_task_id") else "unknown"

    logger.debug(f"run_action_selection_pdma: Starting evaluation for thought {thought_id}")

    # Create trace for action selection PDMA execution
    trace_id = f"task_{task_id}_{thought_id}"
    span_id = f"action_selection_pdma_{thought_id}"
    parent_span_id = f"thought_processor_{thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_action_selection_pdma",
        span_kind="internal",
        baggage={"thought_id": thought_id, "task_id": task_id, "dma_type": "action_selection_pdma"},
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="ActionSelectionPDMAEvaluator",
        action_type="evaluate",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": thought_id,
            "task_id": task_id,
            "component_type": "dma",
            "dma_type": "action_selection_pdma",
            "trace_depth": "3",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        # Handle both dict and EnhancedDMAInputs
        if isinstance(triaged_inputs, EnhancedDMAInputs):
            enhanced_inputs = triaged_inputs
        else:
            # Convert dict to EnhancedDMAInputs
            enhanced_inputs = EnhancedDMAInputs(
                original_thought=triaged_inputs["original_thought"],
                ethical_pdma_result=triaged_inputs["ethical_pdma_result"],
                csdma_result=triaged_inputs.get("csdma_result"),
                dsdma_result=triaged_inputs.get("dsdma_result"),
                idma_result=triaged_inputs.get("idma_result"),
                current_thought_depth=triaged_inputs["current_thought_depth"],
                max_rounds=triaged_inputs["max_rounds"],
                processing_context=triaged_inputs.get("processing_context"),
                permitted_actions=triaged_inputs.get("permitted_actions", []),
                agent_identity=triaged_inputs.get("agent_identity", {}),
                faculty_evaluations=triaged_inputs.get("faculty_evaluations"),
                faculty_enhanced=triaged_inputs.get("faculty_enhanced", False),
                recursive_evaluation=triaged_inputs.get("recursive_evaluation", False),
                conscience_feedback=triaged_inputs.get("conscience_feedback"),
                images=triaged_inputs.get("images", []),  # Pass through images for vision
            )

        result = await evaluator.evaluate(enhanced_inputs)

        logger.debug(f"run_action_selection_pdma: Evaluation completed. Result type: {type(result)}, Result: {result}")
        if hasattr(result, "selected_action"):
            logger.debug(f"run_action_selection_pdma: Selected action: {result.selected_action}")
            if result.selected_action == HandlerActionType.OBSERVE:
                logger.debug("OBSERVE ACTION: run_action_selection_pdma returning OBSERVE action successfully")

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": f"Action selected: {result.selected_action if result and hasattr(result, 'selected_action') else 'none'}",
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_dsaspdma(
    evaluator: DSASPDMAEvaluator,
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> ActionSelectionDMAResult:
    """Run the Deferral-Specific Action Selection PDMA (DSASPDMA).

    ``conscience_feedback`` is the veto from a conscience retry (#1366 item 1);
    None on a first pass.
    """

    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    trace_id = f"task_{original_thought.source_task_id or 'unknown'}_{original_thought.thought_id}"
    span_id = f"dsaspdma_{original_thought.thought_id}"
    parent_span_id = f"action_selection_pdma_{original_thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_dsaspdma",
        span_kind="internal",
        baggage={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "dma_type": "dsaspdma",
        },
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="DSASPDMAEvaluator",
        action_type="evaluate_deferral_action",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "dsaspdma",
            "trace_depth": "4",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    persistence.add_correlation(correlation, time_service)

    try:
        result = await evaluator.evaluate_deferral_action(
            aspdma_result=aspdma_result,
            original_thought=original_thought,
            context=context,
            conscience_feedback=conscience_feedback,
        )

        end_time = time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "true",
                "result_summary": f"DSASPDMA completed: action={result.selected_action}",
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)
        return result

    except Exception as e:
        end_time = time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "false",
                "error_message": str(e),
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.FAILED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)
        raise


#: What a second pass returns: an action (the memory verbs) or the task-complete survey's answer.
_SecondPassResult = TypeVar("_SecondPassResult", ActionSelectionDMAResult, TKASPDMALLMResult)


async def _run_memory_second_pass(
    name: str,
    evaluate: Callable[..., Awaitable[_SecondPassResult]],
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> _SecondPassResult:
    """Run one memory verb's second pass under a trace span.

    MSASPDMA, RSASPDMA and FSASPDMA differ in the evaluator and the verb, not in
    how the call is traced, so the span lives here once. ``name`` is the
    evaluator's short name (``msaspdma``); ``evaluate`` is its verb-specific
    entry point.
    """

    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    trace_id = f"task_{original_thought.source_task_id or 'unknown'}_{original_thought.thought_id}"
    span_id = f"{name}_{original_thought.thought_id}"
    parent_span_id = f"action_selection_pdma_{original_thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name=f"run_{name}",
        span_kind="internal",
        baggage={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "dma_type": name,
        },
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name=f"{name.upper()}Evaluator",
        action_type=f"{name}_second_pass",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": name,
            "trace_depth": "4",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    persistence.add_correlation(correlation, time_service)

    try:
        result = await evaluate(
            aspdma_result=aspdma_result,
            original_thought=original_thought,
            context=context,
            conscience_feedback=conscience_feedback,
        )

        end_time = time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "true",
                "result_summary": f"{name.upper()} completed: {_second_pass_summary(result)}",
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)
        return result

    except Exception as e:
        end_time = time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "false",
                "error_message": str(e),
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.FAILED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)
        raise


def _second_pass_summary(result: Union[ActionSelectionDMAResult, TKASPDMALLMResult]) -> str:
    """One line for the trace span: the action a second pass settled on, or that the survey answered."""
    if isinstance(result, TKASPDMALLMResult):
        return "survey answered"
    return f"action={result.selected_action}"


async def run_tkaspdma(
    evaluator: TKASPDMAEvaluator,
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> TKASPDMALLMResult:
    """Run the task-complete survey (TKASPDMA). It returns its answer, never an action."""
    return await _run_memory_second_pass(
        "tkaspdma",
        evaluator.survey_completed_task,
        aspdma_result,
        original_thought,
        context,
        time_service,
        conscience_feedback,
    )


async def run_msaspdma(
    evaluator: MSASPDMAEvaluator,
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> ActionSelectionDMAResult:
    """Run the Memorize-Specific Action Selection PDMA (MSASPDMA)."""
    return await _run_memory_second_pass(
        "msaspdma",
        evaluator.evaluate_memorize_action,
        aspdma_result,
        original_thought,
        context,
        time_service,
        conscience_feedback,
    )


async def run_rsaspdma(
    evaluator: RSASPDMAEvaluator,
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> ActionSelectionDMAResult:
    """Run the Recall-Specific Action Selection PDMA (RSASPDMA)."""
    return await _run_memory_second_pass(
        "rsaspdma",
        evaluator.evaluate_recall_action,
        aspdma_result,
        original_thought,
        context,
        time_service,
        conscience_feedback,
    )


async def run_fsaspdma(
    evaluator: FSASPDMAEvaluator,
    aspdma_result: ActionSelectionDMAResult,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> ActionSelectionDMAResult:
    """Run the Forget-Specific Action Selection PDMA (FSASPDMA)."""
    return await _run_memory_second_pass(
        "fsaspdma",
        evaluator.evaluate_forget_action,
        aspdma_result,
        original_thought,
        context,
        time_service,
        conscience_feedback,
    )


async def run_tsaspdma(
    evaluator: TSASPDMAEvaluator,
    tool_name: str,
    tool_info: "ToolInfo",
    aspdma_reasoning: str,
    original_thought: ProcessingQueueItem,
    context: Optional[Any] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    context_enrichment: Optional[Dict[str, Any]] = None,
    conscience_feedback: Optional["ConscienceFeedback"] = None,
) -> ActionSelectionDMAResult:
    """Run the Tool-Specific Action Selection PDMA (TSASPDMA).

    TSASPDMA is invoked AFTER ASPDMA selects a TOOL action.
    It reasons about and infers appropriate parameters from context
    using the tool's schema and documentation.

    Args:
        context_enrichment: Pre-run tool results (e.g., ha_list_entities)
                           containing available resources for parameter selection.

    Can return:
    - TOOL: Proceed with execution (parameters inferred from context)
    - SPEAK: Ask user for clarification
    - PONDER: Reconsider the approach
    """
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for TSASPDMA execution
    trace_id = f"task_{original_thought.source_task_id or 'unknown'}_{original_thought.thought_id}"
    span_id = f"tsaspdma_{original_thought.thought_id}_{tool_name}"
    parent_span_id = f"action_selection_pdma_{original_thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_tsaspdma",
        span_kind="internal",
        baggage={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "dma_type": "tsaspdma",
            "tool_name": tool_name,
        },
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="TSASPDMAEvaluator",
        action_type="evaluate_tool_action",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "tsaspdma",
            "tool_name": tool_name,
            "trace_depth": "4",  # Nested under ASPDMA
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    if time_service:
        persistence.add_correlation(correlation, time_service)

    try:
        result = await evaluator.evaluate_tool_action(
            tool_name=tool_name,
            tool_info=tool_info,
            aspdma_reasoning=aspdma_reasoning,
            original_thought=original_thought,
            context=context,
            context_enrichment=context_enrichment,
            conscience_feedback=conscience_feedback,
        )

        # Update correlation with success
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "true",
                    "result_summary": f"TSASPDMA completed: action={result.selected_action}",
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.COMPLETED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        if time_service:
            end_time = time_service.now()
            update_req = CorrelationUpdateRequest(
                correlation_id=correlation.correlation_id,
                response_data={
                    "success": "false",
                    "error_message": str(e),
                    "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                    "response_timestamp": end_time.isoformat(),
                },
                status=ServiceCorrelationStatus.FAILED,
                metric_value=None,
                tags=None,
            )
            persistence.update_correlation(update_req, time_service)
        raise


async def run_tsaspdma_correction(
    evaluator: TSASPDMAEvaluator,
    requested_tool_name: str,
    available_tools: List["ToolInfo"],
    aspdma_reasoning: str,
    original_thought: ProcessingQueueItem,
    time_service: Optional["TimeServiceProtocol"] = None,
    context: Optional[Any] = None,
) -> ActionSelectionDMAResult:
    """Run TSASPDMA in correction mode when ASPDMA selected a non-existent tool.

    CORRECTION MODE: ASPDMA hallucinated a tool name that doesn't exist.
    TSASPDMA reviews available tools and either:
    - Corrects to the right tool (returns TOOL with corrected tool_name)
    - Asks for clarification (returns SPEAK)
    - Reconsiders approach (returns PONDER)
    """
    if not time_service:
        raise RuntimeError("TimeService is required for DMA execution")
    start_time = time_service.now()

    # Create trace for TSASPDMA correction execution
    trace_id = f"task_{original_thought.source_task_id or 'unknown'}_{original_thought.thought_id}"
    span_id = f"tsaspdma_correction_{original_thought.thought_id}_{requested_tool_name}"
    parent_span_id = f"action_selection_pdma_{original_thought.thought_id}"

    trace_context = TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_name="run_tsaspdma_correction",
        span_kind="internal",
        baggage={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "dma_type": "tsaspdma_correction",
            "requested_tool": requested_tool_name,
            "available_tools_count": str(len(available_tools)),
        },
    )

    correlation = ServiceCorrelation(
        correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
        correlation_type=CorrelationType.TRACE_SPAN,
        service_type="dma",
        handler_name="TSASPDMAEvaluator",
        action_type="evaluate_tool_correction",
        created_at=start_time,
        updated_at=start_time,
        timestamp=start_time,
        trace_context=trace_context,
        tags={
            "thought_id": original_thought.thought_id,
            "task_id": original_thought.source_task_id or "",
            "component_type": "dma",
            "dma_type": "tsaspdma_correction",
            "requested_tool": requested_tool_name,
            "trace_depth": "4",
        },
        request_data=None,
        response_data=None,
        status=ServiceCorrelationStatus.PENDING,
        metric_data=None,
        log_data=None,
        retention_policy="raw",
        ttl_seconds=None,
        parent_correlation_id=None,
    )

    # Add correlation
    persistence.add_correlation(correlation, time_service)

    try:
        result = await evaluator.evaluate_tool_correction(
            requested_tool_name=requested_tool_name,
            available_tools=available_tools,
            aspdma_reasoning=aspdma_reasoning,
            original_thought=original_thought,
            context=context,
        )

        # Update correlation with success
        end_time = time_service.now()
        corrected_tool = None
        if result.selected_action == HandlerActionType.TOOL:
            from ciris_engine.schemas.actions.parameters import ToolParams

            if isinstance(result.action_parameters, ToolParams):
                corrected_tool = result.action_parameters.name

        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "true",
                "result_summary": f"TSASPDMA correction: action={result.selected_action}, corrected_to={corrected_tool}",
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)

        return result

    except Exception as e:
        # Update correlation with failure
        end_time = time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "false",
                "error_message": str(e),
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.FAILED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, time_service)
        raise
