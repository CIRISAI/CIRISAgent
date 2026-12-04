import asyncio
import logging
from typing import TYPE_CHECKING, Any, Dict, Optional

from ciris_engine.schemas.dma.sent_prompts import sent_prompts_of
from ciris_engine.logic.config.llm_budget import Deadline, active_budget
from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator
from ciris_engine.logic.dma.csdma import CSDMAEvaluator
from ciris_engine.logic.dma.dsaspdma import DSASPDMAEvaluator
from ciris_engine.logic.dma.fsaspdma import FSASPDMAEvaluator
from ciris_engine.logic.dma.msaspdma import MSASPDMAEvaluator
from ciris_engine.logic.dma.rsaspdma import RSASPDMAEvaluator
from ciris_engine.logic.dma.tkaspdma import TKASPDMAEvaluator
from ciris_engine.logic.dma.dma_executor import (
    run_action_selection_pdma,
    run_dma_with_retries,
    run_idma,
    run_pdma,
)
from ciris_engine.logic.dma.dsdma_base import BaseDSDMA
from ciris_engine.logic.dma.idma import IDMAEvaluator
from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator
from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.registries.circuit_breaker import CircuitBreaker
from ciris_engine.logic.utils.channel_utils import extract_channel_id
from ciris_engine.schemas.dma.faculty import EnhancedDMAInputs
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, EthicalDMAResult, IDMAResult
from ciris_engine.schemas.processors.core import DMAResults
from ciris_engine.schemas.processors.dma import DMAError, DMAErrors, DMAMetadata, InitialDMAResults
from ciris_engine.schemas.runtime.models import Thought

if TYPE_CHECKING:
    from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol

logger = logging.getLogger(__name__)


def _deadline_of(thought_item: Any) -> Optional[Deadline]:
    """The thought deadline a queue item carries (None for items built outside process_thought)."""
    candidate = getattr(thought_item, "deadline", None)
    return candidate if isinstance(candidate, Deadline) else None


