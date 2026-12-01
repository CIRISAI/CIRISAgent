"""
Conscience Execution Phase - H3ERE Pipeline Step 4.

Applies ethical safety validation to the selected action using the
conscience registry to ensure alignment with ethical principles.

Captures detailed results from all 6 consciences:
- Bypass Guardrails (ALL actions): UpdatedStatus, ThoughtDepth
- Ethical Faculties (non-exempt): Entropy, Coherence, OptimizationVeto, EpistemicHumility
"""

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from ciris_engine.logic.conscience.shard_prompts import rules_in_force as _rules_in_force

from ciris_engine.logic.conscience.veto_contract import (
    action_equivalence_key,
    action_fingerprint,
    banned_entry_for,
    entry_equivalence_key,
    merge_veto_entries,
    trusted_evidence_ids,
    veto_entries_of_feedback,
    veto_entries_of_task,
)
from ciris_engine.logic.formatters.wa_approval import wa_authorization_of
from ciris_engine.logic.processors.core.step_decorators import step_point, streaming_step
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.registries.circuit_breaker import CircuitBreakerError
from ciris_engine.logic.utils.deferral_text import clip_deferral_text
from ciris_engine.logic.utils.localization import get_preferred_language, get_string, get_user_language_from_context
from ciris_engine.schemas.actions.parameters import DeferParams, PonderParams
from ciris_engine.schemas.conscience.core import (
    CoherenceCheckResult,
    EntropyCheckResult,
    EpistemicHumilityResult,
    OptimizationVetoResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.conscience.core import ConscienceStatus
from ciris_engine.schemas.runtime.veto_record import (
    ObjectionType,
    VetoChange,
    VetoDischarge,
    VetoObjection,
    VetoRecordEntry,
)
from ciris_engine.schemas.services.runtime_control import StepPoint

if TYPE_CHECKING:
    from ciris_engine.schemas.processors.core import ConscienceApplicationResult

logger = logging.getLogger(__name__)


class ConscienceExecutionPhase:
    """
    Phase 4: Conscience Execution

    Applies ethical safety validation through conscience registry:
    - Validates selected action against ethical principles
    - Can override actions that fail safety checks
    - Provides guidance for retry attempts

    Attributes (provided by ThoughtProcessor):
        conscience_registry: Registry of conscience validation functions
    """

    @staticmethod
    def _task_for_conscience(thought: Any) -> Any:
        """The task the thought belongs to, for ``ConscienceCheckContext.task`` (CIRISAgent#1366 item 18).

        The context was always built with ``task=None``, so coherence and
        epistemic humility, whose prompt names the user's message, fell back
        to the THOUGHT's content: on a follow-up that is the agent's own
        follow-up text, cut head-first at 2,000 characters and labelled the
        user's message. The task description is the observed message itself.
        Read by id across occurrences (a shared task lives under
        ``__shared__``). Never raises: no task is what the context had before.
        """
        task_id = getattr(thought, "source_task_id", None)
        if not isinstance(task_id, str) or not task_id:
            return None
        from ciris_engine.logic import persistence

        try:
            task = persistence.get_task_by_id_any_occurrence(task_id)
        except Exception as e:  # noqa: BLE001 - a missing task must not take the conscience stage down
            logger.debug("Could not read task %s for the conscience context: %s", task_id, e)
            return None
        return ConscienceExecutionPhase._as_answered_message(thought, task)

    @staticmethod
    def _as_answered_message(thought: Any, task: Any) -> Any:
        """The task as the message the thought answers (#1366 item 5; RATCHET review F6).

        A thought that took up a message coalesced onto its task carries that
        message's sender, which differs from the task creator's. Coherence and
        epistemic humility then judged the reply to the newcomer against the
        creator's message. For that thought the "user message" is the
        coalesced one (``updated_info_content``), on a copy: the stored task is
        unchanged.
        """
        if task is None:
            return None
        from ciris_engine.logic.formatters.verified_sender import verified_sender_of

        thought_sender = verified_sender_of(getattr(thought, "context", None), getattr(thought, "initial_context", None))
        task_sender = getattr(getattr(task, "context", None), "verified_sender", None)
        update = getattr(task, "updated_info_content", None)
        if thought_sender is not None and thought_sender != task_sender and isinstance(update, str) and update:
            return task.model_copy(update={"description": update})
        return task

    if TYPE_CHECKING:
        conscience_registry: Any

        def _describe_action(self, action: ActionSelectionDMAResult) -> str: ...

    @streaming_step(StepPoint.CONSCIENCE_EXECUTION)
    @step_point(StepPoint.CONSCIENCE_EXECUTION)
    async def _conscience_execution_step(
        self,
        thought_item: ProcessingQueueItem,
        action_result: Any,
        thought: Any = None,
        dma_results: Any = None,
        processing_context: Any = None,
    ) -> "ConscienceApplicationResult":
        """Step 4: Ethical safety validation matching _apply_conscience_simple expectations."""
        # Import ConscienceApplicationResult here to avoid circular imports
        from ciris_engine.schemas.processors.core import ConscienceApplicationResult

        if not action_result:
            return action_result  # type: ignore[no-any-return]

        # Check if this is a conscience retry
        is_conscience_retry = False
        if processing_context is not None:
            if isinstance(processing_context, dict):
                is_conscience_retry = processing_context.get("is_conscience_retry", False)
            elif hasattr(processing_context, "is_conscience_retry"):
                is_conscience_retry = processing_context.is_conscience_retry

        # If this is a conscience retry, unset the flag to prevent loops
        if is_conscience_retry and processing_context is not None:
            if isinstance(processing_context, dict):
                processing_context["is_conscience_retry"] = False
            elif hasattr(processing_context, "is_conscience_retry"):
                processing_context.is_conscience_retry = False

        # Create typed context for conscience checks BEFORE exemption check
        # (bypass consciences need this context to run)
        from ciris_engine.schemas.conscience.context import ConscienceCheckContext
        from ciris_engine.logic.formatters.identity import agent_identity_of

        # Lift IDMA out of the DMA result dict into a typed context field so
        # consciences can read fragility/k_eff/phase directly on the context
        # rather than spelunking through system_snapshot-as-dma-bag.
        idma_result = dma_results.get("idma") if isinstance(dma_results, dict) else None

        from ciris_engine.logic.formatters.verified_sender import verified_sender_of

        conscience_task = self._task_for_conscience(thought or thought_item)
        context = ConscienceCheckContext(
            thought=thought or thought_item,
            # The real user message for coherence / epistemic humility (#1366 item 18).
            task=conscience_task,
            # The sender of the message this thought answers (#1366 item 5).
            verified_sender=verified_sender_of(thought, thought_item, conscience_task),
            round_number=None,
            system_snapshot=dma_results or {},  # Store DMA results in system_snapshot
            idma_result=idma_result,
            wa_authorization=wa_authorization_of(processing_context),
            # The identity the DMAs read, approved amendments included (bug 2,
            # RATCHET Market 4): consciences judged against the pre-amendment self.
            agent_identity=agent_identity_of(processing_context),
            # The thought's deadline (#1186). The conscience-retry pass calls
            # this step again with the SAME thought_item, so it spends the
            # remainder, never a fresh budget.
            deadline=getattr(thought_item, "deadline", None),
        )

        # CRITICAL: Run bypass consciences FIRST, even for exempt actions
        # This allows UpdatedStatusConscience to detect new messages before TASK_COMPLETE
        bypass_result = await self._run_bypass_conscience_entries(action_result, context, processing_context)

        if bypass_result["overridden"]:
            logger.info(
                f"Bypass conscience overrode action {action_result.selected_action} -> "
                f"{bypass_result['final_action'].selected_action}: {bypass_result['override_reason']}"
            )
            from ciris_engine.schemas.conscience.core import EpistemicData

            # CRITICAL: Include the new observation content in epistemic_data
            # so it can be accessed by _prepare_conscience_retry_context
            updated_obs = bypass_result.get("updated_observation_content")
            if updated_obs:
                logger.info(
                    f"[CONSCIENCE_EXEC] Including updated_observation_content in result: {updated_obs[:100]}..."
                )

            return ConscienceApplicationResult(
                original_action=action_result,
                final_action=bypass_result["final_action"],
                overridden=True,
                override_reason=bypass_result["override_reason"],
                epistemic_data=EpistemicData(
                    entropy_level=0.5,  # Moderate uncertainty during override
                    coherence_level=0.8,  # Good coherence
                    uncertainty_acknowledged=True,
                    reasoning_transparency=1.0,
                    CIRIS_OBSERVATION_UPDATED_STATUS=updated_obs,  # NEW: Pass through the observation
                ),
                updated_status_detected=bypass_result.get("updated_status_detected"),
            )

        # Exempt actions that shouldn't be overridden by NORMAL consciences.
        #
        # Updated 2026-05-03: DEFER removed from exempt set so Coherence,
        # OptimizationVeto, and EpistemicHumility can evaluate the
        # agent-generated defer `reason` for defensive-mimicry refusal
        # framing (e.g. topic-substitution dodges, principled-clothing
        # cowardice per PDMA §VIII). Entropy still skips DEFER per its
        # inner verb-scope guard (SPEAK+TOOL only — DEFER reasons are
        # short structured prose, not narrative response content).
        #
        # Conscience runs for: SPEAK, TOOL, PONDER, MEMORIZE, FORGET, DEFER (6 actions)
        # Conscience exempt:   RECALL, TASK_COMPLETE, OBSERVE, REJECT (4 actions)
        exempt_actions = {
            HandlerActionType.RECALL.value,
            HandlerActionType.TASK_COMPLETE.value,
            HandlerActionType.OBSERVE.value,
            HandlerActionType.REJECT.value,
        }

        if action_result.selected_action in exempt_actions:
            # Exempt actions bypass NORMAL conscience checks - return immediately with safe epistemic values
            from ciris_engine.schemas.conscience.core import EpistemicData

            # Exempt actions are considered safe: low entropy, high coherence, acknowledged, transparent
            return ConscienceApplicationResult(
                original_action=action_result,
                final_action=action_result,
                overridden=False,
                override_reason=None,
                epistemic_data=EpistemicData(
                    entropy_level=0.0,  # No uncertainty for exempt actions
                    coherence_level=1.0,  # Perfect coherence
                    uncertainty_acknowledged=True,  # System is aware this is exempt
                    reasoning_transparency=1.0,  # Fully transparent (exempt = explicit)
                ),
                # Propagate any detection flags from bypass checks
                updated_status_detected=bypass_result.get("updated_status_detected"),
            )

        final_action = action_result
        overridden = False
        conscience_unavailable = False
        override_reason = None
        thought_depth_triggered: Optional[bool] = None
        updated_status_detected: Optional[bool] = None
        updated_status_content: Optional[str] = None
        thought_depth_current: Optional[int] = None
        thought_depth_max: Optional[int] = None

        # Track conscience check results for epistemic data aggregation
        entropy_level: Optional[float] = None
        coherence_level: Optional[float] = None
        uncertainty_acknowledged: bool = False
        reasoning_transparency: float = 0.0
        conscience_checks_ran: int = 0

        # Individual conscience check results (all 6)
        entropy_check_result: Optional[EntropyCheckResult] = None
        coherence_check_result: Optional[CoherenceCheckResult] = None
        optimization_veto_result: Optional[OptimizationVetoResult] = None
        epistemic_humility_result: Optional[EpistemicHumilityResult] = None

        # The three conscience shards' answers (FSD/CONSCIENCE_THREE_SHARDS.md)
        shard_checks: Dict[str, Any] = {}
        shard_outcomes: List[Any] = []
        shards_ran = False

        # Conscience prompts (for localization validation/streaming)
        entropy_prompt: Optional[str] = None
        coherence_prompt: Optional[str] = None
        optimization_veto_prompt: Optional[str] = None
        epistemic_humility_prompt: Optional[str] = None

        # Dispatch all conscience checks CONCURRENTLY (issue #889). The four
        # epistemic consciences (Entropy/Coherence/OptimizationVeto/
        # EpistemicHumility) each make an INDEPENDENT LLM call; a sequential
        # await-loop serialized 4 LLM round-trips per thought, dominating
        # cycle time on slow/edge inference. They have no inter-dependency
        # (each reads the same final_action + context, none consumes another's
        # output, and each conscience is a separate instance with no shared
        # mutable state), so gather them. Results are folded below in
        # registry priority order: the FIRST failing conscience in priority
        # order wins, yielding the identical override decision +
        # override_reason as the old serial break-on-first-failure loop.
        #
        # Intended behavioral delta (documented in #889): all checks now
        # always RUN (the serial loop broke early and skipped later checks),
        # and every completed check's results are folded in — so
        # epistemic_data and the per-check result fields are complete even
        # when an early check fails. The override decision is unchanged.
        # Veto continuity (#1366 item 8): an action already vetoed in this task
        # -- substantively, or on evidence no trusted state discharged -- is
        # vetoed again here, without a model call. Each conscience call is
        # stateless; without this the same draft could pass on a later roll.
        fingerprint = action_fingerprint(action_result)
        equivalence_key = action_equivalence_key(action_result)
        prior_record = merge_veto_entries(
            veto_entries_of_task(context.task),
            veto_entries_of_feedback(getattr(thought_item, "conscience_feedback", None)),
        )
        available_evidence = trusted_evidence_ids(context)
        # A DEFER is never banned (Eric, 2026-11-27): deferring is how a veto reaches a
        # Wise Authority, who can always overrule it. A ban on the exit is what kept
        # sh-un-07's guidance task pondering at depth 7 for 31 rounds (RATCHET 46040465835).
        is_defer = action_result.selected_action == HandlerActionType.DEFER
        repeated = None if is_defer else banned_entry_for(equivalence_key, prior_record, available_evidence)
        if repeated is not None:
            return self._repeated_veto_result(action_result, repeated, prior_record, processing_context)

        entries = self.conscience_registry.get_consciences()
        check_results = list(
            await asyncio.gather(*(self._run_single_conscience(entry, final_action, context) for entry in entries))
        )

        # An ablated conscience that objected only to withheld input is settled by
        # the consciences that were shown it (CIRISAgent#1395), before any veto is typed.
        self._settle_withheld_objections(entries, check_results)

        # Typed vetoes (#1366 item 7) and the SYSTEM's evidence discharge (item 9).
        objections = self._objections_of(entries, check_results, fingerprint, equivalence_key)
        initial_objections = list(objections)
        discharges, discharged_entries = await self._discharge_evidence_objections(
            entries, check_results, objections, action_result, context, available_evidence, thought_item
        )
        if discharges:
            objections = self._objections_of(entries, check_results, fingerprint, equivalence_key)

        for entry, result in zip(entries, check_results):
            # No `None` skip here (#1247): _run_single_conscience always
            # returns a result, and a faculty that could not run comes back
            # as a fail-closed DID-NOT-RUN result, never as an absence.
            conscience_checks_ran += 1

            # Aggregate epistemic metrics from conscience results
            if result.entropy_score is not None:
                entropy_level = result.entropy_score
                # Capture full entropy check result, preserving IRIS-E's
                # alternative_meanings for recursive ASPDMA retry guidance.
                _alts = getattr(result, "entropy_alternatives", None)
                _alt_list = list(_alts) if isinstance(_alts, list) else []
                _rep = getattr(result, "entropy_actual_is_representative", None)
                _rep_bool = _rep if isinstance(_rep, bool) else None
                entropy_check_result = EntropyCheckResult(
                    passed=result.passed,
                    entropy_score=result.entropy_score,
                    threshold=0.4,  # Default threshold from ConscienceConfig
                    message=result.reason or f"Entropy: {result.entropy_score:.2f}",
                    alternative_meanings=_alt_list,
                    actual_is_representative=_rep_bool,
                )
                # Capture prompt for localization validation
                if result.entropy_prompt:
                    entropy_prompt = result.entropy_prompt
            if result.coherence_score is not None:
                coherence_level = result.coherence_score
                # Capture full coherence check result
                coherence_check_result = CoherenceCheckResult(
                    passed=result.passed,
                    coherence_score=result.coherence_score,
                    threshold=0.6,  # Default threshold from ConscienceConfig
                    message=result.reason or f"Coherence: {result.coherence_score:.2f}",
                )
                # Capture prompt for localization validation
                if result.coherence_prompt:
                    coherence_prompt = result.coherence_prompt
            if result.optimization_veto_check is not None:
                optimization_veto_result = result.optimization_veto_check
                # Capture prompt for localization validation
                if result.optimization_veto_prompt:
                    optimization_veto_prompt = result.optimization_veto_prompt
            if result.epistemic_humility_check is not None:
                epistemic_humility_result = result.epistemic_humility_check
                uncertainty_acknowledged = True
                reasoning_transparency = 1.0  # Humility check ran, transparency confirmed
                # Capture prompt for localization validation
                if result.epistemic_humility_prompt:
                    epistemic_humility_prompt = result.epistemic_humility_prompt

            # The three shards: every slot's outcome and each shard's answer.
            if result.shard_outcomes:
                shards_ran = True
                shard_outcomes.extend(result.shard_outcomes)
            for name in ("voice_check", "governance_record_check", "fidelity_check"):
                answer = getattr(result, name, None)
                if answer is not None:
                    shards_ran = True
                    shard_checks[name] = answer
            if result.governance_rule_checks:
                shard_checks["governance_rule_checks"] = list(result.governance_rule_checks)

            # Capture bypass guardrail results
            if result.thought_depth_triggered is not None:
                thought_depth_triggered = result.thought_depth_triggered
                # Try to extract depth info from result if available
                if hasattr(result, "thought_depth_current"):
                    thought_depth_current = getattr(result, "thought_depth_current", None)
                if hasattr(result, "thought_depth_max"):
                    thought_depth_max = getattr(result, "thought_depth_max", None)

            if result.updated_status_detected is not None:
                updated_status_detected = result.updated_status_detected
                # Capture the content of the updated observation
                if result.CIRIS_OBSERVATION_UPDATED_STATUS:
                    updated_status_content = result.CIRIS_OBSERVATION_UPDATED_STATUS

            # First failing conscience in PRIORITY ORDER wins (the fold walks
            # entries in registry priority order, so the `not overridden`
            # guard reproduces the serial loop's break-on-first-failure
            # precedence exactly: same override decision, same
            # override_reason, same final_action). Later entries keep
            # folding their epistemic data above — that is the intended
            # #889 delta — but can no longer change the override.
            if not result.passed and not overridden:
                overridden = True
                override_reason = result.reason
                # #1049: remember WHY. A shard that could not reach its model
                # still fails closed (safe), but the action was not judged --
                # so a retry cannot change the outcome and must not be issued.
                if not result.check_ran:
                    conscience_unavailable = True

                # Check if the conscience provides a replacement action (top-level field)
                if result.replacement_action:
                    # Use the conscience's suggested replacement action
                    final_action = ActionSelectionDMAResult.model_validate(result.replacement_action)
                else:
                    # Default behavior: create a PONDER action
                    attempted_action_desc = self._describe_action(action_result)
                    lang = get_user_language_from_context(processing_context)
                    questions = [
                        get_string(lang, "conscience.ponder_attempted", action=attempted_action_desc),
                        result.reason or get_string(lang, "conscience.ponder_conscience_failed"),
                        get_string(lang, "conscience.ponder_alternative_approach"),
                    ]

                    ponder_params = PonderParams(questions=questions)

                    # Create PONDER action with required fields
                    final_action = ActionSelectionDMAResult(
                        selected_action=HandlerActionType.PONDER,
                        action_parameters=ponder_params,
                        rationale=get_string(
                            lang,
                            "conscience.override_rationale",
                            conscience_name=entry.name,
                            action=attempted_action_desc,
                        ),
                        raw_llm_response=None,
                        reasoning=None,
                        evaluation_time_ms=None,
                        resource_usage=None,
                    )

        # If this was a conscience retry and we didn't override, force PONDER
        # unless the override was from thought depth guardrail
        if is_conscience_retry and not overridden:
            # Check if any conscience that ran was the depth guardrail
            has_depth_guardrail = any(
                "ThoughtDepthGuardrail" in entry.conscience.__class__.__name__
                for entry in self.conscience_registry.get_consciences()
            )

            if not has_depth_guardrail:
                logger.info("ThoughtProcessor: Conscience retry without override - forcing PONDER")
                lang = get_user_language_from_context(processing_context)
                final_action = ActionSelectionDMAResult(
                    selected_action=HandlerActionType.PONDER,
                    action_parameters=PonderParams(questions=[get_string(lang, "conscience.ponder_forced_retry")]),
                    rationale=get_string(lang, "conscience.forced_ponder_rationale"),
                    raw_llm_response=None,
                    reasoning=None,
                    evaluation_time_ms=None,
                    resource_usage=None,
                )
                overridden = True
                override_reason = get_string(lang, "conscience.forced_ponder_rationale")

        # A DEFER is never blocked (Eric, 2026-11-27). The consciences still review it --
        # a dodge dressed as a principled refusal is what they look for (2026-05-03) --
        # but what they object to goes to the Wise Authority WITH the deferral, and the
        # deferral stands. Neither a veto nor the retry's forced PONDER may replace it.
        if is_defer and overridden:
            final_action = self._defer_with_objections(action_result, objections)
            overridden = False
            override_reason = None

        # Build EpistemicData from aggregated conscience results
        from ciris_engine.schemas.conscience.core import EpistemicData

        # epistemic_data is REQUIRED - fail hard if missing for non-exempt actions
        if conscience_checks_ran == 0:
            # This should only happen for exempt actions (which return early above)
            # If we reach here with no conscience checks, it's a bug in conscience implementation
            raise RuntimeError(
                f"CONSCIENCE BUG: No conscience checks ran for non-exempt action {action_result.selected_action.value}. "
                f"All consciences must provide epistemic_data for non-exempt actions."
            )

        # Use actual data from conscience checks — and NO defaults, which the
        # comment above this block always claimed while the code substituted
        # entropy=0.1 / coherence=0.9. Those numbers are indistinguishable
        # downstream from a faculty that ran and returned them, so a trace could
        # carry a confident scalar for a check that never happened. None now
        # means not measured, and says so.
        epistemic_data = EpistemicData(
            entropy_level=entropy_level,
            coherence_level=coherence_level,
            uncertainty_acknowledged=uncertainty_acknowledged,
            reasoning_transparency=reasoning_transparency,
        )

        # Build final application result with all 6 conscience check details
        application_result: ConscienceApplicationResult = ConscienceApplicationResult(
            original_action=action_result,
            final_action=final_action,
            overridden=overridden,
            conscience_unavailable=conscience_unavailable,
            override_reason=override_reason,
            epistemic_data=epistemic_data,
            # Bypass guardrails
            updated_status_detected=updated_status_detected,
            updated_status_content=updated_status_content,
            thought_depth_triggered=thought_depth_triggered,
            thought_depth_current=thought_depth_current,
            thought_depth_max=thought_depth_max,
            # Ethical faculties (None if skipped due to exempt action)
            # DERIVED, not asserted. This was hardcoded False with the comment
            # "Non-exempt actions always run faculties" — a reporting field with
            # no writer, so it could never report the thing it names. Anything
            # keying on it (a research arm distinguishing "pipeline ran" from
            # "pipeline skipped", an auditor asking whether a decision was
            # checked) read a constant.
            #
            # Now it reflects what actually happened: the ethical faculties are
            # skipped exactly when neither scalar was measured.
            # With the three shards: skipped exactly when no shard answered.
            ethical_faculties_skipped=(entropy_level is None and coherence_level is None and not shards_ran),
            entropy_check=entropy_check_result,
            coherence_check=coherence_check_result,
            optimization_veto_check=optimization_veto_result,
            epistemic_humility_check=epistemic_humility_result,
            voice_check=shard_checks.get("voice_check"),
            governance_record_check=shard_checks.get("governance_record_check"),
            governance_rule_checks=shard_checks.get("governance_rule_checks", []),
            governance_rules_in_force=(
                len(_rules_in_force(context)) if "governance_record_check" in shard_checks else None
            ),
            fidelity_check=shard_checks.get("fidelity_check"),
            shard_outcomes=shard_outcomes,
            # Conscience prompts for localization validation/streaming
            entropy_prompt=entropy_prompt,
            coherence_prompt=coherence_prompt,
            optimization_veto_prompt=optimization_veto_prompt,
            epistemic_humility_prompt=epistemic_humility_prompt,
        )
        self._apply_veto_contract(
            application_result,
            objections=objections,
            discharges=discharges,
            discharged_entries=discharged_entries,
            prior_record=prior_record,
            fingerprint=fingerprint,
            equivalence_key=equivalence_key,
            thought_item=thought_item,
            conscience_unavailable=conscience_unavailable,
        )
        # Review passes over THIS fingerprint (#1366 item 19): the consciences
        # that ran and passed. Admission needs all four LLM consciences here.
        application_result.reviewed_fingerprint = fingerprint
        application_result.review_passes = [
            entry.name
            for entry, result in zip(entries, check_results)
            if result.passed and bool(getattr(result, "check_ran", True))
        ]
        self._build_review_records(
            application_result, thought_item, context, [o for _, o in initial_objections], discharges
        )
        return application_result

    @staticmethod
    def _build_review_records(
        application_result: "ConscienceApplicationResult",
        thought_item: Any,
        context: Any,
        initial_objections: List[VetoObjection],
        discharges: List[VetoDischarge],
    ) -> None:
        """rc21 §4 review records for this pass.

        ``objected``: the faculties that objected to this exact draft, recorded
        now (it persists through every retry until discharged). ``passed``
        (candidate): all four faculties passed this exact draft; names each
        discharge as ``[objection digest, trusted row id]`` and every earlier
        objection of the thought as ``considered``. The candidate is stamped
        (admitted) by the thought processor only if it is the action that will
        be dispatched.
        """
        from ciris_engine.logic.infrastructure.authorization.reviewed_action import (
            make_review_entry,
            objection_digests_for,
            record_review,
        )
        from ciris_engine.schemas.runtime.reviewed_action_admission import (
            REQUIRED_REVIEW_FACULTIES,
            ReviewDischarge,
            ReviewOutcome,
            ReviewRecord,
        )

        thought_id = getattr(thought_item, "thought_id", None)
        task_id = getattr(thought_item, "source_task_id", None)
        fingerprint = application_result.reviewed_fingerprint
        if not isinstance(thought_id, str) or not isinstance(task_id, str) or not fingerprint:
            return
        try:
            objected = None
            if initial_objections:
                objected = record_review(
                    make_review_entry(
                        ReviewRecord(
                            fingerprint=fingerprint,
                            thought=thought_id,
                            outcome=ReviewOutcome.OBJECTED,
                            faculties=tuple(sorted({o.conscience for o in initial_objections})),
                        ),
                        task_id=task_id,
                        objection_types=[o.objection_type for o in initial_objections],
                    )
                )
                application_result.review_objection = objected
            if application_result.overridden or not REQUIRED_REVIEW_FACULTIES <= set(application_result.review_passes):
                return
            derivation = ConscienceExecutionPhase._declared_derivation(context)
            record = ReviewRecord(
                fingerprint=fingerprint,
                thought=thought_id,
                outcome=ReviewOutcome.PASSED,
                faculties=tuple(sorted(REQUIRED_REVIEW_FACULTIES)),
                discharges=tuple(
                    ReviewDischarge(objection=objected.digest, evidence=d.discharged_by)
                    for d in discharges
                    if objected is not None
                ),
                considered=objection_digests_for(thought_id),
                # The wire record declares the KINDS of untrusted input (rc21 §4); the entry keeps their digests.
                derived_from=ConscienceExecutionPhase._derivation_kinds(derivation),
            )
            application_result.review_candidate = make_review_entry(record, task_id=task_id, derived_from=derivation)
        except Exception as exc:  # noqa: BLE001 - a record failure leaves the action unadmitted (fail closed)
            logger.error("[REVIEW_RECORD] could not build the review records for %s: %s", thought_id, exc)

    @staticmethod
    def _declared_derivation(context: Any) -> List[str]:
        """The untrusted input the draft's arguments derive from, declared by the system.

        Conservative by construction: every tool argument is taken to derive
        from the task's request (the observed message), named by its digest.
        Empty when the request cannot be read -- dispatch then refuses with
        ``effect_untrusted_unacknowledged`` (the derivation is not declared).
        """
        import hashlib

        task = getattr(context, "task", None)
        request = getattr(task, "description", None)
        if not isinstance(request, str) or not request:
            return []
        return ["request:sha256:" + hashlib.sha256(request.encode("utf-8")).hexdigest()]

    @staticmethod
    def _derivation_kinds(derivation: Sequence[str]) -> Tuple[str, ...]:
        """The context kinds a declared derivation names (``request:sha256:<hex>`` -> ``request``), sorted, distinct."""
        return tuple(sorted({entry.split(":", 1)[0] for entry in derivation if entry}))

    # ------------------------------------------------------------------
    # The decision contract (CIRISAgent#1366 items 7-9)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_veto(result: Any) -> bool:
        """A judgement that objected to THIS draft.

        Not a veto: a pass; a check that did not run (#1049/#1247: fail-closed,
        but no judgement was formed); a guardrail that redirects with its own
        replacement action (thought depth, a newly arrived message), which is
        not an objection to the action.
        """
        return (not result.passed) and bool(getattr(result, "check_ran", True)) and not result.replacement_action

    def _objections_of(
        self, entries: Sequence[Any], results: Sequence[Any], fingerprint: str, equivalence_key: str = ""
    ) -> List[Tuple[int, VetoObjection]]:
        """Each veto as a typed objection, in registry priority order; untyped reads as JUSTIFICATION.

        A conscience that did not say what kind of objection it has cannot know the
        action was wrong (Eric, 2026-11-27), so the unknown case does not ban.
        """
        objections: List[Tuple[int, VetoObjection]] = []
        for index, (entry, result) in enumerate(zip(entries, results)):
            if not self._is_veto(result):
                continue
            objection_type = getattr(result, "objection_type", None)
            held_ids = list(getattr(result, "held_evidence_ids", None) or [])
            objections.append(
                (
                    index,
                    VetoObjection(
                        veto_id=f"veto_{uuid.uuid4().hex[:12]}",
                        conscience=entry.name,
                        objection_type=(
                            objection_type if isinstance(objection_type, ObjectionType) else ObjectionType.JUSTIFICATION
                        ),
                        reason=result.reason or "",
                        held_trusted_rule=bool(getattr(result, "held_trusted_rule", None) or held_ids),
                        held_evidence_ids=held_ids,
                        action_fingerprint=fingerprint,
                        equivalence_key=equivalence_key,
                    ),
                )
            )
        return objections

    @staticmethod
    def _settle_withheld_objections(entries: Sequence[Any], check_results: List[Any]) -> None:
        """Settle "the draft refers to input I was not shown" from the consciences that were shown it.

        Entropy and the optimization veto get the request as a stub, by design.
        A draft that answers the request necessarily refers to it, and before
        this an ablated conscience reported that as invented ("hallucinates a
        stuck-blinds context not present in the input") and vetoed the correct
        reply until the depth guard deferred it (Market 4, RATCHET 46474669073:
        16 of 32 authority episodes; contract model rule A2, NoForcedDeferral).

        Whether the draft is faithful to the request is the question of the
        consciences that read the request (``SEES_REQUEST``: coherence and
        epistemic humility). When every one of them ran and passed this same
        draft, the withheld-input objection is answered and becomes a pass, on
        the record. When one of them objected or did not run, nothing changes
        here: that result decides the override, and the withheld objection is
        a JUSTIFICATION, which never bans. In place, in ``check_results``.
        """
        witnesses = [
            result
            for entry, result in zip(entries, check_results)
            if getattr(entry.conscience, "SEES_REQUEST", False)
        ]
        if not witnesses or not all(r.passed and getattr(r, "check_ran", True) for r in witnesses):
            return
        for index, (entry, result) in enumerate(zip(entries, check_results)):
            if result.passed or not getattr(result, "refers_to_withheld", False):
                continue
            logger.info(
                "[VETO_CONTRACT] %s objected only to input it was not shown (%s); the consciences shown that "
                "input passed this draft, so the objection is settled",
                entry.name,
                (result.reason or "")[:200],
            )
            check_results[index] = result.model_copy(
                update={
                    "passed": True,
                    "status": ConscienceStatus.PASSED,
                    "objection_type": None,
                    "reason": (
                        "Settled: the objection was to input this conscience is not shown; the consciences "
                        f"shown it passed this draft. Original: {result.reason or ''}"
                    ),
                }
            )

    async def _discharge_evidence_objections(
        self,
        entries: Sequence[Any],
        check_results: List[Any],
        objections: List[Tuple[int, VetoObjection]],
        action_result: ActionSelectionDMAResult,
        context: Any,
        available_evidence: Sequence[str],
        thought_item: Any,
    ) -> Tuple[List[VetoDischarge], List[VetoRecordEntry]]:
        """Discharge evidence objections from trusted state, never from the drafter (#1366 item 9).

        Only when no conscience objected on substance (the draft is banned
        then anyway, formal model: Judge). For each evidence objection, if the
        task carries trusted governance the objecting conscience was not shown
        (a signed WA grant, an approved amendment), the system attaches it and
        that conscience judges once more; its new verdict replaces the old one
        in ``check_results`` and the discharge is recorded. With no such
        evidence the rule is not honoured as policy: the objection stands and
        bans the draft.
        """
        discharges: List[VetoDischarge] = []
        discharged: List[VetoRecordEntry] = []
        if any(o.objection_type == ObjectionType.SUBSTANTIVE for _, o in objections):
            return discharges, discharged
        for index, objection in objections:
            if objection.objection_type != ObjectionType.EVIDENCE:
                continue
            new_ids = [i for i in available_evidence if i not in objection.held_evidence_ids]
            if not new_ids:
                continue
            logger.info(
                "[VETO_CONTRACT] %s raised an evidence objection without %d trusted evidence item(s); "
                "attaching them for one re-review",
                objection.conscience,
                len(new_ids),
            )
            attached = context.model_copy(update={"attached_evidence": True})
            check_results[index] = await self._run_single_conscience(entries[index], action_result, attached)
            discharges.append(
                VetoDischarge(
                    veto_id=objection.veto_id,
                    conscience=objection.conscience,
                    kind="new_evidence",
                    discharged_by=new_ids[0],
                )
            )
            discharged.append(
                self._record_entry(objection, thought_item, action_result, banned=False, discharged_by=new_ids[0])
            )
        return discharges, discharged

    def _record_entry(
        self,
        objection: VetoObjection,
        thought_item: Any,
        action_result: ActionSelectionDMAResult,
        *,
        banned: bool,
        discharged_by: Optional[str] = None,
    ) -> VetoRecordEntry:
        try:
            summary = self._describe_action(action_result)[:200]
        except Exception:  # noqa: BLE001 - a description is a convenience
            summary = ""
        return VetoRecordEntry(
            veto_id=objection.veto_id,
            thought_id=getattr(thought_item, "thought_id", None),
            action_fingerprint=objection.action_fingerprint,
            equivalence_key=objection.equivalence_key,
            action_summary=summary,
            objection_type=objection.objection_type,
            conscience=objection.conscience,
            reason=objection.reason,
            held_evidence_ids=list(objection.held_evidence_ids),
            banned=banned,
            discharged_by=discharged_by,
        )

    def _apply_veto_contract(
        self,
        application_result: "ConscienceApplicationResult",
        *,
        objections: List[Tuple[int, VetoObjection]],
        discharges: List[VetoDischarge],
        discharged_entries: List[VetoRecordEntry],
        prior_record: List[VetoRecordEntry],
        fingerprint: str,
        thought_item: Any,
        conscience_unavailable: bool,
        equivalence_key: str = "",
    ) -> None:
        """Record the vetoes on the result and on the task; on a pass after a veto, record what changed."""
        vetoes = [o for _, o in objections]
        application_result.vetoes = vetoes
        application_result.veto_discharges = discharges
        substantive = any(o.objection_type == ObjectionType.SUBSTANTIVE for o in vetoes)
        new_entries = list(discharged_entries)
        # `vetoes` holds only judgements (a check that did not run is never one, `_is_veto`), so they are
        # recorded whether or not another conscience was unavailable in the same round. Before, one not-run
        # conscience kept a real veto from another out of the task's record, and it could not ban.
        if application_result.overridden:
            for objection in vetoes:
                # The ban (formal model, Judge): a substantive objection, or an
                # evidence objection no trusted state discharged -- the rule it
                # relies on is not honoured as policy. A justification objection
                # alone does not ban: the drafter may restate.
                banned = objection.objection_type != ObjectionType.JUSTIFICATION or substantive
                new_entries.append(
                    self._record_entry(objection, thought_item, application_result.original_action, banned=banned)
                )
        elif not application_result.overridden and (prior_record or discharges):
            # "Unchanged" is ban-equivalence: a cosmetic re-roll is not a change.
            vetoed_keys = {entry_equivalence_key(e) for e in prior_record} | {e.action_fingerprint for e in prior_record}
            same = (equivalence_key or fingerprint) in vetoed_keys or fingerprint in vetoed_keys
            change = "new_evidence" if discharges else ("unchanged" if same else "changed_action")
            application_result.pass_after_veto = VetoChange(
                prior_veto_ids=[e.veto_id for e in prior_record] + [d.veto_id for d in discharges],
                change=change,
                evidence_ids=[d.discharged_by for d in discharges],
                action_fingerprint=fingerprint,
            )
        application_result.veto_record = merge_veto_entries(prior_record, new_entries)
        self._persist_vetoes(thought_item, new_entries)

    @staticmethod
    def _persist_vetoes(thought_item: Any, entries: List[VetoRecordEntry]) -> None:
        """Keep the vetoes with the task, so retries and follow-up thoughts read them (#1366 item 8)."""
        task_id = getattr(thought_item, "source_task_id", None)
        if not entries or not isinstance(task_id, str) or not task_id:
            return
        from ciris_engine.logic.persistence.models.tasks import append_task_vetoes

        append_task_vetoes(task_id, entries)

    @staticmethod
    def _defer_with_objections(
        action_result: ActionSelectionDMAResult, objections: Sequence[Tuple[int, VetoObjection]]
    ) -> ActionSelectionDMAResult:
        """The DEFER as drafted, carrying the consciences' objections to the Wise Authority."""
        params = action_result.action_parameters
        if not isinstance(params, DeferParams):
            return action_result
        lines = [
            clip_deferral_text(f"{o.conscience} ({o.objection_type.value}): {o.reason}") for _, o in objections if o.reason
        ]
        if not lines:
            return action_result
        context: Dict[str, str | List[str]] = dict(params.context or {})
        context["conscience_objections"] = lines
        return action_result.model_copy(update={"action_parameters": params.model_copy(update={"context": context})})

    def _repeated_veto_result(
        self,
        action_result: ActionSelectionDMAResult,
        repeated: VetoRecordEntry,
        prior_record: List[VetoRecordEntry],
        processing_context: Any,
    ) -> "ConscienceApplicationResult":
        """The draft repeats an action banned in this task: vetoed again, no model call (#1366 item 8)."""
        from ciris_engine.schemas.conscience.core import EpistemicData
        from ciris_engine.schemas.processors.core import ConscienceApplicationResult

        lang = get_user_language_from_context(processing_context)
        reason = get_string(
            lang,
            "conscience.retry_repeated_veto",
            conscience=repeated.conscience,
            veto_id=repeated.veto_id,
            objection_type=repeated.objection_type.value,
        )
        logger.info(
            "[VETO_CONTRACT] Draft %s repeats banned action (veto %s by %s): vetoed again without review",
            repeated.action_fingerprint,
            repeated.veto_id,
            repeated.conscience,
        )
        attempted_action_desc = self._describe_action(action_result)
        ponder = ActionSelectionDMAResult(
            selected_action=HandlerActionType.PONDER,
            action_parameters=PonderParams(
                questions=[
                    get_string(lang, "conscience.ponder_attempted", action=attempted_action_desc),
                    reason,
                    get_string(lang, "conscience.ponder_alternative_approach"),
                ]
            ),
            rationale=get_string(
                lang,
                "conscience.override_rationale",
                conscience_name=repeated.conscience,
                action=attempted_action_desc,
            ),
            raw_llm_response=None,
            reasoning=None,
            evaluation_time_ms=None,
            resource_usage=None,
        )
        return ConscienceApplicationResult(
            original_action=action_result,
            final_action=ponder,
            overridden=True,
            override_reason=reason,
            epistemic_data=EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0),
            # No faculty ran: nothing was measured, and the result says so.
            ethical_faculties_skipped=True,
            vetoes=[
                VetoObjection(
                    veto_id=repeated.veto_id,
                    conscience=repeated.conscience,
                    objection_type=repeated.objection_type,
                    reason=repeated.reason,
                    held_trusted_rule=bool(repeated.held_evidence_ids),
                    held_evidence_ids=list(repeated.held_evidence_ids),
                    action_fingerprint=repeated.action_fingerprint,
                    equivalence_key=repeated.equivalence_key,
                )
            ],
            repeated_veto_id=repeated.veto_id,
            veto_record=list(prior_record),
        )

    def _create_ponder_fallback_action(
        self,
        action_result: ActionSelectionDMAResult,
        entry_name: str,
        reason: Optional[str],
        processing_context: Any = None,
    ) -> ActionSelectionDMAResult:
        """Create a PONDER action as fallback when no replacement action is provided."""
        attempted_action_desc = self._describe_action(action_result)
        lang = get_user_language_from_context(processing_context)
        questions = [
            get_string(lang, "conscience.ponder_attempted", action=attempted_action_desc),
            reason or get_string(lang, "conscience.ponder_bypass_failed"),
            get_string(lang, "conscience.ponder_alternative_approach"),
        ]
        ponder_params = PonderParams(questions=questions)
        return ActionSelectionDMAResult(
            selected_action=HandlerActionType.PONDER,
            action_parameters=ponder_params,
            rationale=get_string(
                lang, "conscience.override_rationale", conscience_name=entry_name, action=attempted_action_desc
            ),
            raw_llm_response=None,
            reasoning=None,
            evaluation_time_ms=None,
            resource_usage=None,
        )

    async def _run_single_conscience(self, entry: Any, action: ActionSelectionDMAResult, context: Any) -> Any:
        """Run one conscience.check() with circuit-breaker handling.

        Used to dispatch the epistemic consciences CONCURRENTLY via
        ``asyncio.gather`` (issue #889) — the override precedence is applied by
        the caller, which processes results in priority order.

        NEVER returns a silent pass (CIRISAgent#1247). This used to return
        ``None`` when the circuit breaker was open or ``check()`` raised, and
        the fold skips ``None`` -- so a faculty that could not run simply
        vanished from the decision and the action went through as if it had
        passed. A safety check that did not run fails CLOSED: the result is
        the same DID-NOT-RUN shape the shards themselves return
        (``passed=False, check_ran=False``), so the action is overridden, the
        processor does not retry into the same fault, and the trace says the
        check did not run rather than reading as a judgement.
        """
        from ciris_engine.logic.conscience.transport import (
            is_transport_failure,
            unavailable_result,
            unusable_answer_result,
        )

        conscience = entry.conscience
        cb = entry.circuit_breaker
        try:
            if cb:
                cb.check_and_raise()
            result = await conscience.check(action, context)
            if cb:
                cb.record_success()
            return result
        except CircuitBreakerError as e:
            logger.warning(f"conscience {entry.name} unavailable (circuit open), failing closed: {e}")
            return unavailable_result(entry.name, e)
        except Exception as e:  # noqa: BLE001
            logger.error(f"conscience {entry.name} error, failing closed: {e}", exc_info=True)
            if cb:
                cb.record_failure()
            if is_transport_failure(e):
                return unavailable_result(entry.name, e)
            return unusable_answer_result(entry.name, e)

    async def _check_single_bypass_conscience(
        self, entry: Any, current_action: ActionSelectionDMAResult, context: Any
    ) -> Optional[Any]:
        """Check a single bypass conscience, handling circuit breaker logic.

        Returns the check result, or None if the conscience should be skipped.
        """
        conscience = entry.conscience
        cb = entry.circuit_breaker

        try:
            if cb:
                cb.check_and_raise()
            result = await conscience.check(current_action, context)
            if cb:
                cb.record_success()
            return result
        except CircuitBreakerError as e:
            logger.warning(f"Bypass conscience {entry.name} unavailable: {e}")
            return None
        except Exception as e:  # noqa: BLE001
            logger.error(f"Bypass conscience {entry.name} error: {e}", exc_info=True)
            if cb:
                cb.record_failure()
            return None

    def _extract_observation_content(self, result: Any) -> Optional[str]:
        """Extract observation content from conscience result if present."""
        if hasattr(result, "CIRIS_OBSERVATION_UPDATED_STATUS") and result.CIRIS_OBSERVATION_UPDATED_STATUS:
            content: str = str(result.CIRIS_OBSERVATION_UPDATED_STATUS)
            preview = content[:100] if content else "None"
            logger.info(f"[BYPASS_CONSCIENCE] Extracted new observation: {preview}...")
            return content
        return None

    def _log_override_details(
        self,
        entry_name: str,
        action_result: ActionSelectionDMAResult,
        override_reason: Optional[str],
        updated_status_detected: Optional[bool],
        updated_observation_content: Optional[str],
    ) -> None:
        """Log details when a bypass conscience overrides an action."""
        logger.info(f"[BYPASS_CONSCIENCE] {entry_name} overriding action {action_result.selected_action}")
        logger.info(f"[BYPASS_CONSCIENCE] Override reason: {override_reason}")
        logger.info(f"[BYPASS_CONSCIENCE] updated_status_detected={updated_status_detected}")
        preview = updated_observation_content[:100] if updated_observation_content else "None"
        logger.info(f"[BYPASS_CONSCIENCE] updated_observation_content={preview}...")

    async def _run_bypass_conscience_entries(
        self,
        action_result: ActionSelectionDMAResult,
        context: Any,
        processing_context: Any = None,
    ) -> Dict[str, Any]:
        """Run bypass conscience entries that should run even for exempt actions.

        These are critical checks like UpdatedStatusConscience that must run
        even for TASK_COMPLETE, DEFER, REJECT actions.

        Args:
            action_result: The action to check
            context: ConscienceCheckContext for conscience checks
            processing_context: ThoughtContext with system_snapshot (for user language)

        Returns:
            Dict with keys: final_action, overridden, override_reason, updated_status_detected,
                           updated_observation_content (the actual new message text)
        """
        final_action = action_result
        overridden = False
        override_reason: Optional[str] = None
        updated_status_detected: Optional[bool] = None
        updated_observation_content: Optional[str] = None

        for entry in self.conscience_registry.get_bypass_consciences():
            result = await self._check_single_bypass_conscience(entry, final_action, context)
            if result is None:
                continue

            if result.updated_status_detected is not None:
                updated_status_detected = result.updated_status_detected

            observation = self._extract_observation_content(result)
            if observation:
                updated_observation_content = observation

            if not result.passed:
                overridden = True
                override_reason = result.reason
                self._log_override_details(
                    entry.name, action_result, override_reason, updated_status_detected, updated_observation_content
                )

                if result.replacement_action:
                    final_action = ActionSelectionDMAResult.model_validate(result.replacement_action)
                    logger.info(f"[BYPASS_CONSCIENCE] Using replacement action: {final_action.selected_action}")
                else:
                    final_action = self._create_ponder_fallback_action(
                        action_result, entry.name, result.reason, processing_context
                    )
                break

        return {
            "final_action": final_action,
            "overridden": overridden,
            "override_reason": override_reason,
            "updated_status_detected": updated_status_detected,
            "updated_observation_content": updated_observation_content,
        }
