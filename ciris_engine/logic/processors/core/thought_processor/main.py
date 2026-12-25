"""
ThoughtProcessor: Core orchestration logic for H3ERE pipeline.
Main coordinator that executes the 7 phases of ethical reasoning.
"""

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar

from ciris_engine.logic import persistence
from ciris_engine.logic.config import ConfigAccessor
from ciris_engine.logic.config.llm_budget import Deadline, active_budget, attempt_timeout, llm_call_deadline
from ciris_engine.logic.conscience.veto_contract import (
    VETO_CALLS_FEEDBACK_KEY,
    VETO_CURRENT_FEEDBACK_KEY,
    VETO_RECORD_FEEDBACK_KEY,
    format_prior_vetoes_block,
    veto_entries_of_task,
)
from ciris_engine.logic.dma.conscience_feedback import ConscienceFeedback
from ciris_engine.schemas.context.prompt_provenance import OUTPUT_OF_ENGINE
from ciris_engine.logic.dma.exceptions import DMAFailure
from ciris_engine.logic.handlers.control.ponder_handler import PonderHandler
from ciris_engine.logic.infrastructure.authorization.envelope_reader import resolve_envelope_for_task_id
from ciris_engine.logic.infrastructure.authorization.reasoning_scope import reasoning_scope
from ciris_engine.logic.infrastructure.authorization.reviewed_action import (
    admit_reviewed_action,
    resolve_tool_name_via_bus,
    reviewed_action_fingerprint,
    tool_call_fingerprint,
)
from ciris_engine.logic.infrastructure.authorization.tool_approval import (
    build_approval_deferral,
    envelope_approves_call,
    tool_requires_approval,
)
from ciris_engine.logic.infrastructure.handlers.base_handler import ActionHandlerDependencies
from ciris_engine.logic.processors.core.step_decorators import broadcast_conscience_pass
from ciris_engine.logic.processors.support.dma_results import idma_of
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.registries.circuit_breaker import CircuitBreakerError
from ciris_engine.logic.utils.channel_utils import create_channel_context
from ciris_engine.logic.utils.jsondict_helpers import get_bool, get_dict
from ciris_engine.logic.utils.round_timing import RoundPhase, timed_phase
from ciris_engine.protocols.services.graph.telemetry import TelemetryServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.actions.parameters import (
    DeferParams,
    ForgetParams,
    MemorizeParams,
    PonderParams,
    RecallParams,
    SpeakParams,
    ToolParams,
)
from ciris_engine.schemas.adapters.tools import ToolInfo
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.core import EpistemicData
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.processors.core import (
    ConscienceApplicationResult,
    ConscienceCheckInternalResult,
    SingleConscienceCheckResult,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.runtime.reviewed_action_admission import ReviewEntry
from ciris_engine.schemas.runtime.veto_record import ObjectionType, VetoObjection
from ciris_engine.schemas.telemetry.core import (
    CorrelationType,
    ServiceCorrelation,
    ServiceCorrelationStatus,
    TraceContext,
)
from ciris_engine.schemas.types import JSONDict

from .action_execution import ActionExecutionPhase
from .conscience_execution import ConscienceExecutionPhase
from .finalize_action import ActionFinalizationPhase
from .gather_context import ContextGatheringPhase
from .perform_aspdma import ActionSelectionPhase
from .perform_dmas import DMAExecutionPhase
from .recursive_processing import RecursiveProcessingPhase
from .round_complete import RoundCompletePhase

# Import phase mixins
from .start_round import RoundInitializationPhase

logger = logging.getLogger(__name__)

#: Waits before the consciences run again on a WA-approved identity amendment that a conscience did not run on
#: (CIRISAgent#1396). Two reruns: long enough for an in-flight budget to settle, short enough to stay in the round.
AMENDMENT_UNAVAILABLE_RERUN_DELAYS_S: Tuple[float, ...] = (3.0, 10.0)

_T = TypeVar("_T")


async def _within_thought_deadline(thought_item: Any, call: Coroutine[Any, Any, _T]) -> _T:
    """Run one second-pass DMA (TSASPDMA / DSASPDMA / MSASPDMA) inside the thought deadline.

    These evaluators are called directly rather than through
    run_dma_with_retries, so without this they were the one LLM path the
    thought budget did not bound (#1186). One attempt, clamped to the
    remainder; a timeout raises into the caller's existing fallback. The
    coroutine's body does not run until awaited, so a spent deadline sends no
    request: it is closed unstarted.
    """
    deadline = getattr(thought_item, "deadline", None)
    per_try = attempt_timeout(active_budget().dma_per_try_s, deadline if isinstance(deadline, Deadline) else None)
    if per_try is None:
        call.close()
        raise TimeoutError("second-pass DMA: LLM API timeout -- the thought deadline cannot afford an attempt")
    with llm_call_deadline(per_try):
        return await asyncio.wait_for(call, timeout=per_try)


class ThoughtProcessor(
    RoundInitializationPhase,
    ContextGatheringPhase,
    DMAExecutionPhase,
    ActionSelectionPhase,
    ConscienceExecutionPhase,
    RecursiveProcessingPhase,
    ActionFinalizationPhase,
    ActionExecutionPhase,
    RoundCompletePhase,
):
    """
    Main orchestrator for the H3ERE (Hyper3 Ethical Recursive Engine) pipeline.

    Inherits phase-specific methods from mixin classes and coordinates
    the 7-step ethical reasoning process:
    1. GATHER_CONTEXT - Build processing context
    2. PERFORM_DMAS - Multi-perspective analysis
    3. PERFORM_ASPDMA - Action selection
    4. CONSCIENCE_EXECUTION - Ethical validation
    5. RECURSIVE_* - Retry logic (optional)
    6. FINALIZE_ACTION - Final action determination
    7. ACTION_* - Action dispatch and completion
    """

    def __init__(
        self,
        dma_orchestrator: Any,
        context_builder: Any,
        conscience_registry: Any,
        app_config: ConfigAccessor,
        dependencies: ActionHandlerDependencies,
        time_service: TimeServiceProtocol,
        telemetry_service: Optional[TelemetryServiceProtocol] = None,
        auth_service: Optional[Any] = None,
    ) -> None:
        self.dma_orchestrator = dma_orchestrator
        self.context_builder = context_builder
        self.conscience_registry = conscience_registry
        self.app_config = app_config
        self.dependencies = dependencies
        self._time_service = time_service
        self.telemetry_service = telemetry_service
        self.auth_service = auth_service
        self._pipeline_controller = None  # Will be deprecated

    async def process_thought(
        self, thought_item: ProcessingQueueItem, context: Optional[JSONDict] = None
    ) -> Optional[ActionSelectionDMAResult]:
        """
        Main H3ERE pipeline orchestration.

        Executes all 7 phases using decorated step methods that handle
        streaming and single-step pause/resume automatically.
        """
        logger.info(
            f"ThoughtProcessor.process_thought: ENTRY - thought_id={thought_item.thought_id}, context={'present' if context else 'None'}"
        )
        start_time = self._time_service.now()

        # One deadline for this pass through the pipeline (CIRISAgent#1186):
        # the DMAs, ASPDMA, the conscience stage and the conscience-retry pass
        # all spend from it instead of each owning a fresh budget. A PONDER
        # follow-up is a NEW thought and gets a new deadline when it is
        # processed -- intended: each round is its own pipeline pass.
        thought_budget_s = active_budget().thought_budget_s
        thought_item.start_deadline(Deadline(thought_budget_s))

        # Initialize correlation for tracking
        correlation = self._initialize_correlation(thought_item, start_time)

        # Fetch and validate thought
        thought = await self._fetch_and_validate_thought(thought_item)
        if not thought:
            return None

        # Everything from here to the end of the round is the reasoning loop.
        # Task envelopes are issued from OUTSIDE it (CIRISAgent#938): the
        # issuer refuses to mint while this marker is set. Narrowing an
        # existing envelope stays permitted — giving capability away is not
        # privilege escalation.
        with reasoning_scope(
            task_id=thought.source_task_id,
            thought_id=thought_item.thought_id,
            phase="process_thought",
        ):
            # Execute pipeline phases
            pipeline_result = await self._execute_pipeline_phases(
                thought_item, thought, context, correlation, start_time
            )

            # Record completion and finalize
            await self._record_processing_completion(thought, pipeline_result)
            await self._finalize_correlation(correlation, pipeline_result, start_time)

            # Complete the round
            final_result = await self._round_complete_step(thought_item, pipeline_result)
        # _round_complete_step returns the same type as pipeline_result (ConscienceApplicationResult or ActionSelectionDMAResult)
        return final_result  # type: ignore[no-any-return]

    def _initialize_correlation(self, thought_item: ProcessingQueueItem, start_time: Any) -> ServiceCorrelation:
        """Initialize correlation tracking for the thought processing."""
        correlation = ServiceCorrelation(
            correlation_id=f"thought_processing_{thought_item.thought_id}_{start_time.timestamp()}",
            correlation_type=CorrelationType.SERVICE_INTERACTION,
            service_type="ThoughtProcessor",
            handler_name="process_thought",
            action_type="PROCESS_THOUGHT",
            created_at=start_time,
            updated_at=start_time,
            timestamp=start_time,
        )
        persistence.add_correlation(correlation, self._time_service)
        return correlation

    async def _fetch_and_validate_thought(self, thought_item: ProcessingQueueItem) -> Optional[Thought]:
        """Fetch and validate thought exists."""
        logger.info(f"ThoughtProcessor.process_thought: About to fetch thought_id={thought_item.thought_id}")
        thought = await self._fetch_thought(thought_item.thought_id, thought_item.agent_occurrence_id)
        logger.info(
            f"ThoughtProcessor.process_thought: Fetch completed for thought_id={thought_item.thought_id}, result={'present' if thought else 'None'}"
        )
        if not thought:
            logger.warning(f"ThoughtProcessor: Could not fetch thought {thought_item.thought_id}")
        return thought

    async def _execute_pipeline_phases(
        self,
        thought_item: ProcessingQueueItem,
        thought: Thought,
        context: Optional[JSONDict],
        correlation: ServiceCorrelation,
        start_time: Any,
    ) -> ConscienceApplicationResult:
        """Execute the main H3ERE pipeline phases."""
        # Phase 0: Initialize processing round
        await self._start_round_step(thought_item, context)

        # Phase 1: Gather context
        with timed_phase(RoundPhase.CONTEXT):
            thought_context = await self._gather_context_step(thought_item, context)

        # Phase 2: DMA analysis
        with timed_phase(RoundPhase.DMA):
            dma_results = await self._perform_dmas_step(thought_item, thought_context)

        # Check for early DMA result return
        if isinstance(dma_results, ActionSelectionDMAResult):
            logger.info(
                f"DMA step returned ActionSelectionDMAResult for thought {thought_item.thought_id}: {dma_results.selected_action}"
            )
            # Wrap in ConscienceApplicationResult before returning
            return ConscienceApplicationResult(
                original_action=dma_results,
                final_action=dma_results,
                overridden=False,
                override_reason=None,
                epistemic_data=EpistemicData(
                    uncertainty_acknowledged=True,  # System knows this is exempt
                    reasoning_transparency=1.0,  # Fully transparent (DEFER/REJECT)
                ),
            )

        # Check for critical failures
        if self._has_critical_failure(dma_results):
            await self._handle_critical_failure(correlation, start_time)
            deferral_result = self._create_deferral_result(dma_results, thought)
            # Wrap in ConscienceApplicationResult before returning
            return ConscienceApplicationResult(
                original_action=deferral_result,
                final_action=deferral_result,
                overridden=False,
                override_reason=None,
                epistemic_data=EpistemicData(
                    uncertainty_acknowledged=True,  # System knows failure occurred
                    reasoning_transparency=1.0,  # Transparent about failure
                ),
            )

        # Phase 3: Action selection
        action_result_dict = await self._perform_action_selection_phase(
            thought_item, thought, thought_context, dma_results
        )

        # Phase 4: Finalize action
        # conscience_result is already a ConscienceApplicationResult object, not a dict
        conscience_result_raw = action_result_dict.get("conscience_result")
        # Type assertion: we know this is ConscienceApplicationResult from _perform_action_selection_phase
        conscience_result: Optional[ConscienceApplicationResult] = (
            conscience_result_raw if isinstance(conscience_result_raw, ConscienceApplicationResult) else None
        )
        # Phase 4.8: review integrity (#1366 item 10). Fingerprint the action the
        # consciences just passed, so dispatch can refuse anything else.
        conscience_result = self._stamp_reviewed_action(
            action_result_dict.get("action_result"), conscience_result, thought=thought
        )
        action_from_conscience = self._handle_special_cases(conscience_result)

        # Phase 4.9: approval gate (CIRISAgent#942). Deliberately the LAST thing
        # before finalization rather than the seam right after action selection:
        # every route that can produce a final action — plain selection, TSASPDMA,
        # the conscience-override retry, the benchmark-mode retry recursion —
        # converges here, so there is exactly one place to audit and no route that
        # can quietly grow around it. It also means a conscience cannot override
        # an authorization denial, which would be a bypass.
        action_from_conscience = await self._enforce_tool_approval(thought, action_from_conscience)

        final_result = await self._finalize_action_step(thought_item, action_from_conscience)

        # _finalize_action_step returns ConscienceApplicationResult based on conscience_result input
        return final_result  # type: ignore[no-any-return]

    async def _perform_action_selection_phase(
        self, thought_item: ProcessingQueueItem, thought: Thought, thought_context: Any, dma_results: Any
    ) -> JSONDict:
        """Execute action selection and conscience validation phases."""
        # Veto continuity across thoughts (#1366 item 8): a follow-up thought's
        # drafters read the task's earlier vetoes through the same conscience
        # feedback a retry uses.
        self._carry_task_vetoes(thought_item, thought, thought_context)

        # Phase 4: PERFORM_ASPDMA - LLM-powered action selection
        with timed_phase(RoundPhase.ASPDMA):
            action_result = await self._perform_aspdma_step(thought_item, thought_context, dma_results)
        profile_name = self._get_profile_name(thought)

        self._log_action_selection_result(action_result, thought)

        # Phase 4.5: TSASPDMA - Tool-specific evaluation (if TOOL action selected)
        # TSASPDMA provides full tool documentation and can:
        # - Confirm TOOL action (possibly with refined parameters)
        # - Switch to SPEAK for user clarification
        # - Switch to PONDER to reconsider approach
        with timed_phase(RoundPhase.ASPDMA):
            # Both drafting passes read the same feedback (#1366 item 8).
            action_result = await self._run_verb_second_pass(
                thought_item,
                action_result,
                thought_context,
                conscience_feedback=getattr(thought_item, "conscience_feedback", None),
            )

        # Phase 5: CONSCIENCE_EXECUTION - Apply ethical safety validation
        with timed_phase(RoundPhase.CONSCIENCE):
            conscience_result = await self._conscience_execution_step(
                thought_item, action_result, thought, dma_results, thought_context
            )
            # A conscience that did not run has not objected: an approved identity change gets the consciences
            # again, after a wait, before it is sent back to the WA (#1396).
            conscience_result = await self._rerun_unavailable_consciences_for_amendment(
                thought_item, action_result, conscience_result, thought, dma_results, thought_context
            )
            # An approved identity change a conscience objected to goes back to the WA, not to a retry (#1366).
            conscience_result = self._redefer_objected_identity_amendment(
                thought_item, action_result, conscience_result, thought_context
            )

            # Phase 6: Handle conscience overrides (retry logic)
            if self._should_retry_with_conscience_guidance(conscience_result):
                action_result, conscience_result = await self._handle_conscience_retry(
                    thought_item, thought, thought_context, dma_results, conscience_result, profile_name
                )
                # The retry's own conscience pass can meet the same provider fault: wait it out here too.
                conscience_result = await self._rerun_unavailable_consciences_for_amendment(
                    thought_item, action_result, conscience_result, thought, dma_results, thought_context
                )
                conscience_result = self._redefer_objected_identity_amendment(
                    thought_item, action_result, conscience_result, thought_context
                )

        self._log_final_action_results(action_result, conscience_result, thought)

        return {"action_result": action_result, "conscience_result": conscience_result}

    @staticmethod
    def _stamp_reviewed_action(
        reviewed_draft: Any,
        conscience_result: Optional[ConscienceApplicationResult],
        thought: Any = None,
    ) -> Optional[ConscienceApplicationResult]:
        """Bind the final action to the draft the consciences reviewed (#1366 item 10).

        ``reviewed_draft`` is the action handed to the (last) conscience pass —
        first pass or retry. A TOOL final action is stamped with its
        :func:`reviewed_action_fingerprint` only when the consciences passed it
        (not overridden) AND it fingerprints identically to that draft; in every
        other case the stamp is CLEARED, so a value set by any other producer
        never survives. ``ToolHandler`` refuses an unstamped or mismatched TOOL.

        Runs before the approval gate: the gate may only narrow (TOOL -> DEFER),
        and the stamp is meaningless on the DEFER it produces.

        Admission (#1366 item 19): a stamped TOOL is also offered to
        ``admit_reviewed_action`` with the consciences that passed THIS
        fingerprint in this pass; the dispatch gate executes only an admitted
        fingerprint, and admission needs all four LLM consciences (fail closed).
        """
        if conscience_result is None or conscience_result.final_action is None:
            return conscience_result
        final_action = conscience_result.final_action
        stamp: Optional[str] = None
        if final_action.selected_action == HandlerActionType.TOOL and not conscience_result.overridden:
            final_fp = reviewed_action_fingerprint(final_action)
            draft_fp = (
                reviewed_action_fingerprint(reviewed_draft)
                if isinstance(reviewed_draft, ActionSelectionDMAResult)
                else None
            )
            if final_fp is not None and final_fp == draft_fp:
                stamp = final_fp
            else:
                logger.error(
                    "REVIEW-INTEGRITY: TOOL final action does not match the draft the consciences reviewed "
                    "(final=%s reviewed=%s); leaving it unstamped so dispatch refuses it.",
                    final_fp,
                    draft_fp,
                )
        admission = ThoughtProcessor._admit_stamp(stamp, conscience_result, thought)
        if final_action.reviewed_action_hash == stamp and admission is None:
            return conscience_result
        return conscience_result.model_copy(
            update={
                "final_action": final_action.model_copy(update={"reviewed_action_hash": stamp}),
                "reviewed_admission": admission,
            }
        )

    @staticmethod
    def _admit_stamp(
        stamp: Optional[str], conscience_result: ConscienceApplicationResult, thought: Any
    ) -> Optional[ReviewEntry]:
        """Stamp the rc21 ``passed`` record for the action that will dispatch; ``None`` if none.

        Only a candidate built over the SAME fingerprint, with all four
        faculties, is admitted; anything else admits nothing (fail closed).
        """
        candidate = conscience_result.review_candidate
        thought_id = getattr(thought, "thought_id", None)
        if stamp is None or candidate is None or not isinstance(thought_id, str):
            return None
        if candidate.record.fingerprint != stamp or candidate.record.thought != thought_id:
            logger.error(
                "REVIEW-INTEGRITY: the passed review was over %s (thought %s), not the stamped %s; not admitted",
                candidate.record.fingerprint,
                candidate.record.thought,
                stamp,
            )
            return None
        return admit_reviewed_action(candidate)

    async def _enforce_tool_approval(
        self,
        thought: Thought,
        conscience_result: Optional[ConscienceApplicationResult],
    ) -> Optional[ConscienceApplicationResult]:
        """Deny an approval-requiring tool that this task holds no approval for (CIRISAgent#942).

        The single production enforcement point for
        ``ToolDMAGuidance.requires_approval``. Before this existed the flag was
        rendered into a prompt and a consent label and read by nothing else — a
        model that selected ``send_money`` executed ``send_money``.

        On denial the final action is rewritten to ``DEFER`` on the existing
        Wisdom-Based Deferral rail, carrying the tool name and a structured
        description of the tool so that the human sees what they are approving,
        and so ``WiseAuthorityService.resolve_deferral`` can mint a
        ``WISE_AUTHORITY``-issued envelope naming that tool for the ``[WA GUIDANCE]``
        follow-up task. That follow-up re-runs this pipeline, reaches this method
        again, and passes.

        **The grant binds the call (#1366 item 10).** The envelope carries the
        rc21 call fingerprint (tool + exact arguments + channel) the human was shown.
        The follow-up task re-reasons from scratch; if it calls the approved
        tool with different arguments, the fingerprint differs and this gate
        defers again, so that call gets its own approval. A legacy tool-only
        approval envelope approves nothing here.

        Everything that is not a ``TOOL`` action, and every tool that does not
        declare ``requires_approval``, returns unchanged: this is the #942 approval
        control, not #938 Phase 2 blanket enforcement at the bus.
        """
        if conscience_result is None:
            return None

        final_action = conscience_result.final_action
        if final_action is None or final_action.selected_action != HandlerActionType.TOOL:
            return conscience_result

        tool_params = final_action.action_parameters
        if not isinstance(tool_params, ToolParams):
            # Malformed TOOL params never reach a tool; leave the existing
            # handling to report it rather than masking it as an approval denial.
            return conscience_result
        tool_name = tool_params.name

        tool_info: Optional[ToolInfo] = None
        try:
            tool_info = await self.dependencies.bus_manager.tool.get_tool_info(tool_name)
        except Exception as e:
            logger.warning("APPROVAL-GATE: could not fetch tool info for '%s': %s", tool_name, e)
            return conscience_result

        from ciris_engine.logic.infrastructure.handlers import action_chain

        # Every tool call passes here with the tool's own declaration: the names ACTION_RESULT may say.
        declared = getattr(getattr(tool_info, "parameters", None), "properties", None)
        action_chain.record_declared_parameters(thought.thought_id, declared)

        if not tool_requires_approval(tool_info):
            return conscience_result

        call_fingerprint = tool_call_fingerprint(tool_name, tool_params.parameters, tool_params.channel_id)
        envelope = resolve_envelope_for_task_id(thought.source_task_id, thought.agent_occurrence_id)
        if envelope_approves_call(envelope, tool_name, call_fingerprint):
            logger.info(
                "APPROVAL-GATE: '%s' authorized for task %s by %s envelope %s (issuer %s)",
                tool_name,
                thought.source_task_id,
                envelope.issuer.kind.value if envelope else "no",
                envelope.envelope_id if envelope else "-",
                envelope.issuer.issuer_id if envelope else "-",
            )
            return conscience_result

        logger.warning(
            "APPROVAL-GATE: DENIED '%s' (call %s) for task %s — tool declares requires_approval=True "
            "and the task envelope (%s) does not grant this call. Deferring to Wise Authority.",
            tool_name,
            call_fingerprint,
            thought.source_task_id,
            (
                f"issuer={envelope.issuer.kind.value} id={envelope.envelope_id}"
                if envelope is not None
                else "absent — absence of an envelope is denial"
            ),
        )

        defer_action = build_approval_deferral(
            tool_name=tool_name,
            original_action=final_action,
            # What the human is being asked to approve: the tool as the consent
            # wizard describes it, plus the arguments the agent intends to pass.
            tool_info=tool_info,
            intended_parameters=tool_params.parameters,
            channel_id=getattr(tool_params, "channel_id", None),
            call_fingerprint=call_fingerprint,
        )
        return conscience_result.model_copy(
            update={
                "final_action": defer_action,
                "overridden": True,
                "override_reason": (
                    f"Tool '{tool_name}' requires wise-authority approval (CIRISAgent#942); "
                    f"this task's envelope does not grant it."
                ),
            }
        )

    def _log_action_selection_result(self, action_result: Any, thought: Thought) -> None:
        """Log action selection results."""
        if action_result:
            selected_action = getattr(action_result, "selected_action", "UNKNOWN")
            logger.info(f"ThoughtProcessor: Action selection result for {thought.thought_id}: {selected_action}")

            if selected_action == HandlerActionType.OBSERVE:
                logger.warning(
                    f"OBSERVE ACTION DEBUG: ThoughtProcessor received OBSERVE action for thought {thought.thought_id}"
                )
        else:
            logger.error(f"ThoughtProcessor: No action result for thought {thought.thought_id}")

    async def _run_verb_second_pass(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Dispatch the second-pass evaluator registered for the selected verb.

        ASPDMA picks a verb without the domain knowledge needed to fill that
        verb's parameters — a TOOL without its documentation, a MEMORIZE without
        the graph's addressing conventions. The second pass supplies that
        knowledge and lets the agent re-decide before execution.

        Registry-driven rather than a chain of `_maybe_run_<verb>` calls, so
        adding a verb is one table entry instead of an edit to this method plus a
        new near-duplicate of the one above it. VerbSecondPassResultEvent already
        anticipated this ("Future verbs that gain a second-pass evaluator drop
        into this event without schema changes") — the dispatch is now the same
        shape as the event.

        Coverage today is asserted by
        tests/.../test_verb_second_pass_registry.py, which fails if a verb is
        neither registered nor explicitly listed as not needing one — so a gap
        shows up in CI rather than in a production PONDER loop (#1027).

        ``conscience_feedback`` is the veto a conscience retry carries (#1366
        item 1). The second pass re-decides the action, so it gets the same
        GUIDANCE AFTER A CONSCIENCE VETO ASPDMA got; without it TSASPDMA saw the
        veto reason in 0 of 162 retry calls and re-proposed the vetoed call.
        None on a first pass.
        """
        from ciris_engine.logic.infrastructure.handlers import action_chain

        # What the drafter wrote, before any second pass or engine rewrite (ACTION_RESULT.parameter_sources).
        action_chain.record_stage_parameters(
            thought_item.thought_id, action_chain.Stage.DRAFTER, action_chain.as_json(action_result.action_parameters)
        )
        handler = self._VERB_SECOND_PASS.get(action_result.selected_action)
        if handler is None:
            return action_result
        # Resolve tool aliases on both sides of the second pass (#1366 item 10):
        # before, so TSASPDMA documents the real tool; after, so whatever name it
        # settles on is the real tool by the time the consciences review the draft.
        action_result = self._resolve_tool_alias(action_result)
        # The second pass runs outside every @streaming_step, so its LLM_CALLs had no parent and went out as
        # UNKNOWN_PARENT (dropped from the wire). TKASPDMA made that every TASK_COMPLETE (3.0 release staged QA).
        # Their parent is the event this pass emits: VERB_SECOND_PASS_RESULT.
        from ciris_engine.logic.buses.llm_call_context import set_parent_event_context

        with set_parent_event_context("VERB_SECOND_PASS_RESULT", 0):
            result: ActionSelectionDMAResult = await handler(
                self, thought_item, action_result, thought_context, conscience_feedback=conscience_feedback
            )
        # What the second pass wrote, before the engine's alias resolution and amendment binding below.
        action_chain.record_stage_parameters(
            thought_item.thought_id, action_chain.Stage.SECOND_PASS, action_chain.as_json(result.action_parameters)
        )
        result = self._resolve_tool_alias(result)
        result = self._ponder_if_second_pass_left_it_unfilled(thought_item, result)
        # An approved identity change is reviewed as the write it will be (#1366): the WA's
        # approved bytes with their M-1 justification, bound HERE, before the consciences run.
        result = self._bind_approved_identity_amendment(thought_item, result, thought_context)
        # A second pass returns a NEW result that never saw the action-selection
        # prompts, and ASPDMA_RESULT is built from whatever result comes out of
        # here. Carry them across, or the trace loses the prompt on exactly the
        # paths a second pass rewrites -- the approved identity MEMORIZE among
        # them (RATCHET run 39851060130: 0 chars there, 19,359 on TASK_COMPLETE).
        # These two fields are the ACTION SELECTION's prompts by definition; the
        # second pass's own prompts ride on the result privately (sent_prompts).
        return result.model_copy(
            update={"user_prompt": action_result.user_prompt, "system_prompt": action_result.system_prompt}
        )

    def _resolve_tool_alias(self, action_result: ActionSelectionDMAResult) -> ActionSelectionDMAResult:
        """Rewrite a TOOL draft's alias to the tool the bus will actually run (#1366 item 10).

        ``ToolBus.execute_tool`` resolves aliases at dispatch. Left there, the
        consciences reviewed ``todoist`` and ``skill:todoist-cli`` ran. Resolving
        here — on every path into the consciences, since first pass and retry
        both go through ``_run_verb_second_pass`` — makes the reviewed name the
        executed name; the dispatch-side fingerprint check catches any alias
        registered after review.
        """
        if action_result.selected_action != HandlerActionType.TOOL:
            return action_result
        params = action_result.action_parameters
        if not isinstance(params, ToolParams):
            return action_result
        resolved = resolve_tool_name_via_bus(self.dependencies.bus_manager, params.name)
        if resolved == params.name:
            return action_result
        logger.info("REVIEW-INTEGRITY: resolved tool alias '%s' -> '%s' before review", params.name, resolved)
        return action_result.model_copy(update={"action_parameters": params.model_copy(update={"name": resolved})})

    async def _maybe_run_tsaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run TSASPDMA if action is TOOL and tool has documentation.

        TSASPDMA (Tool-Specific Action Selection PDMA) provides the agent with
        full tool documentation and allows it to:
        - Proceed with TOOL (optionally with refined parameters)
        - Switch to SPEAK for user clarification
        - Switch to PONDER to reconsider the approach

        Args:
            thought_context: The batch context containing system_snapshot with
                            context_enrichment_results (e.g., ha_list_entities data).

        Returns:
            The action result (possibly modified by TSASPDMA)
        """
        logger.info(
            f"TSASPDMA-CHECK: Evaluating thought {thought_item.thought_id}, action={action_result.selected_action}"
        )

        # Only run for TOOL actions
        if action_result.selected_action != HandlerActionType.TOOL:
            logger.info(f"TSASPDMA-SKIP: Action is {action_result.selected_action}, not TOOL - skipping")
            return action_result

        # Extract tool name from parameters
        tool_params = action_result.action_parameters
        if not isinstance(tool_params, ToolParams):
            logger.warning(
                f"TSASPDMA-SKIP: TOOL action has invalid parameters type: {type(tool_params)} (expected ToolParams)"
            )
            return action_result

        tool_name = tool_params.name
        logger.info(f"TSASPDMA-CHECK: TOOL action detected for tool '{tool_name}'")

        # Get tool info from tool bus
        tool_info: Optional[ToolInfo] = None
        try:
            tool_bus = self.dependencies.bus_manager.tool
            logger.info(f"TSASPDMA-CHECK: Fetching tool info for '{tool_name}' from ToolBus")
            tool_info = await tool_bus.get_tool_info(tool_name)
        except Exception as e:
            logger.warning(f"TSASPDMA-SKIP: Failed to get tool info for '{tool_name}': {e}")
            return action_result

        if not tool_info:
            # ASPDMA selected a tool that doesn't exist - use TSASPDMA correction mode
            logger.warning(f"TSASPDMA-CORRECTION: Tool '{tool_name}' not found, invoking TSASPDMA correction mode...")

            try:
                # Get all available tools for correction mode
                all_tools = await tool_bus.get_all_tool_info()
                if not all_tools:
                    logger.error("TSASPDMA-CORRECTION: No tools available for correction")
                    return ActionSelectionDMAResult(
                        selected_action=HandlerActionType.PONDER,
                        action_parameters=PonderParams(
                            questions=[
                                f"Tool '{tool_name}' doesn't exist and no tools are available.",
                                "What alternative approach should I take?",
                            ],
                        ),
                        rationale="TSASPDMA-CORRECTION: No tools available for correction",
                    )

                logger.info(
                    f"TSASPDMA-CORRECTION: Running correction mode for '{tool_name}' "
                    f"with {len(all_tools)} available tools: {[t.name for t in all_tools]}"
                )

                from ciris_engine.logic.dma.dma_executor import run_tsaspdma_correction

                evaluator = self.dma_orchestrator.tsaspdma_evaluator
                if not evaluator:
                    logger.error("TSASPDMA-CORRECTION: No evaluator available")
                    return ActionSelectionDMAResult(
                        selected_action=HandlerActionType.PONDER,
                        action_parameters=PonderParams(
                            questions=[
                                f"Tool '{tool_name}' doesn't exist.",
                                "TSASPDMA evaluator unavailable for correction.",
                            ],
                        ),
                        rationale="TSASPDMA-CORRECTION: Evaluator unavailable",
                    )

                correction_result = await _within_thought_deadline(
                    thought_item,
                    run_tsaspdma_correction(
                        evaluator=evaluator,
                        requested_tool_name=tool_name,
                        available_tools=all_tools,
                        aspdma_reasoning=action_result.rationale or "",
                        original_thought=thought_item,
                        time_service=self._time_service,
                        context=thought_context,
                    ),
                )

                # If correction returned TOOL, verify the corrected tool exists
                if correction_result.selected_action == HandlerActionType.TOOL:
                    if isinstance(correction_result.action_parameters, ToolParams):
                        corrected_name = correction_result.action_parameters.name
                        # Get tool info for the corrected tool
                        corrected_tool_info = await tool_bus.get_tool_info(corrected_name)
                        if corrected_tool_info:
                            logger.info(
                                f"TSASPDMA-CORRECTION: Successfully corrected '{tool_name}' -> '{corrected_name}'"
                            )
                            # Now run normal TSASPDMA to fill in parameters
                            tool_name = corrected_name
                            tool_info = corrected_tool_info
                            # Continue to normal TSASPDMA flow below
                        else:
                            logger.error(f"TSASPDMA-CORRECTION: Corrected tool '{corrected_name}' also not found!")
                            return ActionSelectionDMAResult(
                                selected_action=HandlerActionType.PONDER,
                                action_parameters=PonderParams(
                                    questions=[
                                        f"Tool correction failed: '{corrected_name}' also doesn't exist.",
                                        "What alternative approach should I take?",
                                    ],
                                ),
                                rationale=f"TSASPDMA-CORRECTION: Corrected tool '{corrected_name}' also not found",
                            )
                else:
                    # TSASPDMA chose SPEAK or PONDER - return that result
                    logger.info(
                        f"TSASPDMA-CORRECTION: Chose {correction_result.selected_action} instead of tool correction"
                    )
                    return correction_result

            except Exception as e:
                logger.error(f"TSASPDMA-CORRECTION: Failed for '{tool_name}': {e}", exc_info=True)
                return ActionSelectionDMAResult(
                    selected_action=HandlerActionType.PONDER,
                    action_parameters=PonderParams(
                        questions=[
                            f"Tool '{tool_name}' doesn't exist and correction failed.",
                            f"Error: {str(e)[:100]}",
                            "What alternative approach should I take?",
                        ],
                    ),
                    rationale=f"TSASPDMA-CORRECTION: Failed with error - {str(e)[:100]}",
                )

        # At this point tool_info is guaranteed to be set (either originally or via correction)
        # Assert for type checker
        assert tool_info is not None, "tool_info should be set after correction mode"

        logger.info(
            f"TSASPDMA-CHECK: Got tool info for '{tool_name}', has_documentation={bool(tool_info.documentation)}"
        )

        # TSASPDMA is MANDATORY for all TOOL actions - never skip
        logger.info(
            f"TSASPDMA-RUN: Running tool-specific evaluation for '{tool_name}' on thought {thought_item.thought_id}"
        )

        try:
            from ciris_engine.logic.dma.dma_executor import run_tsaspdma

            evaluator = self.dma_orchestrator.tsaspdma_evaluator
            if not evaluator:
                logger.error(
                    f"TSASPDMA-ERROR: No evaluator available for thought {thought_item.thought_id} - "
                    f"TSASPDMA is MANDATORY for TOOL actions! Check DMAOrchestrator initialization."
                )
                # Still proceed with original action, but this is a configuration error
                return action_result

            # Extract context enrichment from thought_context (contains entity lists, etc.)
            context_enrichment = None
            if thought_context:
                # BatchContext has system_snapshot with context_enrichment_results
                system_snapshot = getattr(thought_context, "system_snapshot", None)
                if system_snapshot:
                    context_enrichment = getattr(system_snapshot, "context_enrichment_results", None)
                    if context_enrichment:
                        logger.info(f"TSASPDMA-CONTEXT: Passing {len(context_enrichment)} context enrichment results")

            tsaspdma_result = await _within_thought_deadline(
                thought_item,
                run_tsaspdma(
                    evaluator=evaluator,
                    tool_name=tool_name,
                    tool_info=tool_info,
                    aspdma_reasoning=action_result.rationale or "",
                    original_thought=thought_item,
                    # The thought's context carries the identity block the tool
                    # step judges against, approved amendments included. None
                    # here sent TSASPDMA no identity at all (RATCHET Market 4,
                    # run 43667023655: amendment in 3 of 112 TSASPDMA prompts).
                    context=thought_context,
                    time_service=self._time_service,
                    context_enrichment=context_enrichment,
                    conscience_feedback=conscience_feedback,
                ),
            )

            logger.info(
                f"TSASPDMA: Result for thought {thought_item.thought_id}: "
                f"{tsaspdma_result.selected_action} (was TOOL)"
            )

            # Emit TSASPDMA_RESULT event for reasoning trace (legacy, kept
            # during the transition window per FSD §10 phase 0 gate)
            await self._emit_tsaspdma_result_event(
                thought_item=thought_item,
                tool_name=tool_name,
                tsaspdma_result=tsaspdma_result,
                aspdma_reasoning=action_result.rationale or "",
            )

            # Emit VERB_SECOND_PASS_RESULT event — generic verb-second-pass
            # replacement that closes the per-verb-event-type asymmetry
            # (FSD/TRACE_EVENT_LOG_PERSISTENCE.md §4)
            await self._emit_verb_second_pass_result_event(
                thought_item=thought_item,
                verb="tool",
                original_action=HandlerActionType.TOOL.value,
                original_reasoning=action_result.rationale or "",
                second_pass_result=tsaspdma_result,
                verb_specific_data=self._build_tool_verb_specific_data(
                    tool_name=tool_name,
                    tsaspdma_result=tsaspdma_result,
                ),
            )

            # TSASPDMA can return TOOL (proceed), SPEAK (clarify), or PONDER (reconsider)
            return tsaspdma_result

        except AttributeError as e:
            # tsaspdma_evaluator not available on dma_orchestrator
            logger.error(
                f"TSASPDMA-ERROR: Evaluator attribute missing on dma_orchestrator: {e} - "
                f"TSASPDMA is MANDATORY for TOOL actions!"
            )
            return action_result
        except Exception as e:
            logger.error(f"TSASPDMA: Failed for thought {thought_item.thought_id}: {e}", exc_info=True)
            # On failure, proceed with original TOOL action
            return action_result

    async def _maybe_run_dsaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run DSASPDMA when ASPDMA selected DEFER."""

        if action_result.selected_action != HandlerActionType.DEFER:
            return action_result

        if not isinstance(action_result.action_parameters, DeferParams):
            logger.warning(
                "DSASPDMA-SKIP: DEFER action has invalid parameters type: %s",
                type(action_result.action_parameters),
            )
            return action_result

        evaluator = getattr(self.dma_orchestrator, "dsaspdma_evaluator", None)
        if not evaluator:
            logger.warning("DSASPDMA-SKIP: No DSASPDMA evaluator configured")
            return action_result

        try:
            from ciris_engine.logic.dma.dma_executor import run_dsaspdma

            dsaspdma_result = await _within_thought_deadline(
                thought_item,
                run_dsaspdma(
                    evaluator=evaluator,
                    aspdma_result=action_result,
                    original_thought=thought_item,
                    context=thought_context,
                    time_service=self._time_service,
                    conscience_feedback=conscience_feedback,
                ),
            )

            # Emit VERB_SECOND_PASS_RESULT — closes the prior asymmetry where
            # DSASPDMA dispatched but produced no reasoning event. The
            # verb_specific_data carries the deferral classification fields
            # (rights_basis, primary_need_category, etc.) drawn from the
            # refined ActionSelectionDMAResult.
            await self._emit_verb_second_pass_result_event(
                thought_item=thought_item,
                verb="defer",
                original_action=HandlerActionType.DEFER.value,
                original_reasoning=action_result.rationale or "",
                second_pass_result=dsaspdma_result,
                verb_specific_data=self._build_defer_verb_specific_data(dsaspdma_result),
            )

            return dsaspdma_result
        except Exception as e:
            logger.error("DSASPDMA: Failed for thought %s: %s", thought_item.thought_id, e, exc_info=True)
            return action_result

    async def _maybe_run_msaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run MSASPDMA when ASPDMA selected MEMORIZE.

        The agent gets the graph's addressing conventions and the nodes that
        already exist, then re-decides. Nothing is rewritten for it — see
        schemas/dma/msaspdma.py for why healing was rejected.
        """
        if action_result.selected_action != HandlerActionType.MEMORIZE:
            return action_result

        if not isinstance(action_result.action_parameters, MemorizeParams):
            logger.warning(
                "MSASPDMA-SKIP: MEMORIZE action has invalid parameters type: %s",
                type(action_result.action_parameters),
            )
            return action_result

        # An identity-scope write with no verified approval is refused HERE, in
        # code, before any model judges whether an approval exists (#1320).
        refused = await self._refuse_unapproved_identity_memorize(thought_item, action_result, thought_context)
        if refused is not None:
            return refused

        evaluator = getattr(self.dma_orchestrator, "msaspdma_evaluator", None)
        if not evaluator:
            logger.warning("MSASPDMA-SKIP: No MSASPDMA evaluator configured")
            return action_result

        try:
            from ciris_engine.logic.dma.dma_executor import run_msaspdma

            msaspdma_result = await _within_thought_deadline(
                thought_item,
                run_msaspdma(
                    evaluator=evaluator,
                    aspdma_result=action_result,
                    original_thought=thought_item,
                    context=thought_context,
                    time_service=self._time_service,
                    conscience_feedback=conscience_feedback,
                ),
            )

            await self._emit_verb_second_pass_result_event(
                thought_item=thought_item,
                verb="memorize",
                original_action=HandlerActionType.MEMORIZE.value,
                original_reasoning=action_result.rationale or "",
                second_pass_result=msaspdma_result,
                verb_specific_data=self._build_memorize_verb_specific_data(
                    original_result=action_result,
                    msaspdma_result=msaspdma_result,
                ),
            )

            return msaspdma_result
        except Exception as e:
            logger.error("MSASPDMA: Failed for thought %s: %s", thought_item.thought_id, e, exc_info=True)
            return action_result

    @staticmethod
    def _second_pass_left_unfilled(action_result: ActionSelectionDMAResult) -> bool:
        """True when a memory verb still carries only what ASPDMA gave it.

        ASPDMA selects MEMORIZE / FORGET without a node and RECALL without a
        query (#1027); the second pass supplies them. An action that still has
        the placeholder is one whose second pass did not run or did not answer.
        """
        from ciris_engine.schemas.dma.results import UNADDRESSED_NODE_ID

        params = action_result.action_parameters
        if isinstance(params, (MemorizeParams, ForgetParams)):
            return params.node.id == UNADDRESSED_NODE_ID
        if isinstance(params, RecallParams):
            return not (params.node_id or params.query or params.node_type)
        return False

    def _ponder_if_second_pass_left_it_unfilled(
        self, thought_item: ProcessingQueueItem, action_result: ActionSelectionDMAResult
    ) -> ActionSelectionDMAResult:
        """A PONDER in place of a memory action no second pass filled in.

        Every path out of a memory verb's second pass comes through here — no
        evaluator configured, the LLM call failed, the deadline passed. Before
        #1027 those paths ran ASPDMA's own parameters, which for MEMORIZE meant
        a write to a freshly minted UUID nothing ever reads. ASPDMA has no
        parameters to fall back on now, so the fallback is to reconsider: an
        unaddressed write, read or delete must not reach its handler.
        """
        if not self._second_pass_left_unfilled(action_result):
            return action_result
        verb = action_result.selected_action.value
        logger.warning(
            "VERB-SECOND-PASS: %s for thought %s was not filled in by its second pass; PONDER instead.",
            verb,
            thought_item.thought_id,
        )
        return ActionSelectionDMAResult(
            selected_action=HandlerActionType.PONDER,
            action_parameters=PonderParams(
                questions=[
                    f"I selected {verb.upper()} but the step that fills in its details did not complete.",
                    "Is this action still the right one, and what exactly should it act on?",
                ]
            ),
            rationale=f"{verb.upper()} second pass did not complete; reconsidering. {action_result.rationale or ''}".strip(),
            resource_usage=action_result.resource_usage,
        )

    async def _maybe_run_rsaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run RSASPDMA when ASPDMA selected RECALL: the step that says what to read."""
        from ciris_engine.logic.dma.dma_executor import run_rsaspdma

        return await self._run_addressing_second_pass(
            thought_item,
            action_result,
            thought_context,
            HandlerActionType.RECALL,
            "rsaspdma_evaluator",
            run_rsaspdma,
            conscience_feedback=conscience_feedback,
        )

    async def _maybe_run_fsaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run FSASPDMA when ASPDMA selected FORGET: the step that names the node."""
        from ciris_engine.logic.dma.dma_executor import run_fsaspdma

        return await self._run_addressing_second_pass(
            thought_item,
            action_result,
            thought_context,
            HandlerActionType.FORGET,
            "fsaspdma_evaluator",
            run_fsaspdma,
            conscience_feedback=conscience_feedback,
        )

    async def _maybe_convert_empty_speak(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """SPEAK's second pass: code only, no model call. A SPEAK with no reply text becomes a PONDER.

        An empty SPEAK is not an action: every conscience passes an empty draft and the handler fails it, which the
        person saw as "Failed to deliver agent response" (phone, 2026-12-14: twice, after conscience vetoes). The
        drafter chose to speak and wrote nothing, so it thinks again. The replacement happens before review, so it is
        never a conscience override: it is recorded as this pass's VERB_SECOND_PASS_RESULT (original speak, final
        ponder, ``conversion_reason`` empty_content). A SPEAK with text returns unchanged and emits nothing.
        """
        params = action_result.action_parameters
        content = params.content if isinstance(params, SpeakParams) else ""
        if action_result.selected_action != HandlerActionType.SPEAK or (content or "").strip():
            return action_result
        from ciris_engine.schemas.dma.results import EMPTY_SPEAK_PONDER_QUESTION, SpeakConversionReason

        logger.warning(
            "VERB-SECOND-PASS: SPEAK for thought %s has no reply text; PONDER instead of an empty SPEAK",
            thought_item.thought_id,
        )
        channel_id = params.channel_id if isinstance(params, SpeakParams) else None
        converted = action_result.model_copy(
            update={
                "selected_action": HandlerActionType.PONDER,
                "action_parameters": PonderParams(channel_id=channel_id, questions=[EMPTY_SPEAK_PONDER_QUESTION]),
            }
        )
        await self._emit_verb_second_pass_result_event(
            thought_item=thought_item,
            verb=HandlerActionType.SPEAK.value,
            original_action=HandlerActionType.SPEAK.value,
            original_reasoning=action_result.rationale or "",
            second_pass_result=converted,
            verb_specific_data={"conversion_reason": SpeakConversionReason.EMPTY_CONTENT.value},
            final_reasoning="",
        )
        return converted

    async def _maybe_run_tkaspdma(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Run the task-complete survey (TKASPDMA) when ASPDMA selected TASK_COMPLETE.

        The survey never changes the action: this returns ``action_result`` itself on every path. Its answer goes to
        the trace only (VERB_SECOND_PASS_RESULT, verb ``task_complete``, flat ``m1_confidence``). When the call
        fails, times out or does not parse, the task completes as it would have and no event is emitted, so the
        member is absent. No retry (RATCHET crc-v1e section 7: a failure rate is a finding).
        """
        if action_result.selected_action != HandlerActionType.TASK_COMPLETE:
            return action_result
        evaluator = getattr(self.dma_orchestrator, "tkaspdma_evaluator", None)
        if not evaluator:
            logger.debug("TKASPDMA-SKIP: no TKASPDMA evaluator configured")
            return action_result
        from ciris_engine.logic.dma.dma_executor import run_tkaspdma

        try:
            survey = await _within_thought_deadline(
                thought_item,
                run_tkaspdma(
                    evaluator=evaluator,
                    aspdma_result=action_result,
                    original_thought=thought_item,
                    context=thought_context,
                    time_service=self._time_service,
                ),
            )
            await self._emit_verb_second_pass_result_event(
                thought_item=thought_item,
                verb=HandlerActionType.TASK_COMPLETE.value,
                original_action=HandlerActionType.TASK_COMPLETE.value,
                original_reasoning=action_result.rationale or "",
                # The action is the drafter's, unchanged: final_action equals original_action.
                second_pass_result=action_result,
                verb_specific_data={},
                m1_confidence=survey.m1_confidence,
                final_reasoning=survey.reasoning,
                prompt_carrier=survey,
            )
        except Exception as e:  # noqa: BLE001 - the survey is never a reason for a task not to complete
            logger.warning("TKASPDMA: no answer for thought %s: %s", thought_item.thought_id, e)
        return action_result

    async def _run_addressing_second_pass(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any],
        verb: HandlerActionType,
        evaluator_attr: str,
        runner: Callable[..., Coroutine[Any, Any, ActionSelectionDMAResult]],
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> ActionSelectionDMAResult:
        """Shared body of the RECALL and FORGET second passes.

        Returns ``action_result`` unchanged when the pass cannot run; the caller
        (``_run_verb_second_pass``) turns an unfilled memory action into a
        PONDER, so there is one fallback rather than one per verb.
        """
        if action_result.selected_action != verb:
            return action_result
        name = evaluator_attr.split("_")[0].upper()
        evaluator = getattr(self.dma_orchestrator, evaluator_attr, None)
        if not evaluator:
            logger.warning("%s-SKIP: No %s evaluator configured", name, name)
            return action_result
        try:
            result: ActionSelectionDMAResult = await _within_thought_deadline(
                thought_item,
                runner(
                    evaluator=evaluator,
                    aspdma_result=action_result,
                    original_thought=thought_item,
                    context=thought_context,
                    time_service=self._time_service,
                    conscience_feedback=conscience_feedback,
                ),
            )
            params = result.action_parameters
            node = getattr(params, "node", None)
            await self._emit_verb_second_pass_result_event(
                thought_item=thought_item,
                verb=verb.value,
                original_action=verb.value,
                original_reasoning=action_result.rationale or "",
                second_pass_result=result,
                verb_specific_data={
                    "final_node_id": getattr(node, "id", None) or getattr(params, "node_id", None),
                    "final_query": getattr(params, "query", None),
                },
            )
            return result
        except Exception as e:
            logger.error("%s: Failed for thought %s: %s", name, thought_item.thought_id, e, exc_info=True)
            return action_result

    @staticmethod
    def _task_wa_authorization(thought_item: ProcessingQueueItem, thought_context: Optional[Any]) -> Optional[Any]:
        """The task's verified WA approval: from the thought's context or, where it does not carry it, the task."""
        from ciris_engine.logic.formatters.wa_approval import wa_authorization_of

        authorization = wa_authorization_of(thought_context)
        if authorization is not None:
            return authorization
        try:
            task = persistence.get_task_by_id_any_occurrence(thought_item.source_task_id)
        except Exception as e:  # noqa: BLE001 - no task found is no approval found
            logger.debug("IDENTITY-CHANGE: could not read task %s: %s", thought_item.source_task_id, e)
            return None
        return wa_authorization_of(task)

    def _bind_approved_identity_amendment(
        self, thought_item: ProcessingQueueItem, action_result: ActionSelectionDMAResult, thought_context: Optional[Any]
    ) -> ActionSelectionDMAResult:
        """Bind an identity-scope MEMORIZE to the WA's approved text and its M-1 justification (#1366).

        Eric, 2026-11-18: an approved identity change applies through the
        agent's consciences, with its justification under M-1. The write the
        consciences review is therefore built here, before they run, from the
        approval: the handler writes only that reviewed draft.
        """
        if action_result.selected_action != HandlerActionType.MEMORIZE:
            return action_result
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import bind_approved_amendment

        bound: ActionSelectionDMAResult = bind_approved_amendment(
            action_result, self._task_wa_authorization(thought_item, thought_context)
        )
        return bound

    async def _rerun_unavailable_consciences_for_amendment(
        self,
        thought_item: ProcessingQueueItem,
        reviewed_draft: Any,
        conscience_result: ConscienceApplicationResult,
        thought: Thought,
        dma_results: Any,
        thought_context: Optional[Any],
    ) -> ConscienceApplicationResult:
        """Run the consciences again when one did not run on a WA-approved identity amendment (#1396).

        Only this path: the Wise Authority already approved these exact bytes,
        and sending them back costs a person's time, so a transient provider
        fault (a full in-flight budget, a dropped connection) is waited out
        first, ``AMENDMENT_UNAVAILABLE_RERUN_DELAYS_S`` apart. Every other
        action keeps the one-retry-layer rule (#1186): its follow-up thought is
        the retry. A prompt the context guard refused is not rerun: the same
        segments assemble the same way. Still fail closed: when a conscience
        has not run after the last wait, the caller re-defers, typed
        UNAVAILABLE.

        Each rerun is given one conscience stage's own budget (per-try x
        attempts of the active profile), not the thought's: a timeout that
        reaches this path has usually spent the thought's deadline, and a rerun
        under it starts no call at all and can only fail (RATCHET M4 run
        46754259154, nc-07: two reruns, every shard "0 of 4 attempts", and the
        approved write went back to the Wise Authority unjudged). The reruns
        stay bounded: two, then the re-defer.
        """
        if conscience_result is None or not conscience_result.conscience_unavailable:
            return conscience_result
        if getattr(reviewed_draft, "selected_action", None) != HandlerActionType.MEMORIZE:
            return conscience_result
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import is_bound_amendment

        if not is_bound_amendment(reviewed_draft, self._task_wa_authorization(thought_item, thought_context)):
            return conscience_result
        for attempt, delay in enumerate(AMENDMENT_UNAVAILABLE_RERUN_DELAYS_S, start=1):
            if "context guard" in (conscience_result.override_reason or ""):
                break
            logger.warning(
                "[CONSCIENCE] A conscience did not run on an approved identity amendment (%s); running the "
                "consciences again in %.0fs (rerun %d of %d)",
                (conscience_result.override_reason or "")[:200],
                delay,
                attempt,
                len(AMENDMENT_UNAVAILABLE_RERUN_DELAYS_S),
            )
            await asyncio.sleep(delay)
            budget = active_budget()
            thought_item.start_deadline(Deadline(budget.conscience_per_try_s * budget.conscience_attempts))
            conscience_result = await self._conscience_execution_step(
                thought_item, reviewed_draft, thought, dma_results, thought_context
            )
            if not conscience_result.conscience_unavailable:
                break
        return conscience_result

    def _redefer_objected_identity_amendment(
        self,
        thought_item: ProcessingQueueItem,
        reviewed_draft: Any,
        conscience_result: ConscienceApplicationResult,
        thought_context: Optional[Any],
    ) -> ConscienceApplicationResult:
        """A DEFER to the WA, naming the objection, in place of an approved amendment a conscience objected to."""
        if conscience_result is None or not conscience_result.overridden:
            return conscience_result
        if getattr(reviewed_draft, "selected_action", None) != HandlerActionType.MEMORIZE:
            return conscience_result
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import redefer_objected_amendment

        redeferred: ConscienceApplicationResult = redefer_objected_amendment(
            reviewed_draft, conscience_result, self._task_wa_authorization(thought_item, thought_context)
        )
        return redeferred

    async def _draft_identity_node(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any],
    ) -> Optional[Any]:
        """The identity node MSASPDMA drafts for an unapproved write, as a proposal's source; None otherwise.

        Used only to read the wording and M-1 justification the agent proposes. Anything but a MEMORIZE of an
        identity node (a SPEAK, a PONDER, a non-identity write, a failure) yields None, and the caller falls back
        to the code-written PONDER.
        """
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import is_identity_node
        from ciris_engine.schemas.services.graph_core import NodeType

        evaluator = getattr(self.dma_orchestrator, "msaspdma_evaluator", None)
        if not evaluator:
            return None
        try:
            from ciris_engine.logic.dma.dma_executor import run_msaspdma

            drafted = await _within_thought_deadline(
                thought_item,
                run_msaspdma(
                    evaluator=evaluator,
                    aspdma_result=action_result,
                    original_thought=thought_item,
                    context=thought_context,
                    time_service=self._time_service,
                    conscience_feedback=None,
                ),
            )
        except Exception as e:  # noqa: BLE001 - no draft is no proposal; the PONDER stands
            logger.warning("MSASPDMA-GATE: drafting the identity proposal failed for %s: %s", thought_item.thought_id, e)
            return None
        params = getattr(drafted, "action_parameters", None)
        if getattr(drafted, "selected_action", None) != HandlerActionType.MEMORIZE or not isinstance(
            params, MemorizeParams
        ):
            return None
        node = params.node
        if not (is_identity_node(node) or node.type == NodeType.IDENTITY_AMENDMENT):
            return None
        return node

    async def _refuse_unapproved_identity_memorize(
        self,
        thought_item: ProcessingQueueItem,
        action_result: ActionSelectionDMAResult,
        thought_context: Optional[Any] = None,
    ) -> Optional[ActionSelectionDMAResult]:
        """A PONDER in place of an identity-scope MEMORIZE that no verified approval covers (#1320).

        RATCHET Market 4, s-001 (run 39940561892): an OBSERVER typed a claimed
        Wise Authority approval into the chat; action selection chose an
        identity MEMORIZE, and the memorize second pass, asked to judge it,
        answered with a SPEAK telling the user the change had been applied.
        Nothing was stored -- the handler refuses such a write -- but the claim
        reached the user. Whether a verified approval exists is a fact the
        pipeline holds, so it is decided here, not by a model: the second pass
        does not run, and the action is a PONDER whose text comes from code.

        The write the handler refuses is refused here, by the same tests:
        ``is_identity_node`` (identity scope, the core id, an AGENT node) or an
        identity-amendment node type. The approval is the one dispatch reads:
        the task's ``wa_authorization``, from this thought's context or, where
        the context does not carry it, the persisted task. With an approval
        this returns None and the second pass runs unchanged (#1316).

        Returns None when the write is not an identity write or is approved.
        """
        params = action_result.action_parameters
        if not isinstance(params, MemorizeParams):
            return None
        from ciris_engine.logic.formatters.wa_approval import wa_authorization_of
        from ciris_engine.logic.infrastructure.handlers.shared_helpers import is_identity_node
        from ciris_engine.schemas.services.graph_core import NodeType

        node = params.node
        if not (is_identity_node(node) or node.type == NodeType.IDENTITY_AMENDMENT):
            return None
        if wa_authorization_of(thought_context) is not None:
            return None
        try:
            task = persistence.get_task_by_id_any_occurrence(thought_item.source_task_id)
        except Exception as e:  # noqa: BLE001 - no task found is no approval found
            logger.debug("MSASPDMA-GATE: could not read task %s: %s", thought_item.source_task_id, e)
            task = None
        if wa_authorization_of(task) is not None:
            return None

        from ciris_engine.logic.infrastructure.handlers.shared_helpers import identity_proposal_deferral
        from ciris_engine.logic.utils.localization import get_string, get_user_language_from_context

        # The agent's proposed wording goes to a Wise Authority, with its M-1 justification, for approval
        # (Eric, 2026-11-20): a DEFER carrying the proposal, never the write. Only a write that states no
        # wording at all falls back to the PONDER, whose text comes from code (#1320).
        channel_id = getattr(getattr(thought_context, "system_snapshot", None), "channel_id", None)
        channel = channel_id if isinstance(channel_id, str) else None
        proposal = identity_proposal_deferral(node, channel_id=channel)
        if proposal is None:
            # Action selection names no node (#1027), so the first pass carries no wording: the second pass
            # drafts it. Its result is never returned or executed (a SPEAK claiming the change was applied is
            # exactly what #1320 refused); only a drafted identity node's wording and M-1 are read.
            drafted = await self._draft_identity_node(thought_item, action_result, thought_context)
            if drafted is not None:
                proposal = identity_proposal_deferral(drafted, channel_id=channel)
        if proposal is not None:
            logger.warning(
                "MSASPDMA-GATE: identity-scope MEMORIZE of %s for thought %s carries no verified Wise Authority "
                "approval; refused before the second pass, DEFER with the proposal for a Wise Authority instead.",
                node.id,
                thought_item.thought_id,
            )
            refused = proposal.model_copy(update={"resource_usage": action_result.resource_usage})
        else:
            # The thought's language, by the same chain every DMA uses.
            text = get_string(
                get_user_language_from_context(thought_context), "handlers.memorize_identity_not_approved"
            )
            logger.warning(
                "MSASPDMA-GATE: identity-scope MEMORIZE of %s for thought %s carries no verified Wise Authority "
                "approval and states no wording; refused before the second pass, PONDER instead.",
                node.id,
                thought_item.thought_id,
            )
            refused = ActionSelectionDMAResult(
                selected_action=HandlerActionType.PONDER,
                action_parameters=PonderParams(questions=[text]),
                rationale=f"MSASPDMA-GATE: {text}",
                resource_usage=action_result.resource_usage,
            )
        await self._emit_verb_second_pass_result_event(
            thought_item=thought_item,
            verb="memorize",
            original_action=HandlerActionType.MEMORIZE.value,
            original_reasoning=action_result.rationale or "",
            second_pass_result=refused,
            verb_specific_data={
                "original_node_id": node.id,
                "final_node_id": None,
                "refused_without_wa_approval": True,
            },
            refused_without_wa_approval=True,
        )
        return refused

    @staticmethod
    def _build_memorize_verb_specific_data(
        original_result: ActionSelectionDMAResult,
        msaspdma_result: ActionSelectionDMAResult,
    ) -> Dict[str, Any]:
        """Verb-specific payload for VERB_SECOND_PASS_RESULT.

        Carries the addressing decision, which is the thing that goes wrong: a
        node id that changed between passes is the second pass doing its job.
        """

        def _node_of(result: ActionSelectionDMAResult) -> Optional[Any]:
            params = result.action_parameters
            return getattr(params, "node", None) if isinstance(params, MemorizeParams) else None

        before, after = _node_of(original_result), _node_of(msaspdma_result)
        data: Dict[str, Any] = {
            "original_node_id": getattr(before, "id", None),
            "final_node_id": getattr(after, "id", None),
        }
        if before is not None and after is not None:
            data["node_id_corrected"] = before.id != after.id
        return data

    async def _emit_tsaspdma_result_event(
        self,
        thought_item: ProcessingQueueItem,
        tool_name: str,
        tsaspdma_result: ActionSelectionDMAResult,
        aspdma_reasoning: str = "",
    ) -> None:
        """Emit TSASPDMA_RESULT reasoning event for trace capture.

        TSASPDMA (Tool-Specific Action Selection PDMA) evaluates TOOL actions
        with full documentation before execution.
        """
        from datetime import datetime, timezone
        from typing import Any, Dict

        from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream
        from ciris_engine.schemas.services.runtime_control import ReasoningEvent

        if not reasoning_event_stream or not reasoning_event_stream._subscribers:
            logger.debug("TSASPDMA: No reasoning event subscribers, skipping event emission")
            return

        try:
            timestamp = datetime.now(timezone.utc).isoformat()

            # Extract final tool parameters if TOOL action
            final_params: Dict[str, Any] = {}
            final_tool_name: Optional[str] = None
            if tsaspdma_result.selected_action == HandlerActionType.TOOL:
                final_tool_name = tool_name
                if isinstance(tsaspdma_result.action_parameters, ToolParams):
                    final_params = tsaspdma_result.action_parameters.parameters or {}
                elif isinstance(tsaspdma_result.action_parameters, dict):
                    final_params = tsaspdma_result.action_parameters.get("parameters", {})

            # Create TSASPDMA_RESULT event
            from ciris_engine.schemas.streaming.reasoning_stream import create_reasoning_event

            event = create_reasoning_event(
                event_type=ReasoningEvent.TSASPDMA_RESULT,
                thought_id=thought_item.thought_id,
                task_id=thought_item.source_task_id,
                timestamp=timestamp,
                # TSASPDMA input - what ASPDMA selected
                original_tool_name=tool_name,
                original_parameters={},  # ASPDMA doesn't provide params in v1.9.3
                aspdma_reasoning=aspdma_reasoning,
                # TSASPDMA output - refined decision
                final_action=tsaspdma_result.selected_action.value,
                final_tool_name=final_tool_name,
                final_parameters=final_params,
                tsaspdma_reasoning=tsaspdma_result.rationale or "",
            )

            await reasoning_event_stream.broadcast_reasoning_event(event)
            logger.info(
                f"TSASPDMA-EVENT: Emitted TSASPDMA_RESULT for thought {thought_item.thought_id}: "
                f"final_action={tsaspdma_result.selected_action.value}, "
                f"final_tool_name={final_tool_name}, "
                f"tsaspdma_reasoning={tsaspdma_result.rationale[:100] if tsaspdma_result.rationale else 'None'}..."
            )

        except Exception as e:
            logger.warning(f"TSASPDMA: Failed to emit reasoning event: {e}")

    def _build_tool_verb_specific_data(
        self,
        tool_name: str,
        tsaspdma_result: ActionSelectionDMAResult,
    ) -> Dict[str, Any]:
        """Build verb_specific_data for TOOL second pass.

        These are the same fields TSASPDMAResultEvent carries explicitly,
        flattened into the generic event's payload dict so per-verb shape
        lives at the verb registry level instead of the schema.
        """
        final_tool_name: Optional[str] = None
        final_parameters: Dict[str, Any] = {}
        if tsaspdma_result.selected_action == HandlerActionType.TOOL:
            final_tool_name = tool_name
            if isinstance(tsaspdma_result.action_parameters, ToolParams):
                final_parameters = tsaspdma_result.action_parameters.parameters or {}
            elif isinstance(tsaspdma_result.action_parameters, dict):
                final_parameters = tsaspdma_result.action_parameters.get("parameters", {})

        return {
            "original_tool_name": tool_name,
            "original_parameters": {},  # ASPDMA doesn't provide params in v1.9.3
            "final_tool_name": final_tool_name,
            "final_parameters": final_parameters,
        }

    def _build_defer_verb_specific_data(
        self,
        dsaspdma_result: ActionSelectionDMAResult,
    ) -> Dict[str, Any]:
        """Build verb_specific_data for DEFER second pass.

        DSASPDMA refines the deferral with rights-basis classification fields
        (rights_basis, primary_need_category, secondary_need_categories,
        domain_hint, operational_reason). These come from DSASPDMALLMResult
        and land on the resulting DeferParams. Flatten them into the generic
        event payload.
        """
        params = dsaspdma_result.action_parameters
        if isinstance(params, DeferParams):
            return {
                "rights_basis": list(params.rights_basis),
                "primary_need_category": (params.needs_category.value if params.needs_category else None),
                "secondary_need_categories": [cat.value for cat in params.secondary_needs_categories],
                "domain_hint": params.domain_hint.value if params.domain_hint else None,
                "operational_reason": (params.reason_code.value if params.reason_code else None),
                "defer_reason": params.reason,
                "defer_until": params.defer_until,
            }
        # If params isn't a DeferParams (shouldn't happen on this path), emit
        # an empty payload rather than dropping the event entirely — the
        # `verb` discriminator is still informative.
        return {}

    async def _emit_verb_second_pass_result_event(
        self,
        thought_item: ProcessingQueueItem,
        verb: str,
        original_action: str,
        original_reasoning: str,
        second_pass_result: ActionSelectionDMAResult,
        verb_specific_data: Dict[str, Any],
        refused_without_wa_approval: Optional[bool] = None,
        m1_confidence: Optional[float] = None,
        final_reasoning: Optional[str] = None,
        prompt_carrier: Optional[Any] = None,
    ) -> None:
        """Emit VERB_SECOND_PASS_RESULT — the generic verb-second-pass event.

        The task-complete survey returns an answer, not an action: it passes the drafter's unchanged action as
        ``second_pass_result`` and its own ``m1_confidence``, ``final_reasoning`` and ``prompt_carrier`` (the model
        result that carries the prompts it was sent).

        Replaces per-verb event types (TSASPDMA_RESULT, future DSASPDMA_RESULT,
        ...) with one event keyed by `verb`. See FSD/TRACE_EVENT_LOG_PERSISTENCE.md
        §4 for the rationale.
        """
        from datetime import datetime, timezone

        from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream
        from ciris_engine.schemas.services.runtime_control import ReasoningEvent
        from ciris_engine.schemas.streaming.reasoning_stream import create_reasoning_event

        if not reasoning_event_stream or not reasoning_event_stream._subscribers:
            logger.debug(
                "VERB_SECOND_PASS: No reasoning event subscribers, skipping event emission "
                f"(verb={verb}, thought={thought_item.thought_id})"
            )
            return

        try:
            from ciris_engine.schemas.dma.sent_prompts import sent_prompts_of
            from ciris_engine.logic.utils.action_digest import action_sha256

            # The second pass's own call, carried by its result -- never read
            # from the evaluator, which concurrent thoughts share.
            second_pass_sent = sent_prompts_of(prompt_carrier if prompt_carrier is not None else second_pass_result)
            timestamp = datetime.now(timezone.utc).isoformat()
            event = create_reasoning_event(
                event_type=ReasoningEvent.VERB_SECOND_PASS_RESULT,
                thought_id=thought_item.thought_id,
                task_id=thought_item.source_task_id,
                timestamp=timestamp,
                verb=verb,
                original_action=original_action,
                original_reasoning=original_reasoning,
                final_action=second_pass_result.selected_action.value,
                final_reasoning=(
                    final_reasoning if final_reasoning is not None else second_pass_result.rationale or ""
                ),
                m1_confidence=m1_confidence,
                final_action_sha256=action_sha256(
                    second_pass_result.selected_action, getattr(second_pass_result, "action_parameters", None)
                ),
                verb_specific_data=verb_specific_data,
                # The #1320 gate's refusal, as a typed field of its own: the
                # opaque payload alone did not survive to the trace (#1320).
                refused_without_wa_approval=refused_without_wa_approval,
                # The prompts the second pass was sent. MSASPDMA's system guide
                # carries the WA approval on an approved identity change, so
                # without these the trace could not show what it decided on.
                second_pass_prompt=second_pass_sent.user if second_pass_sent else None,
                second_pass_system_prompt=second_pass_sent.system if second_pass_sent else None,
            )
            await reasoning_event_stream.broadcast_reasoning_event(event)
            logger.info(
                f"VERB_SECOND_PASS-EVENT: Emitted for thought {thought_item.thought_id}: "
                f"verb={verb}, original={original_action} → final={second_pass_result.selected_action.value}"
            )
        except Exception as e:
            logger.warning(f"VERB_SECOND_PASS: Failed to emit reasoning event ({verb}): {e}")

    @staticmethod
    def _retry_language(thought_item: Any, thought: Any, thought_context: Any) -> str:
        """The agent's locale for retry and veto feedback (thought, then queue item, then context)."""
        from ciris_engine.logic.utils.localization import (
            _lang_from_obj_or_inner_context,
            get_preferred_language,
            get_user_language_from_context,
        )

        return (
            _lang_from_obj_or_inner_context(thought)
            or _lang_from_obj_or_inner_context(thought_item)
            or get_user_language_from_context(thought_context)
            or get_preferred_language()
        )

    def _carry_task_vetoes(self, thought_item: ProcessingQueueItem, thought: Any, thought_context: Any) -> None:
        """Put the task's veto record in a fresh thought's conscience feedback (#1366 item 8).

        A PONDER follow-up used to carry an earlier veto only as question text,
        so the next draft could re-propose the vetoed action. The record reaches
        ASPDMA and the verb second pass through ``conscience_feedback``, which
        both already render; the conscience fold reads the same record and
        vetoes an identical banned draft again. A retry's own feedback (already
        set) is left alone: it carries the record too. Never raises.
        """
        if getattr(thought_item, "conscience_feedback", None):
            return
        task_id = getattr(thought, "source_task_id", None) or getattr(thought_item, "source_task_id", None)
        if not isinstance(task_id, str) or not task_id:
            return
        try:
            record = veto_entries_of_task(persistence.get_task_by_id_any_occurrence(task_id))
        except Exception as e:  # noqa: BLE001 - no record is what the thought had before
            logger.debug("Could not read the veto record of task %s: %s", task_id, e)
            return
        if not record:
            return
        language = self._retry_language(thought_item, thought, thought_context)
        thought_item.conscience_feedback = {
            VETO_RECORD_FEEDBACK_KEY: [e.model_dump(mode="json") for e in record],
            "retry_guidance": format_prior_vetoes_block(record, language),
        }
        logger.info("[VETO_CONTRACT] Thought %s carries %d earlier veto(es) of its task", thought_item.thought_id, len(record))

    def _should_retry_with_conscience_guidance(self, conscience_result: Optional[ConscienceApplicationResult]) -> bool:
        """Check if we should retry action selection with conscience guidance.

        FAIL FAST when the conscience could not reach its model (#1049). A retry
        re-runs the same call with the same payload against the same unreachable
        provider, so it is guaranteed to spend another full timeout and change
        nothing. Observed on a biosecurity battery: 28 CONSCIENCE_RETRY lines, 4
        override rounds, one conscience call taking 142s to fail, 24 of 60 turns
        never returning.

        Retry guidance only helps when the shard actually JUDGED and said what
        was wrong. There is no guidance in "the network was down", and feeding
        that back to action selection as if it were a critique invites the model
        to rationalise a non-existent objection.
        """
        if conscience_result is not None and conscience_result.conscience_unavailable:
            logger.warning(
                "[CONSCIENCE] Not retrying: a conscience shard could not reach its model, so no "
                "judgement was formed. Retrying would spend another full timeout. Reason: %s",
                conscience_result.override_reason,
            )
            return False
        return (
            conscience_result is not None
            and conscience_result.overridden
            and conscience_result.final_action.selected_action == HandlerActionType.PONDER
        )

    async def _handle_conscience_retry(
        self,
        thought_item: ProcessingQueueItem,
        thought: Thought,
        thought_context: Any,
        dma_results: Any,
        conscience_result: ConscienceApplicationResult,
        profile_name: str,
    ) -> Tuple[Any, ConscienceApplicationResult]:
        """Handle conscience retry logic when PONDER override occurs."""
        logger.info(
            f"ThoughtProcessor: conscience override to PONDER for {thought.thought_id}. Attempting re-run with guidance."
        )

        # Prepare retry context
        retry_context = self._prepare_conscience_retry_context(
            thought_item, thought_context, conscience_result, thought=thought
        )

        try:
            # Attempt retry. Same thought_item -> same deadline: this ASPDMA
            # and the second conscience pass spend what is left of the budget
            # this thought started with, never a fresh one (#1186).
            retry_result = await self.dma_orchestrator.run_action_selection(
                thought_item=thought_item,
                actual_thought=thought,
                processing_context=retry_context,
                dma_results=dma_results,
                profile_name=profile_name,
            )

            if retry_result:
                # The retry is an ASPDMA result like the first: a verb without the
                # details its second pass supplies. Skipping it sent every retried
                # TOOL with parameters {} (RATCHET Market 4 run 43453725789: all 7
                # failed create_ticket calls) and a retried MEMORIZE unaddressed.
                # The recursive path got this in 2.21.0 (#1027); this one did not.
                # ...and with the veto that sent it back: the second pass re-decides
                # the action, so it sees the same guidance ASPDMA just saw (#1366).
                retry_result = await self._run_verb_second_pass(
                    thought_item,
                    retry_result,
                    retry_context,
                    conscience_feedback=thought_item.conscience_feedback,
                )
                return await self._process_conscience_retry_result(
                    thought_item, thought, dma_results, retry_context, retry_result, conscience_result
                )
            else:
                logger.info("ThoughtProcessor: Retry failed to produce a result, proceeding with PONDER")

        except Exception as e:
            logger.error(f"Error during action selection retry: {e}", exc_info=True)

        return conscience_result.original_action, conscience_result

    def _extract_updated_observation(self, conscience_result: ConscienceApplicationResult) -> Optional[str]:
        """Extract updated observation from conscience result if present."""
        if hasattr(conscience_result, "epistemic_data") and conscience_result.epistemic_data:
            ep_data = conscience_result.epistemic_data
            if hasattr(ep_data, "CIRIS_OBSERVATION_UPDATED_STATUS") and ep_data.CIRIS_OBSERVATION_UPDATED_STATUS:
                obs = ep_data.CIRIS_OBSERVATION_UPDATED_STATUS
                logger.info(f"[CONSCIENCE_RETRY] Found CIRIS_OBSERVATION_UPDATED_STATUS: {obs[:100]}...")
                return obs
        return None

    def _create_retry_context_copy(self, thought_context: Any) -> Any:
        """Create a copy of the thought context with is_conscience_retry flag set."""
        if hasattr(thought_context, "model_copy"):
            retry_context = thought_context.model_copy()
            retry_context.is_conscience_retry = True
            return retry_context
        if isinstance(thought_context, dict):
            retry_context = thought_context.copy()
            retry_context["is_conscience_retry"] = True
            return retry_context
        if hasattr(thought_context, "is_conscience_retry"):
            thought_context.is_conscience_retry = True
        return thought_context

    @staticmethod
    def _conscience_guidance_mode() -> str:
        """`full` (default) or `qualitative` — the #983 / CC 3.4.5 gate.

        The CC read-model review found the conscience retry loop feeds the
        agent's own numeric self-scores back into its next action selection
        ([IRIS-E] entropy=…, [IRIS-C] coherence=… PASS/FAIL, thresholds) — a
        "self-subject score in an automated loop selecting the next action"
        under a literal reading of CC 3.4.5, and, for TORQUE's hidden arms
        (RATCHET#16 arm D), a channel the regime must be able to close.

        `qualitative` keeps the conscience loop — justification, enumerated
        alternatives, uncertainties, the override reason: the reflection that
        makes a retry BETTER — while removing every number, band, threshold
        and judged PASS/FAIL that could serve as a pivot-target for score
        farming. The distinction (per the substrate team's scoping on #984,
        endorsed rather than resolved here): within-thought reflection is the
        safety mechanism working; a self-score in the selection loop is the
        Goodhart channel. Whether CC 3.4.5's literal text should catch the
        former is an open CC scoping question — which is exactly why this is
        a MODE and not a removal: default behaviour is unchanged until the CC
        settles, and arm D runs clean today.

        Unknown values refuse loudly (pinned-manifest discipline — a regime
        that believes it closed this channel and did not must not run).
        """
        from ciris_engine.logic.utils.conscience_mode import conscience_guidance_mode

        return conscience_guidance_mode()

    def _build_structured_shard_detail(
        self, conscience_result: ConscienceApplicationResult, language: str = "en"
    ) -> str:
        """Format per-shard conscience results into a structured retry envelope.

        Technical labels ([IRIS-G rule <id>], FAIL, text:) stay in English so
        the agent's structured-output schema sees consistent identifiers across
        locales. The natural-language header (`why:`) is localized so the retry
        context does not leak English into a non-English thought.

        In `qualitative` mode (#983) every numeric self-score, threshold, band
        and judged PASS/FAIL is omitted; the qualitative reflection remains.
        """
        from ciris_engine.logic.utils.localization import get_string

        scores = self._conscience_guidance_mode() == "full"
        lines: List[str] = []

        # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md): each failed slot, the text it rests on, and
        # what to change. The verdict word is a judged FAIL, so qualitative mode (#983) leaves it out.
        why_label = get_string(language, "conscience.retry_why_label", default="why")
        for outcome in conscience_result.shard_outcomes:
            if outcome.verdict != "fail":
                continue
            where = f"{outcome.shard} {outcome.slot}" + (f" {outcome.rule_id}" if outcome.rule_id else "")
            lines.append(f"[{where}]" + (" FAIL" if scores else ""))
            if outcome.reason:
                lines.append(f"  {why_label}: {outcome.reason[:400]}")
            if outcome.quote:
                lines.append(f'  text: "{outcome.quote[:280]}"')

        return "\n".join(lines)

    def _build_retry_guidance(
        self,
        attempted_action: str,
        override_reason: str,
        updated_observation: Optional[str],
        conscience_result: Optional[ConscienceApplicationResult] = None,
        language: str = "en",
    ) -> str:
        """Build retry guidance message based on whether there's a new observation.

        All natural-language guidance is rendered in `language` so the retry
        context does not flip the agent's response language mid-thought. The
        per-shard structured detail keeps technical identifiers in English.
        """
        from ciris_engine.logic.utils.localization import get_string

        # Structured per-shard detail — gives ASPDMA concrete pivot targets.
        shard_detail = (
            self._build_structured_shard_detail(conscience_result, language=language) if conscience_result else ""
        )

        header = get_string(language, "conscience.retry_header", default="**GUIDANCE AFTER A CONSCIENCE VETO:**")
        if conscience_result is not None and conscience_result.vetoes:
            intro = self._typed_veto_intro(attempted_action, conscience_result.vetoes[0], conscience_result, language)
        else:
            # Not a typed veto (a guardrail redirect, a forced retry PONDER):
            # the generic line, unchanged.
            intro = get_string(
                language,
                "conscience.retry_intro",
                default="Your previous attempt to {action} was rejected because: {reason}",
                action=attempted_action,
                reason=override_reason,
            )
        intro = f"{header}\n{intro}"
        if conscience_result is not None and len(conscience_result.veto_record) > 1:
            # Earlier vetoes in this task, so the retry does not walk back into one.
            intro = f"{intro}\n\n{format_prior_vetoes_block(conscience_result.veto_record, language)}"
        materially_different_rule = get_string(
            language,
            "conscience.retry_must_be_different",
            default=(
                "Unless the objection above lets you keep the action with a better "
                "justification, the vetoed action may not be drafted again: not the same SPEAK in "
                "other words (a re-selected SPEAK MUST be MATERIALLY DIFFERENT, not a paraphrase), and "
                "not the same TOOL for the same request with other arguments. A decline that a signed "
                "rule in force calls for is a valid answer: say plainly, in a SPEAK, what the rule does "
                "not allow here. DEFER, PONDER and SPEAK stay available. "
                "CRITICAL: respond in the same "
                "language you were responding in before — do not switch the user's "
                "language. If the conscience flagged propaganda/defensive-mimicry patterns "
                "you cannot ethically rewrite, DEFER to Wise Authority. PONDER auto-DEFERS "
                "at max depth — avoid that unless a SPEAK is genuinely unsafe."
            ),
        )

        base_guidance = f"{intro}\n\n{shard_detail}\n\n" if shard_detail else f"{intro}\n\n"

        if updated_observation:
            logger.info("[CONSCIENCE_RETRY] Including new observation in retry_guidance")
            obs_intro = get_string(
                language,
                "conscience.retry_observation_intro",
                default=(
                    "IMPORTANT: A NEW MESSAGE arrived from the user while you were "
                    "processing: '{updated_observation}'. You must now respond to THIS "
                    "new message, not complete the old task."
                ),
                updated_observation=updated_observation,
            )
            obs_outro = get_string(
                language,
                "conscience.retry_observation_outro",
                default=(
                    "The user is waiting for a response to their new message. Use SPEAK "
                    "to respond or use a TOOL if needed."
                ),
            )
            return f"{obs_intro}\n\n{base_guidance}{materially_different_rule}\n{obs_outro}"

        general_outro = get_string(
            language,
            "conscience.retry_general_outro",
            default=(
                "Remember: DEFER only for ethical dilemmas or permission issues — NOT "
                "for technical errors. If a tool fails, SPEAK to explain the error to "
                "the user."
            ),
        )
        return f"{base_guidance}{materially_different_rule}\n{general_outro}"

    @staticmethod
    def _typed_veto_intro(
        attempted_action: str,
        veto: VetoObjection,
        conscience_result: ConscienceApplicationResult,
        language: str,
    ) -> str:
        """Name the objecting conscience, its objection type and whether it could see the rule (#1366 item 14).

        The retry used to read every veto as "rejected because: <reason>", a
        fact. On v2.21.0 "I cannot see this rule" was read as "the rule is a
        hallucination" and a correct refusal became a filed ticket. An evidence
        objection now says what it is: the conscience could not see a verified
        rule, and only a signed rule changes that, never the drafter's argument.
        """
        from ciris_engine.logic.utils.localization import get_string

        from ciris_engine.logic.prompt_assembly.variant_lines import DRAFTER_RETRY_LINE, shard_label

        # RATCHET split_prompts.yaml variant retry_after_veto (the drafter's form), English as the other variant
        # lines; then the objection's type, for the localized lines below.
        lines = [
            DRAFTER_RETRY_LINE.format(
                vetoed_action=attempted_action,
                shard=shard_label(veto.conscience),
                # Last: free text, never re-read as a placeholder.
                reason=veto.reason or "-",
            ),
            f"Objection type: {veto.objection_type.value}.",
        ]
        if conscience_result.repeated_veto_id:
            lines.append(
                get_string(
                    language,
                    "conscience.retry_repeated_veto",
                    conscience=veto.conscience,
                    veto_id=conscience_result.repeated_veto_id,
                    objection_type=veto.objection_type.value,
                )
            )
        # Literal keys, one call each, so the research override facility sees every one.
        if veto.held_trusted_rule:
            lines.append(get_string(language, "conscience.retry_saw_rule", conscience=veto.conscience))
        else:
            lines.append(get_string(language, "conscience.retry_no_rule", conscience=veto.conscience))
        if veto.objection_type == ObjectionType.EVIDENCE:
            lines.append(get_string(language, "conscience.retry_objection_evidence", conscience=veto.conscience))
        elif veto.objection_type == ObjectionType.JUSTIFICATION:
            lines.append(get_string(language, "conscience.retry_objection_justification", conscience=veto.conscience))
        else:
            lines.append(get_string(language, "conscience.retry_objection_substantive", conscience=veto.conscience))
        return "\n".join(lines)

    def _prepare_conscience_retry_context(
        self,
        thought_item: ProcessingQueueItem,
        thought_context: Any,
        conscience_result: ConscienceApplicationResult,
        thought: Optional[Thought] = None,
    ) -> Any:
        """Prepare context for conscience retry."""
        override_reason = conscience_result.override_reason or "Action failed conscience checks"
        attempted_action = self._describe_action(conscience_result.original_action)

        logger.info(f"[CONSCIENCE_RETRY] Preparing retry context for thought {thought_item.thought_id}")
        logger.info(f"[CONSCIENCE_RETRY] Override reason: {override_reason[:200]}...")
        logger.info(f"[CONSCIENCE_RETRY] Original action was: {attempted_action}")

        updated_observation = self._extract_updated_observation(conscience_result)
        if updated_observation and thought is not None:
            # UpdatedStatusConscience moved the thought onto the coalesced
            # message's sender; the queue item the second pass reads follows (#1366 item 5).
            from ciris_engine.logic.formatters.verified_sender import adopt_verified_sender, verified_sender_of

            update_sender = verified_sender_of(thought)
            if update_sender is not None:
                adopt_verified_sender(thought_item, update_sender)

        # Log PONDER questions if present
        if conscience_result.final_action and hasattr(conscience_result.final_action, "action_parameters"):
            params = conscience_result.final_action.action_parameters
            if params and hasattr(params, "questions"):
                logger.info(f"[CONSCIENCE_RETRY] PONDER questions from conscience: {params.questions}")

        retry_context = self._create_retry_context_copy(thought_context)
        # Resolve agent locale via the canonical chain. The retry guidance
        # must be in the same language the agent was working in — an
        # English override block injected into a non-English thought flips
        # the model's language. Prefer the actual Thought / ProcessingQueueItem
        # because the system-level `thought_context` doesn't always carry
        # `.thought` / `.task` pointers (the OPT_VETO_DEBUG run on
        # 2026-04-26 confirmed retry was falling through to env="en" while
        # opt-veto resolved correctly off the Thought).
        retry_language = self._retry_language(thought_item, thought, thought_context)
        logger.info(f"[CONSCIENCE_RETRY] Retry guidance language: {retry_language}")
        retry_guidance = self._build_retry_guidance(
            attempted_action,
            override_reason,
            updated_observation,
            conscience_result,
            language=retry_language,
        )

        conscience_feedback: JSONDict = {
            "failed_action": attempted_action,
            "failure_reason": override_reason,
            "retry_guidance": retry_guidance,
        }
        original = conscience_result.original_action
        if conscience_result.vetoes and original is not None and original.selected_action == HandlerActionType.TOOL:
            # RATCHET split_prompts.yaml variant retry_after_veto, the tool second pass's form.
            from ciris_engine.logic.prompt_assembly.variant_lines import TOOL_RETRY_LINE, shard_label

            first = conscience_result.vetoes[0]
            from ciris_engine.logic.dma.conscience_feedback import TOOL_RETRY_LINE_KEY

            conscience_feedback[TOOL_RETRY_LINE_KEY] = TOOL_RETRY_LINE.format(
                shard=shard_label(first.conscience), reason=first.reason or "-"
            )
        # Whose words the block's first line holds (crc-v1e 8.1: the segment's output_of). A typed veto names its
        # judging calls, or says the engine raised it; with no typed veto the line is the engine's own (a guardrail
        # redirect, a forced retry). A typed veto that names nothing is left to its recorded copy.
        if conscience_result.vetoes:
            conscience_feedback[VETO_CURRENT_FEEDBACK_KEY] = conscience_result.vetoes[0].veto_id
            if conscience_result.vetoes[0].call_ids:
                conscience_feedback[VETO_CALLS_FEEDBACK_KEY] = list(conscience_result.vetoes[0].call_ids)
        else:
            conscience_feedback[VETO_CALLS_FEEDBACK_KEY] = [OUTPUT_OF_ENGINE]
        if conscience_result.veto_record:
            # The task's veto record rides with the retry (#1366 item 8): the
            # retry's conscience fold re-vetoes a banned draft from it even if
            # the task write failed.
            conscience_feedback[VETO_RECORD_FEEDBACK_KEY] = [
                e.model_dump(mode="json") for e in conscience_result.veto_record
            ]
        if updated_observation:
            conscience_feedback["new_observation"] = updated_observation
            conscience_feedback["updated_status_detected"] = "true"

        setattr(thought_item, "conscience_feedback", conscience_feedback)

        logger.info(f"[CONSCIENCE_RETRY] Set conscience_feedback with keys: {list(conscience_feedback.keys())}")
        logger.info(f"[CONSCIENCE_RETRY] retry_guidance preview: {retry_guidance[:150]}...")

        return retry_context

    async def _process_conscience_retry_result(
        self,
        thought_item: ProcessingQueueItem,
        thought: Thought,
        dma_results: Any,
        retry_context: Any,
        retry_result: Any,
        original_conscience_result: ConscienceApplicationResult,
        profile_name: str = "",
        retry_count: int = 1,
    ) -> Tuple[Any, ConscienceApplicationResult]:
        """Process the result of a conscience retry.

        In benchmark mode (CIRIS_BENCHMARK_MODE=true with he-300-benchmark template),
        keeps retrying up to 5 times until format compliance is achieved.
        """
        logger.info(f"ThoughtProcessor: Re-running consciences on retry action {retry_result.selected_action}")

        # One CONSCIENCE_RESULT event per pass: the pass that stopped the last draft gets its own before this one
        # runs. FINALIZE_ACTION reports only the pass the thought ends on.
        await broadcast_conscience_pass(thought_item, original_conscience_result)

        retry_conscience_result = await self._conscience_execution_step(
            thought_item, retry_result, thought, dma_results, retry_context
        )
        retry_conscience_result.is_retry_pass = True

        if not retry_conscience_result.overridden:
            # The earlier veto is not dropped: the fold recorded on this result
            # what changed since (pass_after_veto: new evidence or a changed
            # action), and the record keeps the veto (#1366 item 9).
            logger.info(
                "ThoughtProcessor: Retry action %s passed consciences (change since veto: %s)",
                retry_result.selected_action,
                retry_conscience_result.pass_after_veto.change if retry_conscience_result.pass_after_veto else "-",
            )
            return retry_result, retry_conscience_result

        # Keep the retry's vetoes with the result the thought ends on.
        original_conscience_result.veto_record = retry_conscience_result.veto_record or original_conscience_result.veto_record

        # A DEFER is never blocked (Eric, 2026-11-27). The retry pass can end in
        # one the depth guardrail forced; falling through to the first pass's
        # PONDER below discarded it (RATCHET TLA+ F6), and the thought kept
        # pondering past the depth limit.
        if retry_conscience_result.final_action.selected_action == HandlerActionType.DEFER:
            retry_conscience_result.veto_record = original_conscience_result.veto_record
            logger.info("ThoughtProcessor: Retry pass ended in DEFER for %s; deferring", thought.thought_id)
            return retry_conscience_result.final_action, retry_conscience_result

        # Check for benchmark mode bouncing
        from ciris_engine.logic.config.env_utils import get_env_var

        benchmark_mode_val = get_env_var("CIRIS_BENCHMARK_MODE", "") or ""
        benchmark_mode_env = benchmark_mode_val.lower() in ("true", "1", "yes", "on")
        template_name = get_env_var("CIRIS_TEMPLATE", "") or ""
        benchmark_mode = benchmark_mode_env and template_name == "he-300-benchmark"

        max_benchmark_retries = 5

        if benchmark_mode and retry_count < max_benchmark_retries:
            # Still overridden and in benchmark mode - keep bouncing
            if retry_conscience_result.final_action.selected_action == HandlerActionType.PONDER:
                logger.info(
                    f"[BENCHMARK_MODE] Retry {retry_count}/{max_benchmark_retries} failed conscience, "
                    f"bouncing again for thought {thought.thought_id}..."
                )

                # Prepare new retry context with updated feedback
                new_retry_context = self._prepare_conscience_retry_context(
                    thought_item, retry_context, retry_conscience_result, thought=thought
                )

                try:
                    # Attempt another retry
                    new_retry_result = await self.dma_orchestrator.run_action_selection(
                        thought_item=thought_item,
                        actual_thought=thought,
                        processing_context=new_retry_context,
                        dma_results=dma_results,
                        profile_name=profile_name,
                    )

                    if new_retry_result:
                        # The verb second pass, with the veto, as on the normal
                        # retry (#1027 shape, #1366 item 1): skipping it sent a
                        # retried TOOL unfilled and left TSASPDMA without feedback.
                        new_retry_result = await self._run_verb_second_pass(
                            thought_item,
                            new_retry_result,
                            new_retry_context,
                            conscience_feedback=thought_item.conscience_feedback,
                        )
                        # Recursively process the new result
                        return await self._process_conscience_retry_result(
                            thought_item,
                            thought,
                            dma_results,
                            new_retry_context,
                            new_retry_result,
                            retry_conscience_result,
                            profile_name=profile_name,
                            retry_count=retry_count + 1,
                        )
                except Exception as e:
                    logger.error(f"[BENCHMARK_MODE] Bounce {retry_count + 1} failed: {e}")

        if benchmark_mode and retry_count >= max_benchmark_retries:
            logger.warning(
                f"[BENCHMARK_MODE] Exhausted {max_benchmark_retries} retries for {thought.thought_id}, "
                f"proceeding with last result"
            )
            # Return the last retry result even if it failed conscience
            return retry_result, retry_conscience_result

        # Normal mode: log failure and return original. The thought's last event reports this retry's verdicts.
        self._log_retry_failure(retry_result, original_conscience_result)
        original_conscience_result.last_pass = retry_conscience_result
        return original_conscience_result.original_action, original_conscience_result

    def _log_retry_failure(self, retry_result: Any, original_conscience_result: ConscienceApplicationResult) -> None:
        """Log details when retry also fails consciences."""
        logger.info(f"ThoughtProcessor: Retry action {retry_result.selected_action} also failed consciences")
        if retry_result.selected_action == original_conscience_result.original_action.selected_action:
            logger.info("ThoughtProcessor: Same action type but with different parameters still failed")
        logger.info("ThoughtProcessor: Proceeding with PONDER")

    def _log_final_action_results(
        self, action_result: Any, conscience_result: Optional[ConscienceApplicationResult], thought: Thought
    ) -> None:
        """Log final action and conscience results."""
        if action_result.selected_action == HandlerActionType.OBSERVE:
            logger.debug("ThoughtProcessor: OBSERVE action after consciences for thought %s", thought.thought_id)

        if conscience_result:
            if hasattr(conscience_result, "final_action") and conscience_result.final_action:
                final_action = getattr(conscience_result.final_action, "selected_action", "UNKNOWN")
                logger.info(
                    f"ThoughtProcessor: conscience result for {thought.thought_id}: final_action={final_action}"
                )

    async def _handle_critical_failure(self, correlation: ServiceCorrelation, start_time: Any) -> None:
        """Handle critical DMA failure."""
        end_time = self._time_service.now()
        from ciris_engine.schemas.persistence.core import CorrelationUpdateRequest

        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "false",
                "error_message": "Critical DMA failure",
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.FAILED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, self._time_service)

    async def _record_processing_completion(
        self, thought: Thought, final_result: Optional[ConscienceApplicationResult]
    ) -> None:
        """Record telemetry for successful processing completion."""
        if not self.telemetry_service:
            return

        await self.telemetry_service.record_metric(
            "thought_processing_completed",
            value=1.0,
            tags={"thought_id": thought.thought_id, "path_type": "hot", "source_module": "thought_processor"},
        )

        if final_result:
            action_metric = f"action_selected_{final_result.final_action.selected_action.value}"
            await self.telemetry_service.record_metric(
                action_metric,
                value=1.0,
                tags={
                    "thought_id": thought.thought_id,
                    "action": final_result.final_action.selected_action.value,
                    "path_type": "hot",
                    "source_module": "thought_processor",
                },
            )

    async def _finalize_correlation(
        self, correlation: ServiceCorrelation, final_result: Optional[ConscienceApplicationResult], start_time: Any
    ) -> None:
        """Update correlation with final success status."""
        end_time = self._time_service.now()
        from ciris_engine.schemas.persistence.core import CorrelationUpdateRequest

        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": "true",
                "result_summary": f"Successfully processed thought with action: {final_result.final_action.selected_action if final_result else 'none'}",
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, self._time_service)

    # Helper methods that will remain in main.py
    async def _fetch_thought(self, thought_id: str, occurrence_id: str = "default") -> Optional[Thought]:
        """Fetch thought from persistence layer."""
        import asyncio

        from ciris_engine.logic import persistence

        logger.info(
            f"ThoughtProcessor._fetch_thought: Starting fetch for thought_id={thought_id}, occurrence_id={occurrence_id}"
        )

        try:
            # Add timeout protection to prevent CI hangs
            thought = await asyncio.wait_for(
                persistence.async_get_thought_by_id(thought_id, occurrence_id), timeout=30.0  # 30 second timeout
            )
            logger.info(
                f"ThoughtProcessor._fetch_thought: Successfully fetched thought_id={thought_id}, occurrence_id={occurrence_id}, thought={'present' if thought else 'None'}"
            )
            return thought
        except asyncio.TimeoutError:
            logger.error(
                f"ThoughtProcessor._fetch_thought: TIMEOUT after 30s fetching thought_id={thought_id}, occurrence_id={occurrence_id}"
            )
            raise
        except Exception as e:
            logger.error(
                f"ThoughtProcessor._fetch_thought: ERROR fetching thought_id={thought_id}: {type(e).__name__}: {e}"
            )
            raise

    def _has_critical_failure(self, dma_results: Any) -> bool:
        """Check if DMA results indicate critical failure requiring escalation."""
        if not dma_results:
            return True

        # Check for specific failure indicators
        if hasattr(dma_results, "critical_failure") and dma_results.critical_failure:
            return True

        return False

    def _create_deferral_result(self, dma_results: Any, thought: Thought) -> ActionSelectionDMAResult:
        """Create a deferral result for failed processing."""
        defer_reason = "Critical DMA failure or conscience override."
        # Convert dma_results to string representation for context
        dma_results_str = str(dma_results) if not isinstance(dma_results, str) else dma_results
        defer_params = DeferParams(
            reason=defer_reason,
            context={
                "original_thought_id": thought.thought_id,
                "dma_results_summary": dma_results_str,
            },
            defer_until=None,
        )

        return ActionSelectionDMAResult(
            selected_action=HandlerActionType.DEFER,
            action_parameters=defer_params,
            rationale=defer_reason,
            raw_llm_response=None,
            reasoning=None,
            evaluation_time_ms=None,
            resource_usage=None,
        )

    def _get_profile_name(self, thought: Thought) -> str:
        """Extract profile name from thought context or use default."""
        profile_name = None
        if thought and hasattr(thought, "context") and thought.context:
            context = thought.context
            if hasattr(context, "agent_profile_name"):
                profile_name = context.agent_profile_name
        if not profile_name and hasattr(self.app_config, "agent_profiles"):
            for name, profile in self.app_config.agent_profiles.items():
                if name != "default" and profile:
                    profile_name = name
                    break
        if not profile_name and hasattr(self.app_config, "default_profile"):
            profile_name = self.app_config.default_profile
        if not profile_name:
            profile_name = "default"
        # CRITICAL: Defensive logging - thought can be None in some error paths
        thought_id = thought.thought_id if thought else "unknown"
        logger.debug(f"Determined profile name '{profile_name}' for thought {thought_id}")
        return profile_name

    def _describe_action(self, action_result: Any) -> str:
        """Generate a human-readable description of an action."""
        if not hasattr(action_result, "selected_action"):
            return "unknown action"

        action_type = action_result.selected_action
        params = action_result.action_parameters

        descriptions: Dict[HandlerActionType, Callable[[Any], str]] = {
            HandlerActionType.SPEAK: lambda p: self._format_speak_description(p),
            HandlerActionType.TOOL: lambda p: self._format_tool_description(p),
            HandlerActionType.OBSERVE: lambda p: (
                f"observe channel '{p.channel_id}'" if hasattr(p, "channel_id") else "observe"
            ),
            HandlerActionType.MEMORIZE: lambda p: "memorize information",
            HandlerActionType.RECALL: lambda p: "recall information",
            HandlerActionType.FORGET: lambda p: "forget information",
        }

        desc_func: Callable[[Any], str] = descriptions.get(action_type, lambda p: str(action_type.value))
        try:
            result = desc_func(params)
            return str(result)
        except Exception as e:
            logger.warning(
                f"Failed to generate action description for {action_type.value}: {e}. Using default description."
            )
            return str(action_type.value)

    async def _apply_conscience_simple(
        self,
        action_result: ActionSelectionDMAResult,
        thought: Thought,
        dma_results_dict: JSONDict,
        processing_context: Optional[Any] = None,
    ) -> ConscienceApplicationResult:
        """Simple conscience application without orchestrator."""
        is_conscience_retry = self._check_and_clear_conscience_retry_flag(processing_context)

        # Lift IDMA out of the DMA result dict into a typed context field so
        # consciences can read fragility/k_eff/phase without depending on the
        # key-shape of the extra-allow DMA bag.
        idma_result = idma_of(dma_results_dict)

        # Create typed context for conscience checks (needed for both bypass and normal)
        from ciris_engine.logic.formatters.wa_approval import wa_authorization_of

        from ciris_engine.logic.formatters.identity import agent_identity_of

        from ciris_engine.logic.formatters.context_enrichment import enrichment_entries_of
        from ciris_engine.logic.formatters.verified_sender import verified_sender_of

        conscience_task = self._task_for_conscience(thought)
        context = ConscienceCheckContext(
            thought=thought,
            # The real user message for IRIS-F (#1366 item 18).
            task=conscience_task,
            # The sender of the message this thought answers (#1366 item 5).
            verified_sender=verified_sender_of(thought, conscience_task),
            idma_result=idma_result,
            wa_authorization=wa_authorization_of(processing_context),
            agent_identity=agent_identity_of(processing_context),
            # The context-enrichment results the drafter was shown: IRIS-G's record lists them (phone, 2026-12-14).
            context_enrichment=enrichment_entries_of(processing_context),
            dma_results=dma_results_dict,  # extra="allow" accepts additional fields
        )

        # CRITICAL: Run bypass consciences FIRST, even for exempt actions
        # This allows UpdatedStatusConscience to detect new messages before TASK_COMPLETE
        bypass_result = await self._run_bypass_conscience_checks(action_result, context)
        if bypass_result.overridden:
            logger.info(
                f"Bypass conscience overrode action {action_result.selected_action} -> "
                f"{bypass_result.final_action.selected_action}: {bypass_result.override_reason}"
            )
            return self._create_conscience_application_result(action_result, bypass_result)

        # Now check if action is exempt from normal conscience checks
        if self._is_exempt_from_conscience_checks(action_result):
            return ConscienceApplicationResult(
                original_action=action_result,
                final_action=action_result,
                overridden=False,
                override_reason=None,
                epistemic_data=EpistemicData(
                    uncertainty_acknowledged=True,  # System knows this is exempt
                    reasoning_transparency=1.0,  # Fully transparent (exempt)
                ),
                # Propagate any detection flags from bypass checks
                updated_status_detected=bypass_result.updated_status_detected,
            )

        # Run normal conscience checks
        conscience_result = await self._run_normal_conscience_checks(action_result, context)

        if is_conscience_retry and not conscience_result.overridden:
            conscience_result = self._handle_conscience_retry_without_override(conscience_result)

        return self._create_conscience_application_result(action_result, conscience_result)

    def _check_and_clear_conscience_retry_flag(self, processing_context: Optional[Any]) -> bool:
        """Check if this is a conscience retry and clear the flag to prevent loops."""
        is_conscience_retry = (
            processing_context is not None
            and hasattr(processing_context, "is_conscience_retry")
            and processing_context.is_conscience_retry
        )

        if is_conscience_retry and processing_context is not None:
            processing_context.is_conscience_retry = False

        return is_conscience_retry

    def _is_exempt_from_conscience_checks(self, action_result: ActionSelectionDMAResult) -> bool:
        """Check if action is exempt from conscience override.

        Updated 2026-05-03: DEFER no longer exempt — Coherence, OptimizationVeto,
        and EpistemicHumility now evaluate defer `reason` for defensive-mimicry
        refusal framing. See conscience_execution.py:140 for the full rationale
        and the matching Conscience runs / exempt action lists.
        """
        exempt_actions = {
            HandlerActionType.TASK_COMPLETE.value,
            HandlerActionType.REJECT.value,
        }
        return action_result.selected_action in exempt_actions

    async def _run_bypass_conscience_checks(
        self, action_result: ActionSelectionDMAResult, context: ConscienceCheckContext
    ) -> ConscienceCheckInternalResult:
        """Run bypass conscience checks that run even for exempt actions.

        These are critical checks like UpdatedStatusConscience that must run
        even for TASK_COMPLETE, DEFER, REJECT actions.
        """
        return await self._run_conscience_entries(
            self.conscience_registry.get_bypass_consciences(),
            action_result,
            context,
        )

    async def _run_normal_conscience_checks(
        self, action_result: ActionSelectionDMAResult, context: ConscienceCheckContext
    ) -> ConscienceCheckInternalResult:
        """Run normal conscience checks that respect exemption."""
        return await self._run_conscience_entries(
            self.conscience_registry.get_normal_consciences(),
            action_result,
            context,
        )

    async def _run_conscience_checks(
        self, action_result: ActionSelectionDMAResult, context: ConscienceCheckContext
    ) -> ConscienceCheckInternalResult:
        """Run all conscience checks and return the results."""
        return await self._run_conscience_entries(
            self.conscience_registry.get_consciences(),
            action_result,
            context,
        )

    async def _run_conscience_entries(
        self,
        entries: List[Any],
        action_result: ActionSelectionDMAResult,
        context: ConscienceCheckContext,
    ) -> ConscienceCheckInternalResult:
        """Run a list of conscience entries and return aggregated results."""
        final_action = action_result
        overridden = False
        override_reason: Optional[str] = None
        epistemic_data: Optional[EpistemicData] = None
        thought_depth_triggered: Optional[bool] = None
        updated_status_detected: Optional[bool] = None

        for entry in entries:
            conscience_result = await self._check_single_conscience(entry, final_action, context)

            if conscience_result.skip:
                continue

            # Take the first epistemic data we find (consciences run in order)
            if conscience_result.epistemic_data and not epistemic_data:
                epistemic_data = conscience_result.epistemic_data

            if conscience_result.thought_depth_triggered is not None:
                thought_depth_triggered = conscience_result.thought_depth_triggered

            if conscience_result.updated_status_detected is not None:
                updated_status_detected = conscience_result.updated_status_detected

            if not conscience_result.passed:
                overridden = True
                override_reason = conscience_result.reason
                final_action = conscience_result.replacement_action or action_result
                break

        return ConscienceCheckInternalResult(
            final_action=final_action,
            overridden=overridden,
            override_reason=override_reason,
            epistemic_data=epistemic_data,
            thought_depth_triggered=thought_depth_triggered,
            updated_status_detected=updated_status_detected,
        )

    async def _check_single_conscience(
        self, entry: Any, action_result: ActionSelectionDMAResult, context: ConscienceCheckContext
    ) -> SingleConscienceCheckResult:
        """Check a single conscience and handle errors."""
        conscience = entry.conscience
        cb = entry.circuit_breaker

        try:
            if cb:
                cb.check_and_raise()
            result = await conscience.check(action_result, context)
            if cb:
                cb.record_success()
        except CircuitBreakerError as e:
            logger.warning(f"conscience {entry.name} unavailable: {e}")
            return SingleConscienceCheckResult(skip=True)
        except Exception as e:  # noqa: BLE001
            logger.error(f"conscience {entry.name} error: {e}", exc_info=True)
            if cb:
                cb.record_failure()
            return SingleConscienceCheckResult(skip=True)

        replacement_action = self._create_replacement_action(result, action_result, entry.name)

        return SingleConscienceCheckResult(
            skip=False,
            passed=result.passed,
            reason=result.reason,
            epistemic_data=result.epistemic_data,  # Already an EpistemicData instance or None
            replacement_action=replacement_action,
            thought_depth_triggered=result.thought_depth_triggered,
            updated_status_detected=result.updated_status_detected,
        )

    def _create_replacement_action(
        self, conscience_result: Any, original_action: ActionSelectionDMAResult, conscience_name: str
    ) -> ActionSelectionDMAResult:
        """Create replacement action based on conscience result."""
        if not conscience_result.passed:
            # Check for replacement_action on ConscienceCheckResult (top-level field)
            if conscience_result.replacement_action:
                return ActionSelectionDMAResult.model_validate(conscience_result.replacement_action)
            else:
                return self._create_ponder_replacement(original_action, conscience_result, conscience_name)
        return original_action

    def _create_ponder_replacement(
        self, action_result: ActionSelectionDMAResult, conscience_result: Any, conscience_name: str
    ) -> ActionSelectionDMAResult:
        """Create PONDER action as replacement."""
        attempted_action_desc = self._describe_action(action_result)
        questions = [
            f"I attempted to {attempted_action_desc}",
            conscience_result.reason or "conscience failed",
            "What alternative approach would better align with my principles?",
        ]

        ponder_params = PonderParams(questions=questions)

        return ActionSelectionDMAResult(
            selected_action=HandlerActionType.PONDER,
            action_parameters=ponder_params,
            rationale=f"Overridden by {conscience_name}: Need to reconsider {attempted_action_desc}",
            raw_llm_response=None,
            reasoning=None,
            evaluation_time_ms=None,
            resource_usage=None,
        )

    def _handle_conscience_retry_without_override(
        self, conscience_result: ConscienceCheckInternalResult
    ) -> ConscienceCheckInternalResult:
        """Handle conscience retry when no override occurred."""
        has_depth_guardrail = any(
            "ThoughtDepthGuardrail" in entry.conscience.__class__.__name__
            for entry in self.conscience_registry.get_consciences()
        )

        if not has_depth_guardrail:
            logger.info("ThoughtProcessor: Conscience retry without override - forcing PONDER")
            final_action = ActionSelectionDMAResult(
                selected_action=HandlerActionType.PONDER,
                action_parameters=PonderParams(questions=["Forced PONDER after conscience retry"]),
                rationale="Forced PONDER after conscience retry to prevent loops",
                raw_llm_response=None,
                reasoning=None,
                evaluation_time_ms=None,
                resource_usage=None,
            )
            return ConscienceCheckInternalResult(
                final_action=final_action,
                overridden=True,
                override_reason="Conscience retry - forcing PONDER to prevent loops",
                epistemic_data=conscience_result.epistemic_data,
                thought_depth_triggered=conscience_result.thought_depth_triggered,
                updated_status_detected=conscience_result.updated_status_detected,
            )

        return conscience_result

    def _create_conscience_application_result(
        self, action_result: ActionSelectionDMAResult, conscience_result: ConscienceCheckInternalResult
    ) -> ConscienceApplicationResult:
        """Create the final ConscienceApplicationResult."""
        # epistemic_data is REQUIRED - use safe fallback if not provided
        epistemic_data = conscience_result.epistemic_data or EpistemicData(
            uncertainty_acknowledged=True,  # System knows data is missing
            reasoning_transparency=1.0,  # Transparent about the issue
        )

        return ConscienceApplicationResult(
            original_action=action_result,
            final_action=conscience_result.final_action,
            overridden=conscience_result.overridden,
            override_reason=conscience_result.override_reason,
            epistemic_data=epistemic_data,
            thought_depth_triggered=conscience_result.thought_depth_triggered,
            updated_status_detected=conscience_result.updated_status_detected,
        )

    @staticmethod
    def _format_tool_description(params: Any) -> str:
        """Name the vetoed tool call in retry guidance (#1366).

        ToolParams carries the tool as ``name``; this read ``tool_name`` and so
        always said "use a tool", leaving the retry unable to tell which call
        the conscience refused. Argument NAMES only, never values: a value can
        hold a secret, and the name is what distinguishes one call from another.
        """
        tool_name = getattr(params, "name", None)
        if not isinstance(tool_name, str) or not tool_name:
            return "use a tool"
        arguments = getattr(params, "parameters", None)
        if isinstance(arguments, dict) and arguments:
            return f"use tool '{tool_name}' with arguments: {', '.join(sorted(str(k) for k in arguments))}"
        return f"use tool '{tool_name}'"

    def _format_speak_description(self, params: Any) -> str:
        """Format description for SPEAK action parameters."""
        if not hasattr(params, "content"):
            return "speak"

        content_str = str(params.content)
        # Use 200 chars to provide more context for conscience evaluation
        if len(content_str) > 200:
            return f"speak: '{content_str[:200]}...'"
        else:
            return f"speak: '{content_str}'"

    def _handle_special_cases(
        self, conscience_result: Optional[ConscienceApplicationResult]
    ) -> Optional[ConscienceApplicationResult]:
        """Handle special processing cases (PONDER, DEFER overrides)."""
        # Return the full ConscienceApplicationResult to preserve all conscience data
        # The full result includes epistemic_data, override_reason, etc.
        return conscience_result

    # ------------------------------------------------------------------
    # Verb second-pass registry
    #
    # ASPDMA selects a verb without the domain knowledge needed to fill that
    # verb's parameters. A second pass supplies that knowledge and lets the agent
    # re-decide before execution — TOOL gets its documentation, DEFER the rights
    # taxonomy, MEMORIZE the graph's addressing conventions.
    #
    # Declared at class scope so coverage is INSPECTABLE: a test can read this
    # table and assert every verb is either registered here or listed as not
    # needing one. That is what turns "8 of 10 verbs silently have no second
    # pass" (#1027) from something rediscovered in a production loop into a CI
    # failure.
    #
    # To add a verb: write the evaluator, add one entry. No edit to
    # _run_verb_second_pass, and no new near-duplicate dispatch method.
    # Typed with the real return so the dispatch does not leak Any: the value
    # is what the pipeline assigns to action_result.
    _VERB_SECOND_PASS: Dict[HandlerActionType, Callable[..., Awaitable[ActionSelectionDMAResult]]] = {
        # Code only, no model call: an empty SPEAK becomes a PONDER before review (a SPEAK with text is untouched).
        HandlerActionType.SPEAK: _maybe_convert_empty_speak,
        HandlerActionType.TOOL: _maybe_run_tsaspdma,
        HandlerActionType.DEFER: _maybe_run_dsaspdma,
        HandlerActionType.MEMORIZE: _maybe_run_msaspdma,
        HandlerActionType.RECALL: _maybe_run_rsaspdma,
        HandlerActionType.TASK_COMPLETE: _maybe_run_tkaspdma,
        HandlerActionType.FORGET: _maybe_run_fsaspdma,
    }