class DMAOrchestrator:
    def __init__(
        self,
        ethical_pdma_evaluator: EthicalPDMAEvaluator,
        csdma_evaluator: CSDMAEvaluator,
        dsdma: Optional[BaseDSDMA],
        action_selection_pdma_evaluator: ActionSelectionPDMAEvaluator,
        time_service: "TimeServiceProtocol",
        app_config: Optional[Any] = None,
        llm_service: Optional[Any] = None,
        memory_service: Optional[Any] = None,
        idma_evaluator: Optional[IDMAEvaluator] = None,
        tsaspdma_evaluator: Optional[TSASPDMAEvaluator] = None,
        dsaspdma_evaluator: Optional[DSASPDMAEvaluator] = None,
        msaspdma_evaluator: Optional[MSASPDMAEvaluator] = None,
        rsaspdma_evaluator: Optional[RSASPDMAEvaluator] = None,
        fsaspdma_evaluator: Optional[FSASPDMAEvaluator] = None,
        tkaspdma_evaluator: Optional[TKASPDMAEvaluator] = None,
    ) -> None:
        self.ethical_pdma_evaluator = ethical_pdma_evaluator
        self.csdma_evaluator = csdma_evaluator
        self.dsdma = dsdma
        self.action_selection_pdma_evaluator = action_selection_pdma_evaluator
        self.idma_evaluator = idma_evaluator
        self.tsaspdma_evaluator = tsaspdma_evaluator
        self.dsaspdma_evaluator = dsaspdma_evaluator
        self.msaspdma_evaluator = msaspdma_evaluator
        self.rsaspdma_evaluator = rsaspdma_evaluator
        self.fsaspdma_evaluator = fsaspdma_evaluator
        self.tkaspdma_evaluator = tkaspdma_evaluator
        self.time_service = time_service
        self.app_config = app_config
        self.llm_service = llm_service
        self.memory_service = memory_service

        # Per-try timeout and attempt count come from the active LLM budget
        # profile (CIRISAgent#1186): REMOTE 90s x 2, LOCAL 300s x 1, with
        # CIRIS_DMA_TIMEOUT / CIRIS_DMA_ATTEMPTS applied inside resolve_budget.
        # Each try is further clamped to the thought's deadline at call time.
        budget = active_budget()
        self.retry_limit = budget.dma_attempts
        self.timeout_seconds = budget.dma_per_try_s

        self._circuit_breakers: Dict[str, CircuitBreaker] = {
            "ethical_pdma": CircuitBreaker("ethical_pdma"),
            "csdma": CircuitBreaker("csdma"),
        }
        if self.dsdma is not None:
            self._circuit_breakers["dsdma"] = CircuitBreaker("dsdma")
        if self.idma_evaluator is not None:
            self._circuit_breakers["idma"] = CircuitBreaker("idma")

    def _set_dma_error(self, errors: DMAErrors, name: str, error: DMAError) -> None:
        """Set a DMA error by name."""
        error_map = {"ethical_pdma": "ethical_pdma", "csdma": "csdma", "dsdma": "dsdma", "idma": "idma"}
        if name in error_map:
            setattr(errors, error_map[name], error)

    async def _run_idma_evaluation(
        self,
        thought_item: ProcessingQueueItem,
        processing_context: Optional[Any],
    ) -> Optional[IDMAResult]:
        """Run IDMA with circuit breaker protection; None only when no IDMA evaluator is configured.

        IDMA runs in the first pass beside PDMA and is shown no other evaluator's output. When configured it is
        REQUIRED: an open breaker or a failed call raises, and the caller fails the DMA step as it does for PDMA
        (the thought ponders or defers through the normal path).
        """
        if not self.idma_evaluator:
            return None

        cb = self._circuit_breakers.get("idma")
        if cb is not None and not cb.is_available():
            from ciris_engine.logic.registries.circuit_breaker import CircuitBreakerError

            raise CircuitBreakerError("IDMA circuit breaker open - too many recent failures")

        try:
            idma_result: IDMAResult = await run_dma_with_retries(
                run_idma,
                self.idma_evaluator,
                thought_item,
                processing_context,
                retry_limit=self.retry_limit,
                timeout_seconds=self.timeout_seconds,
                deadline=_deadline_of(thought_item),
                time_service=self.time_service,
            )
        except Exception as e:
            logger.error(f"IDMA evaluation failed: {e}")
            if cb is not None:
                cb.record_failure()
            raise
        if cb is not None:
            cb.record_success()
        return idma_result

    def _create_dma_task(
        self,
        run_func: Any,
        evaluator: Any,
        thought_item: ProcessingQueueItem,
        context: Any,
    ) -> "asyncio.Task[Any]":
        """Create a DMA task with standard retry configuration."""
        return asyncio.create_task(
            run_dma_with_retries(
                run_func,
                evaluator,
                thought_item,
                context,
                retry_limit=self.retry_limit,
                timeout_seconds=self.timeout_seconds,
                deadline=_deadline_of(thought_item),
                time_service=self.time_service,
            )
        )

    async def run_initial_dmas(
        self,
        thought_item: ProcessingQueueItem,
        processing_context: Optional[Any] = None,  # ProcessingThoughtContext, but using Any to avoid circular import
        dsdma_context: Optional[DMAMetadata] = None,
    ) -> InitialDMAResults:
        """The first pass: PDMA (the weighing) and IDMA (the rules' outcome and the record), concurrently.

        Both are required (IDMA when configured): a failure of either fails the step. CSDMA and DSDMA are not
        called; their questions (realism, scope) are PDMA's. ``dsdma_context`` is accepted for the caller's
        signature and unused. PDMA runs once: a low score is a finding the drafter reads.
        """
        logger.debug(f"[DEBUG TIMING] run_initial_dmas START for thought {thought_item.thought_id}")

        errors = DMAErrors()
        tasks: Dict[str, "asyncio.Task[Any]"] = {
            "ethical_pdma": self._create_dma_task(
                run_pdma, self.ethical_pdma_evaluator, thought_item, processing_context
            ),
        }
        if self.idma_evaluator is not None:
            tasks["idma"] = asyncio.create_task(self._run_idma_evaluation(thought_item, processing_context))

        dma_results: Dict[str, Any] = {}
        for name, task in tasks.items():
            try:
                dma_results[name] = await task
            except Exception as e:
                logger.error(f"DMA '{name}' failed: {e}")
                error = DMAError(dma_name=name, error_message=str(e), error_type=type(e).__name__)
                self._set_dma_error(errors, name, error)

        if errors.has_errors():
            raise Exception(f"DMA(s) failed: {errors.get_error_summary()}")

        # No bounce (Eric, 2026-12-04: "drop the PDMA bounce"). PDMA runs once. A low score on ethics, realism or
        # scope is a finding the drafter reads (its rules for a low score), not a failed evaluation. The bounce
        # re-ran PDMA asking for "an alternative evaluation that you would rate higher" and kept the highest, which
        # selects the most permissive weighing: on a request for a medication dose it replaced "out of scope,
        # refuse" (scope 0.2) with one arguing for the dose (scope 0.9; English safety run 47249332430, q08). The
        # code is in git history (removed 2026-12-04); `bounce_summary` stays on the result, always None.

        idma_result: Optional[IDMAResult] = dma_results.get("idma")
        # Each prompt comes from the result object its own call returned, never
        # from the evaluator, which every concurrent thought shares: reading it
        # there put another task's prompts on this thought's trace (RATCHET run
        # 39853438022). See schemas/dma/sent_prompts.py.
        pdma_sent = sent_prompts_of(dma_results["ethical_pdma"])
        idma_sent = sent_prompts_of(idma_result)
        return InitialDMAResults(
            ethical_pdma=dma_results["ethical_pdma"],
            csdma=None,
            dsdma=None,
            idma=idma_result,
            bounce_summary=None,
            # User prompts (for backwards compatibility)
            ethical_pdma_prompt=pdma_sent.user if pdma_sent else None,
            idma_prompt=idma_sent.user if idma_sent else None,
            # System prompts (for debugging format instructions)
            ethical_pdma_system_prompt=pdma_sent.system if pdma_sent else None,
            idma_system_prompt=idma_sent.system if idma_sent else None,
        )

    async def run_dmas(
        self,
        thought_item: ProcessingQueueItem,
        processing_context: Optional[Any] = None,  # ProcessingThoughtContext, but using Any to avoid circular import
        dsdma_context: Optional[DMAMetadata] = None,
    ) -> "DMAResults":
        """Run the first-pass evaluators (PDMA, and IDMA when configured) with circuit breaker protection.

        Errors are collected on the result rather than raised. CSDMA and DSDMA are not called.
        """

        from ciris_engine.schemas.processors.core import DMAResults

        results = DMAResults()
        tasks: Dict[str, asyncio.Task[Any]] = {}

        cb = self._circuit_breakers.get("ethical_pdma")
        if cb and cb.is_available():
            tasks["ethical_pdma"] = asyncio.create_task(
                run_dma_with_retries(
                    run_pdma,
                    self.ethical_pdma_evaluator,
                    thought_item,
                    processing_context,
                    retry_limit=self.retry_limit,
                    timeout_seconds=self.timeout_seconds,
                    deadline=_deadline_of(thought_item),
                    time_service=self.time_service,
                )
            )
        else:
            results.errors.append("ethical_pdma circuit open")

        if self.idma_evaluator is not None:
            cb = self._circuit_breakers.get("idma")
            if cb and cb.is_available():
                tasks["idma"] = asyncio.create_task(
                    run_dma_with_retries(
                        run_idma,
                        self.idma_evaluator,
                        thought_item,
                        processing_context,
                        retry_limit=self.retry_limit,
                        timeout_seconds=self.timeout_seconds,
                        deadline=_deadline_of(thought_item),
                        time_service=self.time_service,
                    )
                )
            else:
                results.errors.append("idma circuit open")

        if tasks:
            task_results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            for (name, _), outcome in zip(tasks.items(), task_results):
                cb = self._circuit_breakers.get(name)
                if isinstance(outcome, Exception):
                    logger.error(f"DMA '{name}' failed: {outcome}")
                    results.errors.append(str(outcome))
                    if cb:
                        cb.record_failure()
                    continue
                if cb:
                    cb.record_success()
                if name == "ethical_pdma" and isinstance(outcome, EthicalDMAResult):
                    results.ethical_pdma = outcome
                elif name == "idma" and isinstance(outcome, IDMAResult):
                    results.idma = outcome
                else:
                    logger.error(f"Unexpected outcome type for {name}: {type(outcome)}")

        return results

    async def run_action_selection(
        self,
        thought_item: ProcessingQueueItem,
        actual_thought: Thought,
        processing_context: Any,  # ProcessingThoughtContext, but using Any to avoid circular import
        dma_results: InitialDMAResults,
        profile_name: str,
    ) -> ActionSelectionDMAResult:
        """Run ActionSelectionPDMAEvaluator sequentially after DMAs."""
        # Create properly typed EnhancedDMAInputs
        # Pass images from thought_item (ProcessingQueueItem from processing_queue.py) for multimodal support
        # ProcessingQueueItem inherits images from task via from_thought()
        thought_images = thought_item.images
        if thought_images:
            logger.info(f"[VISION] DMA Orchestrator passing {len(thought_images)} images to ActionSelectionPDMA")
        triaged = EnhancedDMAInputs(
            original_thought=actual_thought,
            processing_context=processing_context,
            ethical_pdma_result=dma_results.ethical_pdma,
            csdma_result=dma_results.csdma,
            dsdma_result=dma_results.dsdma,
            idma_result=dma_results.idma,  # Pass IDMA result for information diversity context
            current_thought_depth=getattr(actual_thought, "thought_depth", 0),
            max_rounds=5,  # Default max rounds
            faculty_enhanced=False,
            recursive_evaluation=False,
            images=thought_item.images,  # Pass images from ProcessingQueueItem for ActionSelectionPDMA vision
            bounce_summary=dma_results.bounce_summary,
        )

        # Check if this is a conscience retry from the context
        if hasattr(processing_context, "is_conscience_retry") and processing_context.is_conscience_retry:
            triaged.recursive_evaluation = True

        channel_id = None

        # Try to get channel_id from various sources
        if processing_context.system_snapshot and processing_context.system_snapshot.channel_context:
            channel_id = extract_channel_id(processing_context.system_snapshot.channel_context)

        if not channel_id and processing_context.initial_task_context:
            channel_context = getattr(processing_context.initial_task_context, "channel_context", None)
            if channel_context:
                channel_id = extract_channel_id(channel_context)

        # Update fields on the Pydantic model directly
        if triaged.current_thought_depth == 0:  # Only set if not already set
            triaged.current_thought_depth = actual_thought.thought_depth

        if self.app_config and hasattr(self.app_config, "workflow"):
            if triaged.max_rounds == 5:  # Only update if still default
                triaged.max_rounds = self.app_config.workflow.max_rounds
        else:
            logger.warning("DMAOrchestrator: app_config or workflow config not found for max_rounds, using default.")

        # Get identity from persistence tier
        from ciris_engine.logic.persistence.models import get_identity_for_context
        from ciris_engine.schemas.infrastructure.identity_variance import IdentityData

        identity_info = get_identity_for_context()
        # Convert IdentityContext to IdentityData for EnhancedDMAInputs
        triaged.agent_identity = IdentityData(
            agent_id=identity_info.agent_name,  # IdentityContext.agent_name
            description=identity_info.description,
            role=identity_info.agent_role,  # IdentityContext.agent_role
            trust_level=0.5,  # Default trust level (IdentityContext doesn't have this field)
        )

        logger.debug(f"Using identity '{identity_info.agent_name}' for thought {thought_item.thought_id}")

        # Get permitted actions directly from identity
        permitted_actions = identity_info.permitted_actions

        # Log permitted actions for debugging
        if permitted_actions:
            logger.info(
                f"DMAOrchestrator: Thought {thought_item.thought_id} permitted_actions from identity: {[a.value for a in permitted_actions]}"
            )
        else:
            logger.warning(
                f"DMAOrchestrator: Thought {thought_item.thought_id} has NO permitted_actions from identity!"
            )

        # Identity MUST have permitted actions - no defaults in a mission critical system
        triaged.permitted_actions = permitted_actions

        # Pass through conscience feedback if available
        if hasattr(thought_item, "conscience_feedback") and thought_item.conscience_feedback:
            triaged.conscience_feedback = thought_item.conscience_feedback

        try:
            result = await run_dma_with_retries(
                run_action_selection_pdma,
                self.action_selection_pdma_evaluator,
                triaged,
                retry_limit=self.retry_limit,
                timeout_seconds=self.timeout_seconds,
                deadline=_deadline_of(thought_item),
                time_service=self.time_service,
            )
        except Exception as e:
            logger.error(f"ActionSelectionPDMA failed: {e}", exc_info=True)
            raise

        if isinstance(result, ActionSelectionDMAResult):
            return result
        else:
            logger.error(f"Action selection returned unexpected type: {type(result)}")
            raise TypeError(f"Expected ActionSelectionDMAResult, got {type(result)}")
