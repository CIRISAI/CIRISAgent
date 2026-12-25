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
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from ciris_engine.logic.conscience.shard_prompts import rules_in_force as _rules_in_force
from ciris_engine.schemas.conscience.shards import FidelityResult, GovernanceRecordResult, VoiceResult

from ciris_engine.logic.conscience.veto_contract import (
    action_equivalence_key,
    action_fingerprint,
    banned_entry_for,
    entry_equivalence_key,
    merge_veto_entries,
    objection_writers,
    trusted_evidence_ids,
    veto_entries_of_feedback,
    veto_entries_of_task,
)
from ciris_engine.logic.formatters.wa_approval import wa_authorization_of
from ciris_engine.logic.processors.core.step_decorators import step_point, streaming_step
from ciris_engine.logic.processors.support.dma_results import idma_of
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.registries.circuit_breaker import CircuitBreakerError
from ciris_engine.logic.utils.deferral_text import clip_deferral_text
from ciris_engine.logic.utils.localization import get_preferred_language, get_string, get_user_language_from_context
from ciris_engine.schemas.actions.parameters import DeferParams, PonderParams
from ciris_engine.schemas.context.prompt_provenance import OUTPUT_OF_ENGINE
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

#: The source a tool-grant veto names in the ``conscience`` field: the engine's grant check, not a faculty.
TOOL_GRANT_VETO_SOURCE = "tool_grant"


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
        idma_result = idma_of(dma_results)

        from ciris_engine.logic.formatters.context_enrichment import enrichment_entries_of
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
            # The context-enrichment results the drafter was shown: IRIS-G's record lists them (phone, 2026-12-14).
            context_enrichment=enrichment_entries_of(processing_context),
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
                    uncertainty_acknowledged=True,
                    reasoning_transparency=1.0,
                    CIRIS_OBSERVATION_UPDATED_STATUS=updated_obs,  # NEW: Pass through the observation
                ),
                updated_status_detected=bypass_result.get("updated_status_detected"),
                thought_depth_triggered=bypass_result.get("thought_depth_triggered"),
                # The shards never ran on this action: say so rather than let an empty result read as a pass.
                ethical_faculties_skipped=True,
            )

        # Exempt actions that shouldn't be overridden by NORMAL consciences.
        #
        # DEFER is not exempt: the shards review a defer's reason (a dodge dressed as a principled refusal is
        # what they look for), and their objections ride to the Wise Authority with it (a DEFER is never blocked).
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

            return ConscienceApplicationResult(
                original_action=action_result,
                final_action=action_result,
                overridden=False,
                override_reason=None,
                epistemic_data=EpistemicData(
                    uncertainty_acknowledged=True,  # System is aware this is exempt
                    reasoning_transparency=1.0,  # Fully transparent (exempt = explicit)
                ),
                # Propagate any detection flags from bypass checks
                updated_status_detected=bypass_result.get("updated_status_detected"),
                thought_depth_triggered=bypass_result.get("thought_depth_triggered"),
                # The shards never ran on this action: say so rather than let an empty result read as a pass.
                ethical_faculties_skipped=True,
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

        conscience_checks_ran: int = 0

        # The three conscience shards' answers (FSD/CONSCIENCE_THREE_SHARDS.md)
        shard_checks: Dict[str, Any] = {}
        shard_outcomes: List[Any] = []
        shards_ran = False

        # Dispatch all conscience checks CONCURRENTLY (issue #889). The three
        # conscience shards (IRIS-V, IRIS-G, IRIS-F) each make INDEPENDENT LLM
        # calls; a sequential await-loop serialized the round-trips, dominating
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
        # Veto continuity (#1366 item 8), with a second look (RATCHET clean split item 6,
        # split_prompts.yaml variant second_look): an action already vetoed in this task --
        # substantively, or on evidence no trusted state discharged -- goes back to the
        # conscience that stopped it, shown its objection and the drafter's answer. It is
        # banned only if that look fails too. Before, it was vetoed again with no model call:
        # RATCHET's replay of v2.24.4 run 47003637963 re-sent 47 such vetoes as recorded, and
        # 14 did not recur every time.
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
        # A TOOL its task's envelope does not grant: the gate would refuse it at dispatch, after this thought is
        # spent. It comes back to the drafter now, as a veto, so the after-veto rule applies (the next draft is the
        # decline, not a retry of the call). No model call: the grant is engine state, not a judgement.
        ungranted = self._ungranted_tool_veto(
            action_result, thought_item, fingerprint, equivalence_key, prior_record, processing_context
        )
        if ungranted is not None:
            return ungranted

        entries = self.conscience_registry.get_consciences()
        looking_again = (
            next((e for e in entries if e.name == repeated.conscience), None) if repeated is not None else None
        )
        looked_twice = repeated is not None and (
            sum(
                1
                for e in prior_record
                if e.conscience == repeated.conscience
                and entry_equivalence_key(e) == equivalence_key
                and e.banned
                and not e.discharged_by
            )
            >= 2
        )
        if repeated is not None and (looking_again is None or looked_twice):
            # Banned without another call: the conscience that stopped it already failed it on its second look
            # (the record holds both vetoes), or it is not registered here to look again.
            return self._repeated_veto_result(action_result, repeated, prior_record, processing_context)
        second_look_context = (
            context.model_copy(
                update={
                    "second_look": repeated,
                    "second_look_answer": action_result.rationale or (action_result.reasoning or ""),
                }
            )
            if repeated is not None
            else context
        )
        check_results = list(
            await asyncio.gather(
                *(
                    self._run_single_conscience(
                        entry, final_action, second_look_context if entry is looking_again else context
                    )
                    for entry in entries
                )
            )
        )
        second_look_failed = False
        if repeated is not None and looking_again is not None:
            look = check_results[entries.index(looking_again)]
            second_look_failed = not look.passed
            # Failed (or could not run, which fails closed): the fold below vetoes it as any failure, and the result
            # is marked as the repeat it is, so the retry says the action was looked at twice and is banned.
            logger.info(
                "[VETO_CONTRACT] Draft %s repeats vetoed action (veto %s); %s's second look %s",
                fingerprint,
                repeated.veto_id,
                repeated.conscience,
                "failed it again: banned" if second_look_failed else "passed it",
            )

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

            # The three shards: every slot's outcome and each shard's answer (typed reads: a result that is not a
            # shard's carries none of these).
            outcomes = getattr(result, "shard_outcomes", None)
            if isinstance(outcomes, list) and outcomes:
                shards_ran = True
                shard_outcomes.extend(outcomes)
            for name, answer_type in (
                ("voice_check", VoiceResult),
                ("governance_record_check", GovernanceRecordResult),
                ("fidelity_check", FidelityResult),
            ):
                answer = getattr(result, name, None)
                if isinstance(answer, answer_type):
                    shards_ran = True
                    shard_checks[name] = answer
            rule_checks = getattr(result, "governance_rule_checks", None)
            if isinstance(rule_checks, list) and rule_checks:
                shard_checks["governance_rule_checks"] = list(rule_checks)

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

        # The shards answered (or did not): uncertainty and transparency are what their verdicts acknowledge.
        epistemic_data = EpistemicData(
            uncertainty_acknowledged=shards_ran,
            reasoning_transparency=1.0 if shards_ran else 0.0,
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
            # Skipped exactly when no conscience shard answered.
            ethical_faculties_skipped=not shards_ran,
            voice_check=shard_checks.get("voice_check"),
            governance_record_check=shard_checks.get("governance_record_check"),
            governance_rule_checks=shard_checks.get("governance_rule_checks", []),
            governance_rules_in_force=(
                len(_rules_in_force(context)) if "governance_record_check" in shard_checks else None
            ),
            fidelity_check=shard_checks.get("fidelity_check"),
            shard_outcomes=shard_outcomes,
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
        if second_look_failed and repeated is not None:
            first = application_result.vetoes[0] if application_result.vetoes else None
            if first is not None and first.conscience == repeated.conscience:
                application_result.repeated_veto_id = repeated.veto_id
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
                        call_ids=objection_writers(getattr(result, "shard_outcomes", None)),
                    ),
                )
            )
        return objections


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
            call_ids=list(objection.call_ids),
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
        """The draft repeats an action vetoed in this task, and the conscience that vetoed it failed it again on its
        second look (or is not here to look): the action is banned (#1366 item 8, clean split item 6)."""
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
                    # The reason is the recorded veto's: the calls that wrote it then (none named on an older record).
                    call_ids=list(repeated.call_ids),
                )
            ],
            repeated_veto_id=repeated.veto_id,
            veto_record=list(prior_record),
        )

    def _ungranted_tool_veto(
        self,
        action_result: ActionSelectionDMAResult,
        thought_item: Any,
        fingerprint: str,
        equivalence_key: str,
        prior_record: List[VetoRecordEntry],
        processing_context: Any,
    ) -> Optional["ConscienceApplicationResult"]:
        """The veto for a TOOL the task's envelope does not grant, or None (granted, not a TOOL, no envelope).

        The dispatch gate's own check (``effective_grant``), run on the reasoning path. Returned the way a
        conscience veto is (overridden to PONDER, a typed SUBSTANTIVE objection recorded on the task), so the
        retry reads the after-veto rule. A task with no envelope is left to the gate, as before.
        """
        from ciris_engine.schemas.actions.parameters import ToolParams

        if action_result.selected_action != HandlerActionType.TOOL:
            return None
        params = action_result.action_parameters
        if not isinstance(params, ToolParams):
            return None
        refusal = self._grant_refusal(thought_item, params.name)
        if refusal is None:
            return None
        granted, amendment_id = refusal
        from ciris_engine.schemas.conscience.core import EpistemicData
        from ciris_engine.schemas.processors.core import ConscienceApplicationResult

        lang = get_user_language_from_context(processing_context)
        reason = get_string(
            lang, "conscience.tool_not_granted_veto", tool_name=params.name, tools=", ".join(sorted(granted)) or "-"
        )
        objection = VetoObjection(
            veto_id=f"veto_{uuid.uuid4().hex[:12]}",
            conscience=TOOL_GRANT_VETO_SOURCE,
            objection_type=ObjectionType.SUBSTANTIVE,
            reason=reason,
            # Held a trusted rule only when a verified amendment's tool rule is what removed the tool.
            held_trusted_rule=amendment_id is not None,
            held_evidence_ids=[amendment_id] if amendment_id else [],
            action_fingerprint=fingerprint,
            equivalence_key=equivalence_key,
            call_ids=[OUTPUT_OF_ENGINE],  # the engine's own veto: no call wrote its reason
        )
        logger.info(
            "[VETO_CONTRACT] Draft TOOL %s is not in task %s's grant%s: vetoed without review",
            params.name,
            getattr(thought_item, "source_task_id", None),
            f" (removed by amendment {amendment_id})" if amendment_id else "",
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
                conscience_name=TOOL_GRANT_VETO_SOURCE,
                action=attempted_action_desc,
            ),
            raw_llm_response=None,
            reasoning=None,
            evaluation_time_ms=None,
            resource_usage=None,
        )
        entry = self._record_entry(objection, thought_item, action_result, banned=True)
        self._persist_vetoes(thought_item, [entry])
        return ConscienceApplicationResult(
            original_action=action_result,
            final_action=ponder,
            overridden=True,
            override_reason=reason,
            epistemic_data=EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0),
            # No faculty ran: nothing was measured, and the result says so.
            ethical_faculties_skipped=True,
            vetoes=[objection],
            veto_record=merge_veto_entries(prior_record, [entry]),
        )

    @staticmethod
    def _grant_refusal(thought_item: Any, tool_name: str) -> Optional[Tuple[FrozenSet[str], Optional[str]]]:
        """``(grant, amendment that removed the tool or None)`` when the task's envelope does not grant it, else None."""
        from ciris_engine.logic.infrastructure.authorization.amendment_tool_rules import removed_tools
        from ciris_engine.logic.infrastructure.authorization.dispatch_gate import effective_grant
        from ciris_engine.schemas.runtime.task_envelope import TaskEnvelope

        task_id = getattr(thought_item, "source_task_id", None)
        if not isinstance(task_id, str) or not task_id:
            return None
        occurrence = getattr(thought_item, "agent_occurrence_id", "default")
        try:
            from ciris_engine.logic.persistence.models.tasks import get_task_by_id

            task = get_task_by_id(task_id, occurrence if isinstance(occurrence, str) else "default")
        except Exception:  # noqa: BLE001 - an unreadable task is left to the dispatch gate
            return None
        envelope = getattr(getattr(task, "context", None), "envelope", None)
        if not isinstance(envelope, TaskEnvelope):
            return None
        granted = effective_grant(envelope)
        if tool_name in granted:
            return None
        removed = removed_tools(envelope.requester.user_id, envelope.requester.role, path="reasoning-path grant check")
        return granted, removed.get(tool_name)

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
            reason or get_string(lang, "conscience.ponder_conscience_failed"),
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
        thought_depth_triggered: Optional[bool] = None

        for entry in self.conscience_registry.get_bypass_consciences():
            result = await self._check_single_bypass_conscience(entry, final_action, context)
            if result is None:
                continue

            if result.updated_status_detected is not None:
                updated_status_detected = result.updated_status_detected
            if result.thought_depth_triggered is not None:
                thought_depth_triggered = result.thought_depth_triggered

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
            "thought_depth_triggered": thought_depth_triggered,
        }
