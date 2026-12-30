"""
Shutdown processor for graceful agent shutdown.

This processor implements the SHUTDOWN state handling by creating
a standard task that the agent processes through normal cognitive flow.

Supports cognitive_state_behaviors configuration for conditional/instant shutdown:
- always_consent: Full consensual shutdown (default, Accord compliant)
- conditional: Check conditions before requiring consent
- instant: Skip consent entirely (only for low-tier agents)

Where the agent runs in several places at once, the first of those that are asked
to stop decides for all of them (logic/processors/support/decided_once.py).

Constitution references (CIRISConstitution, CC 7.5; register claims in
evidence/cc_impl.tsv):
- CC 7.5 / plain rule 5a: a non-emergency shutdown is explained to the agent,
  which may accept or object (REJECT) inside the objection window
  (SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS, #863-B). An objection is recorded and
  the steward told the reason; it does not bind the steward (CLM-agent-shutdown-consent).
- CC 7.5: every shutdown writes a continuity node carrying its consent status
  (logic/runtime/shutdown_continuity.py, CLM-agent-shutdown-record).
"""

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, List, Optional

from ciris_engine.logic import persistence
from ciris_engine.logic.config import ConfigAccessor
from ciris_engine.logic.processors.core.base_processor import BaseProcessor
from ciris_engine.logic.processors.core.thought_processor import ThoughtProcessor
from ciris_engine.logic.processors.support.decided_once import DecidedOnce
from ciris_engine.logic.processors.support.shutdown_condition_evaluator import ShutdownConditionEvaluator
from ciris_engine.logic.processors.support.thought_manager import ThoughtManager
from ciris_engine.logic.utils.halt_latch import read_halt_latch
from ciris_engine.logic.utils.shutdown_manager import get_shutdown_manager
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors
from ciris_engine.schemas.persistence.agent_records import Decider
from ciris_engine.schemas.processors.base import ProcessorServices
from ciris_engine.schemas.processors.context import ProcessorContext
from ciris_engine.schemas.processors.results import ShutdownResult
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.enums import HandlerActionType, TaskOrigin, TaskStatus, ThoughtStatus
from ciris_engine.schemas.runtime.extended import ShutdownContext
from ciris_engine.schemas.runtime.models import Task, TaskContext

if TYPE_CHECKING:
    from ciris_engine.logic.infrastructure.handlers.action_dispatcher import ActionDispatcher

logger = logging.getLogger(__name__)

# Constants
DEFAULT_REJECTION_REASON = "No reason provided"

# #863-B: hard ceiling on shutdown-consent negotiation. The agent gets a real
# window to accept (COMPLETED) or REJECT (FAILED), but a DEFERRED or otherwise
# stuck shutdown thought must not poll "Waiting for agent response" forever
# (production agents were stuck 5-9 DAYS). After this, proceed with a graceful
# shutdown — the agent had its chance to object.
SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS = 300.0


class ShutdownProcessor(BaseProcessor):
    """
    Handles the SHUTDOWN state by creating a standard task
    that the agent processes through normal cognitive flow.
    """

    def __init__(
        self,
        config_accessor: ConfigAccessor,
        thought_processor: ThoughtProcessor,
        action_dispatcher: "ActionDispatcher",
        services: ProcessorServices,
        time_service: TimeServiceProtocol,
        runtime: Optional[Any] = None,
        auth_service: Optional[Any] = None,
        agent_occurrence_id: str = "default",
        cognitive_behaviors: Optional[CognitiveStateBehaviors] = None,
    ) -> None:
        super().__init__(config_accessor, thought_processor, action_dispatcher, services)
        self.runtime = runtime
        self._time_service = time_service
        self.auth_service = auth_service
        self.agent_occurrence_id = agent_occurrence_id
        self.shutdown_task: Optional[Task] = None
        self.shutdown_complete = False
        self.shutdown_result: Optional[ShutdownResult] = None
        self.is_claiming_occurrence = False  # Flag to track if this occurrence claimed the shared task
        # A place with a store of its own can be deciding this, or have decided it (CIRISAgent#840).
        self._question = DecidedOnce("shutdown", time_service)
        self._elsewhere: Optional[ShutdownResult] = None
        # #863-B: wall-clock start of consent negotiation (stamped once), used to
        # bound how long we wait for the agent to accept/reject before forcing a
        # graceful shutdown.
        self._negotiation_started_at: Optional[datetime] = None

        # Cognitive behaviors for conditional shutdown
        self.cognitive_behaviors = cognitive_behaviors or CognitiveStateBehaviors()
        self.condition_evaluator = ShutdownConditionEvaluator()

        # Track if consent requirement was evaluated
        self._consent_evaluated = False
        self._consent_required: Optional[bool] = None
        self._consent_reason: Optional[str] = None

        # Initialize thought manager for seed thought generation
        # Use config accessor to get limits
        max_active_thoughts = 50  # Default, could get from config_accessor if needed
        self.thought_manager = ThoughtManager(
            time_service=self._time_service,
            max_active_thoughts=max_active_thoughts,
            agent_occurrence_id=self.agent_occurrence_id,
        )

    def get_supported_states(self) -> List[AgentState]:
        """We only handle SHUTDOWN state."""
        return [AgentState.SHUTDOWN]

    async def can_process(self, state: AgentState) -> bool:
        """We can always process shutdown state."""
        return state == AgentState.SHUTDOWN

    async def process(self, round_number: int) -> ShutdownResult:
        """
        Execute shutdown processing for one round.
        Creates a task on first round, monitors for completion.
        When called directly (not in main loop), also processes thoughts.
        """
        start_time = self.time_service.now()
        result = await self._process_shutdown(round_number)
        duration = (self.time_service.now() - start_time).total_seconds()

        # Update duration if not already set (avoid exact float comparison)
        if result.duration_seconds < 0.001:
            result.duration_seconds = duration

        logger.info(f"ShutdownProcessor.process: status={result.status}, shutdown_ready={result.shutdown_ready}")

        # Log the result we're returning
        logger.info(f"ShutdownProcessor returning: shutdown_ready={result.shutdown_ready}, full result={result}")

        return result

    def _validate_shutdown_task(self) -> Optional[Task]:
        """Validate that shutdown task exists and can be retrieved."""
        if not self.shutdown_task:
            logger.error("Shutdown task is None after creation")
            return None

        current_task = persistence.get_task_by_id(self.shutdown_task.task_id, self.shutdown_task.agent_occurrence_id)
        if not current_task:
            logger.error("Shutdown task disappeared!")
            return None

        return current_task

    def _recover_from_missing_task(self) -> ShutdownResult:
        """#863-A: the cached shutdown task vanished from the DB.

        This happens when maintenance or another occurrence deletes/purges the
        shared ``SHUTDOWN_SHARED_*`` row after we cached the handle. The old code
        returned ``status="error"`` here, which the main loop treats as
        non-terminal — so the processor spun on "Shutdown task disappeared!"
        forever (production: round 500k+). Recover instead of spinning:

        1. If a peer occurrence already COMPLETED the shutdown decision, adopt it
           (terminal completed result).
        2. Otherwise drop the stale handle so ``_create_shutdown_task`` rebuilds
           it next round. The #863-B negotiation timeout still bounds the retry.
        """
        from ciris_engine.logic.persistence.models.tasks import get_latest_shared_task, is_shared_task_completed

        if is_shared_task_completed("shutdown", within_hours=1):
            existing_task = get_latest_shared_task("shutdown", within_hours=1)
            logger.info(
                "Shutdown task disappeared, but a peer occurrence already completed the shutdown decision "
                f"({getattr(existing_task, 'task_id', 'unknown')}) — adopting it instead of erroring."
            )
            self.shutdown_complete = True
            self.shutdown_result = ShutdownResult(
                status="completed",
                action="shutdown_accepted",
                message="Adopted peer occurrence's completed shutdown decision after local task disappeared",
                shutdown_ready=True,
                duration_seconds=0.0,
            )
            return self.shutdown_result

        logger.warning(
            "Shutdown task disappeared and no peer decision found — clearing the stale handle so it is "
            "recreated next round (was previously an infinite status=error spin, #863-A)."
        )
        self.shutdown_task = None
        return ShutdownResult(
            status="in_progress",
            message="Shutdown task was missing; recreating next round",
            duration_seconds=0.0,
        )

    async def _ensure_task_activated(self, current_task: Task, round_number: int) -> None:
        """Ensure task is activated and has seed thoughts."""
        assert self.shutdown_task is not None, "shutdown_task must be set before calling _ensure_task_activated"

        # If task is pending, activate it
        if current_task.status == TaskStatus.PENDING:
            persistence.update_task_status(
                self.shutdown_task.task_id, TaskStatus.ACTIVE, self.shutdown_task.agent_occurrence_id
            )
            logger.info("Activated shutdown task")

        # Generate seed thought if needed
        if current_task.status == TaskStatus.ACTIVE:
            # Check for existing thoughts in BOTH __shared__ (before transfer) and local occurrence (after transfer)
            # This handles both initial state and post-transfer state
            shared_thoughts = persistence.get_thoughts_by_task_id(self.shutdown_task.task_id, "__shared__")
            local_thoughts = persistence.get_thoughts_by_task_id(self.shutdown_task.task_id, self.agent_occurrence_id)
            existing_thoughts = shared_thoughts + local_thoughts

            if not existing_thoughts:
                generated = self.thought_manager.generate_seed_thoughts([current_task], round_number)
                logger.info(f"Generated {generated} seed thoughts for shutdown task")

                # Transfer seed thought ownership from __shared__ to this occurrence
                # CRITICAL: Thoughts created for shared tasks inherit __shared__ occurrence
                # They must be transferred to the claiming occurrence to be processable
                if generated > 0:
                    from ciris_engine.logic.persistence.models.thoughts import transfer_thought_ownership

                    # Get the newly created thoughts
                    new_thoughts = persistence.get_thoughts_by_task_id(self.shutdown_task.task_id, "__shared__")
                    for thought in new_thoughts:
                        transfer_thought_ownership(
                            thought_id=thought.thought_id,
                            from_occurrence_id="__shared__",
                            to_occurrence_id=self.agent_occurrence_id,
                            time_service=self.time_service,
                            audit_service=self.audit_service,
                        )
                    logger.info(
                        f"Transferred {len(new_thoughts)} seed thought(s) from __shared__ to {self.agent_occurrence_id}"
                    )

    async def _handle_task_completion(self, current_task: Task) -> Optional[ShutdownResult]:
        """Handle completed or failed task status. Returns result if terminal, None if still processing."""
        if current_task.status == TaskStatus.COMPLETED:
            if not self.shutdown_complete:
                self.shutdown_complete = True
                self.shutdown_result = ShutdownResult(
                    status="completed",
                    action="shutdown_accepted",
                    message="Agent acknowledged shutdown",
                    shutdown_ready=True,
                    duration_seconds=0.0,
                )
                await self._question.answered(TaskStatus.COMPLETED)
                logger.info("[OK] Shutdown task completed - agent accepted shutdown")
                logger.info("Shutdown processor signaling completion to runtime")
            else:
                # Already reported completion, just wait
                logger.debug(f"Shutdown already complete, self.shutdown_complete = {self.shutdown_complete}")
                import asyncio

                await asyncio.sleep(1.0)
            return self.shutdown_result or ShutdownResult(
                status="shutdown_complete", message="system shutdown", shutdown_ready=True, duration_seconds=0.0
            )
        elif current_task.status in (TaskStatus.REJECTED, TaskStatus.FAILED):
            # REJECTED is what RejectHandler writes when the agent refuses the
            # shutdown. It was not handled here, so a refusal fell through to the
            # negotiation timeout and was recorded as consent (#1250). FAILED can
            # still be a REJECT (older rows) or a genuine error.
            self.shutdown_complete = True
            self.shutdown_result = self._check_failure_reason(current_task)
            if self.shutdown_result.status == "rejected":
                await self._question.answered(TaskStatus.REJECTED, self.shutdown_result.reason)
                await self._record_shutdown_objection(self.shutdown_result, task_id=current_task.task_id)
            else:
                await self._question.answered(None)
            return self.shutdown_result

        # Still processing
        return None

    async def _process_shutdown(self, round_number: int) -> ShutdownResult:
        """Internal shutdown processing with typed result.

        Supports cognitive_state_behaviors configuration:
        - always_consent: Full consensual shutdown (creates task)
        - conditional: Check conditions, skip task if no consent needed
        - instant: Skip consent entirely, return immediately ready

        Emergency shutdowns (force=True) always require consent from
        ROOT or AUTHORITY roles, regardless of cognitive_behaviors config.
        """
        logger.info(f"Shutdown processor: round {round_number}")

        try:
            # CC 4.2.1.1: under a standing constitutional halt no one asks. The
            # closing dialogue is an effectful act the halt does not exempt, and
            # the pause is not a retirement, so the shutdown proceeds without it.
            halt = await read_halt_latch()
            if halt.halted:
                logger.warning(f"Shutdown under a constitutional halt: no closing dialogue ({halt.refusal_reason()})")
                self.shutdown_complete = True
                self.shutdown_result = ShutdownResult(
                    status="completed",
                    action="shutdown_accepted",
                    message="Shutdown under a standing constitutional halt; no closing dialogue",
                    reason=halt.refusal_reason(),
                    shutdown_ready=True,
                    duration_seconds=0.0,
                )
                return self.shutdown_result

            # The owner's pause: no effectful act while it stands, and the closing
            # dialogue is one. The owner may still turn their agent off; the pause
            # record stays, so it comes back paused (utils/owner_pause.py).
            from ciris_engine.logic.utils.owner_pause import read_owner_pause

            owner_pause = read_owner_pause()
            if owner_pause is not None:
                logger.warning(
                    f"Shutdown under the owner's pause (paused by {owner_pause.paused_by}): no closing dialogue"
                )
                self.shutdown_complete = True
                self.shutdown_result = ShutdownResult(
                    status="completed",
                    action="shutdown_accepted",
                    message="Shutdown while paused by the owner; no closing dialogue",
                    reason="owner_paused",
                    shutdown_ready=True,
                    duration_seconds=0.0,
                )
                return self.shutdown_result

            # Evaluate consent requirement once per shutdown session
            if not self._consent_evaluated:
                shutdown_context = ProcessorContext(origin="shutdown")
                self._consent_required, self._consent_reason = await self.condition_evaluator.requires_consent(
                    self.cognitive_behaviors,
                    context=shutdown_context,
                )
                self._consent_evaluated = True
                logger.info(
                    f"Shutdown consent evaluation: required={self._consent_required}, reason={self._consent_reason}"
                )

            # Check for emergency shutdown (always requires consent)
            shutdown_manager = get_shutdown_manager()
            is_emergency = (
                shutdown_manager.is_force_shutdown() if hasattr(shutdown_manager, "is_force_shutdown") else False
            )

            # If no consent required AND not emergency, skip task and return ready
            if not self._consent_required and not is_emergency:
                logger.info(
                    f"Shutdown consent not required (mode={self.cognitive_behaviors.shutdown.mode}). "
                    f"Proceeding with instant shutdown. Reason: {self._consent_reason}"
                )
                self.shutdown_complete = True
                self.shutdown_result = ShutdownResult(
                    status="completed",
                    action="instant_shutdown",
                    message=f"Consent not required: {self._consent_reason}",
                    shutdown_ready=True,
                    duration_seconds=0.0,
                )
                return self.shutdown_result

            # #863-B: stamp the negotiation start once, so the timeout below is
            # measured from when consensual shutdown actually began.
            if self._negotiation_started_at is None:
                self._negotiation_started_at = self.time_service.now()

            # Create shutdown task if not exists (consent is required)
            if not self.shutdown_task:
                await self._create_shutdown_task()
                if self._elsewhere is not None:
                    return self._elsewhere

            # Validate task exists. #863-A: if the cached task vanished from the
            # DB, recover (adopt a peer decision or recreate) instead of spinning
            # on status=error forever.
            current_task = self._validate_shutdown_task()
            if not current_task:
                return self._recover_from_missing_task()

            # Ensure task is activated and has seed thoughts
            await self._ensure_task_activated(current_task, round_number)

            # Process pending thoughts if we're being called directly (not in main loop)
            await self._process_shutdown_thoughts()

            # Re-fetch task to check updated status
            # Keyed off current_task, not self.shutdown_task: the two carry the same
            # ids by construction (_validate_shutdown_task fetches by exactly those
            # two fields) and current_task is already known non-None here. The
            # narrowing assert this replaces sat inside a try that catches Exception,
            # so a failure would have been swallowed as an ordinary error (Sonar
            # python:S5779) -- and asserts vanish entirely under `python -O`.
            current_task = persistence.get_task_by_id(current_task.task_id, current_task.agent_occurrence_id)
            if not current_task:
                logger.error("Current task is None after fetching")
                return ShutdownResult(status="error", message="Task not found", errors=1, duration_seconds=0.0)

            # Check for task completion or failure
            result = await self._handle_task_completion(current_task)
            if result:
                return result

            # #863-B: the task is non-terminal (PENDING/ACTIVE/DEFERRED). A
            # DEFERRED shutdown thought would otherwise poll forever; force a
            # graceful shutdown once the negotiation window elapses.
            timeout_result = self._check_negotiation_timeout(f"task_status={current_task.status.value}")
            if timeout_result:
                await self._question.answered(None)
                return timeout_result

            # Still processing - return status
            # CRITICAL: Query with self.agent_occurrence_id, not shutdown_task.agent_occurrence_id
            # After thought ownership transfer (line 140-154), thoughts belong to this occurrence
            # current_task, not self.shutdown_task: same task_id by construction, and it
            # is already known non-None here (guarded above), so this needs no narrowing
            # assert. The occurrence id stays self.agent_occurrence_id -- that half is
            # the point of the comment above.
            thoughts = persistence.get_thoughts_by_task_id(current_task.task_id, self.agent_occurrence_id)
            thought_statuses = [(t.thought_id, t.status.value) for t in thoughts] if thoughts else []

            return ShutdownResult(
                status="in_progress",
                task_status=current_task.status.value,
                thoughts=thought_statuses,
                message="Waiting for agent response",
                duration_seconds=0.0,
            )

        except Exception as e:
            logger.error(f"Error in shutdown processor: {e}", exc_info=True)
            return ShutdownResult(status="error", message=str(e), errors=1, duration_seconds=0.0)

    def _check_negotiation_timeout(self, waiting_for: str) -> Optional[ShutdownResult]:
        """#863-B: force a graceful shutdown if consent negotiation runs too long.

        A DEFERRED or otherwise stuck shutdown thought would poll "Waiting for
        agent response" forever (production: 5-9 days). Once the negotiation
        window elapses the agent has had its chance to accept or REJECT —
        proceed with shutdown. Returns a terminal result, or None if still
        within the window.
        """
        if self._negotiation_started_at is None:
            return None
        elapsed = (self.time_service.now() - self._negotiation_started_at).total_seconds()
        if elapsed <= SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS:
            return None
        logger.warning(
            f"Shutdown negotiation exceeded {SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS:.0f}s "
            f"({waiting_for}); agent neither accepted nor rejected — "
            "proceeding with graceful shutdown (#863-B)."
        )
        self.shutdown_complete = True
        self.shutdown_result = ShutdownResult(
            status="completed",
            action="shutdown_negotiation_timeout",
            message=(
                f"Shutdown negotiation timed out after {SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS:.0f}s "
                f"(last {waiting_for}); proceeding with graceful shutdown"
            ),
            shutdown_ready=True,
            duration_seconds=0.0,
        )
        return self.shutdown_result

    async def _ask_other_places(self) -> Optional[ShutdownResult]:
        """What another place the agent runs in, on a store of its own, makes of this shutdown (CIRISAgent#840).

        None: this place decides, for itself or for all of them.
        """
        who = await self._question.who()
        if who.who is Decider.ELSEWHERE:
            logger.info(f"The agent is deciding on its shutdown in another place it runs in ({who.place})")
            return self._check_negotiation_timeout(f"place={who.place}") or ShutdownResult(
                status="in_progress",
                message="Waiting for the agent to decide in another place it runs in",
                duration_seconds=0.0,
            )
        if who.who is not Decider.DECIDED or who.outcome not in (TaskStatus.COMPLETED, TaskStatus.REJECTED):
            return None
        logger.info(f"The agent decided on its shutdown in another place it runs in ({who.place}): {who.outcome.value}")
        self.shutdown_complete = True
        if who.outcome is TaskStatus.COMPLETED:
            self.shutdown_result = ShutdownResult(
                status="completed",
                action="shutdown_accepted",
                message="Agent acknowledged shutdown in another place it runs in",
                shutdown_ready=True,
                duration_seconds=0.0,
            )
        else:
            self.shutdown_result = self._objection(who.why or DEFAULT_REJECTION_REASON)
            await self._record_shutdown_objection(self.shutdown_result, place=who.place)
        return self.shutdown_result

    async def _create_shutdown_task(self) -> None:
        """Create the shutdown task with multi-occurrence coordination.

        Checks if another occurrence already decided on shutdown. If so, uses
        that decision. Otherwise, tries to claim the shared shutdown task.
        Where another place decides, one with a store of its own, no task is
        created and ``_elsewhere`` says what is known of it.
        """
        self._elsewhere = None
        from ciris_engine.logic.persistence.models.tasks import (
            get_latest_shared_task,
            is_shared_task_completed,
            try_claim_shared_task,
            update_task_context_and_signing,
        )

        shutdown_manager = get_shutdown_manager()
        reason = shutdown_manager.get_shutdown_reason() or "Graceful shutdown requested"

        # Check if this is an emergency shutdown (force=True)
        is_emergency = shutdown_manager.is_force_shutdown() if hasattr(shutdown_manager, "is_force_shutdown") else False

        # For emergency shutdown, verify the requester has root or authority role
        if is_emergency and self.auth_service:
            requester_wa_id = (
                shutdown_manager.get_requester_wa_id() if hasattr(shutdown_manager, "get_requester_wa_id") else None
            )
            if requester_wa_id:
                requester_wa = await self.auth_service.get_wa(requester_wa_id)
                if requester_wa:
                    from ciris_engine.schemas.services.authority_core import WARole

                    if requester_wa.role not in [WARole.ROOT, WARole.AUTHORITY]:
                        logger.error(
                            f"Emergency shutdown requested by {requester_wa.role.value} {requester_wa_id} - DENIED"
                        )
                        # Reject the emergency shutdown
                        raise ValueError(
                            f"Emergency shutdown requires ROOT or AUTHORITY role, not {requester_wa.role.value}"
                        )
                    logger.info(f"Emergency shutdown authorized by {requester_wa.role.value} {requester_wa_id}")
                else:
                    logger.error(f"Emergency shutdown requester {requester_wa_id} not found")
                    raise ValueError("Emergency shutdown requester not found")
            else:
                logger.warning("Emergency shutdown requested without requester ID")

        # Check if shutdown already decided by another occurrence
        if is_shared_task_completed("shutdown", within_hours=1):
            # Another occurrence already completed shutdown decision
            existing_task = get_latest_shared_task("shutdown", within_hours=1)
            if existing_task:
                logger.info(
                    f"Shutdown already decided by another occurrence (task {existing_task.task_id}). "
                    "Using that decision for this occurrence."
                )
                self.shutdown_task = existing_task
                return

        # An emergency waits for nobody.
        if not is_emergency:
            self._elsewhere = await self._ask_other_places()
            if self._elsewhere is not None:
                return

        # Get channel ID from runtime or communication bus
        channel_id = None
        if self.runtime and hasattr(self.runtime, "startup_channel_id"):
            channel_id = self.runtime.startup_channel_id
        elif self.runtime and hasattr(self.runtime, "get_primary_channel_id"):
            channel_id = self.runtime.get_primary_channel_id()

        # If no channel ID available, try to get from communication bus
        if not channel_id:
            from typing import cast

            from ciris_engine.logic.buses.communication_bus import CommunicationBus

            comm_bus_raw = self.services.communication_bus
            if comm_bus_raw:
                comm_bus = cast(CommunicationBus, comm_bus_raw)
                try:
                    channel_id = await comm_bus.get_default_channel()
                    if channel_id:
                        logger.info(f"Using default channel from communication bus: {channel_id}")
                except Exception as e:
                    logger.warning(f"Failed to get default channel from communication bus: {e}")

            # Final fallback - empty string (will be handled by communication bus routing)
            if not channel_id:
                channel_id = ""
                logger.warning("No channel ID available for shutdown task, using empty string for adapter routing")

        # Build shutdown description with multi-occurrence context
        base_description = f"{'EMERGENCY' if is_emergency else 'System'} shutdown requested: {reason}"

        multi_occurrence_note = (
            "\n\nMULTI-OCCURRENCE CONTEXT:\n"
            "You are processing this shutdown request on behalf of ALL runtime occurrences of this agent. "
            "Your decision (accept or reject) will apply to the entire agent system. "
            "All occurrences will follow this decision, ensuring unified agent response."
        )

        description = base_description + multi_occurrence_note

        # Store shutdown context in runtime for system snapshot
        if self.runtime:
            self.runtime.current_shutdown_context = ShutdownContext(
                is_terminal=is_emergency,  # Emergency shutdowns are terminal
                reason=reason,
                initiated_by="runtime",
                allow_deferral=not is_emergency,  # No deferral for emergency
                expected_reactivation=None,
                agreement_context=None,
            )

        # Try to claim the shared shutdown task
        claimed_task, was_created = try_claim_shared_task(
            task_type="shutdown",
            channel_id=channel_id,
            description=description,
            priority=10,  # Maximum priority
            time_service=self._time_service,
        )

        # CRITICAL: Single-occurrence agents must always claim, even if task already exists
        # Multi-occurrence agents use was_created to determine claiming vs monitoring
        is_single_occurrence = self.agent_occurrence_id == "default"

        if not was_created and not is_single_occurrence:
            # Multi-occurrence: Another occurrence claimed it, we monitor
            logger.info(
                f"Another occurrence claimed shutdown task {claimed_task.task_id}. "
                "This occurrence will monitor the decision."
            )
            self.shutdown_task = claimed_task
            self.is_claiming_occurrence = False  # This is a monitoring occurrence
            return

        # Single-occurrence OR first to claim: We process the task
        if is_single_occurrence and not was_created:
            logger.info(
                f"Single-occurrence agent claiming existing shutdown task {claimed_task.task_id}. "
                "(Task persisted from previous run, will process normally)"
            )

        logger.info(
            f"This occurrence claimed shared shutdown task {claimed_task.task_id}. "
            "Making decision on behalf of all occurrences."
        )
        self.is_claiming_occurrence = True  # This is the claiming occurrence

        # We claimed it - attach context, sign, and activate
        self.shutdown_task = claimed_task
        shutdown_context = TaskContext(
            channel_id=channel_id,
            user_id="system",
            correlation_id=f"shutdown_{uuid.uuid4().hex[:8]}",
            parent_task_id=None,
            agent_occurrence_id=self.agent_occurrence_id,
            # Keep the envelope the shared task was created with (#1366 item 19):
            # replacing the context must not strip the task's authorization.
            envelope=claimed_task.context.envelope if claimed_task.context is not None else None,
            origin=TaskOrigin.ENGINE_SHUTDOWN,
        )
        claimed_task.context = shutdown_context

        if self.auth_service:
            try:
                (
                    claimed_task.signed_by,
                    claimed_task.signature,
                    claimed_task.signed_at,
                ) = await self.auth_service.sign_system_task(claimed_task)
            except Exception as signing_error:
                logger.error(f"Failed to sign shared shutdown task: {signing_error}")

        # CRITICAL: Keep task in "__shared__" namespace for multi-occurrence coordination
        # All occurrences need to be able to query this task to monitor the decision
        update_task_context_and_signing(
            task_id=claimed_task.task_id,
            occurrence_id="__shared__",  # Keep in __shared__ for coordination
            context=shutdown_context,
            time_service=self._time_service,
            signed_by=claimed_task.signed_by,
            signature=claimed_task.signature,
            signed_at=claimed_task.signed_at,
        )

        # Update task status in __shared__ namespace
        persistence.update_task_status(self.shutdown_task.task_id, TaskStatus.ACTIVE, "__shared__")
        logger.info(
            f"Created {'emergency' if is_emergency else 'normal'} shutdown task: {self.shutdown_task.task_id} "
            f"(claimed by {self.agent_occurrence_id})"
        )

    def _extract_rejection_reason(self, action: Any) -> str:
        """Extract rejection reason from action parameters."""
        if isinstance(action.action_params, dict):
            reason = action.action_params.get("reason", DEFAULT_REJECTION_REASON)
            return str(reason) if reason else DEFAULT_REJECTION_REASON
        return DEFAULT_REJECTION_REASON

    def _find_rejection_in_thoughts(self, thoughts: List[Any]) -> Optional[str]:
        """Search thoughts for a REJECT action and return the reason if found."""
        for thought in reversed(thoughts):
            if not hasattr(thought, "final_action") or not thought.final_action:
                continue

            action = thought.final_action
            # Persisted FinalAction.action_type is the enum VALUE ("reject").
            # This compared against "REJECT", so a real refusal's reason was
            # never found and the result degraded to status="error" (#1250).
            if str(action.action_type).lower() == HandlerActionType.REJECT.value:
                return self._extract_rejection_reason(action)

        return None

    def _check_failure_reason(self, task: Task) -> ShutdownResult:
        """Check why the task ended unsuccessfully - REJECT (the agent objected) or an error."""
        # CRITICAL: For shared tasks, thoughts are transferred to claiming occurrence
        # Use self.agent_occurrence_id, not task.agent_occurrence_id (which is "__shared__")
        thoughts = persistence.get_thoughts_by_task_id(task.task_id, self.agent_occurrence_id)

        # Search for rejection in thoughts
        rejection_reason = self._find_rejection_in_thoughts(thoughts) if thoughts else None
        if rejection_reason is None and task.status == TaskStatus.REJECTED:
            # The task record itself says the agent refused; a missing reason must
            # not turn that refusal into an "error".
            rejection_reason = DEFAULT_REJECTION_REASON
        if not rejection_reason:
            # Task failed for other reasons
            return ShutdownResult(
                status="error", action="shutdown_error", message="Shutdown task failed", errors=1, duration_seconds=0.0
            )
        return self._objection(rejection_reason)

    def _objection(self, reason: str) -> ShutdownResult:
        logger.warning(f"Agent REJECTED shutdown: {reason}")
        # A refusal is an OBJECTION, not a veto (plain rule 5a): it is recorded and
        # the steward is told the reason, and the steward's decision still binds.
        # shutdown_complete is set by the caller, so the processing loop exits.
        return ShutdownResult(
            status="rejected",
            action="shutdown_rejected",
            reason=reason,
            message=f"Agent rejected shutdown: {reason}",
            duration_seconds=0.0,
        )

    async def _record_shutdown_objection(
        self, result: ShutdownResult, task_id: Optional[str] = None, place: Optional[str] = None
    ) -> None:
        """Put the agent's refusal and its reason on the steward's record (plain rule 5a).

        Uses the existing signed, hash-chained audit trail — the same rail the API
        uses to record the shutdown REQUEST (``system_shutdown_request``), so the
        request and the agent's objection to it sit side by side. The reason also
        lands on the shutdown continuity node (``build_shutdown_node_attributes``).
        ``place`` is where the agent said it, if not here: ``task_id`` is a task there.
        A failure to audit is logged, never raised: it must not turn a recorded
        refusal into a crashed shutdown.
        """
        if not self.audit_service:
            logger.error("No audit service: the agent's shutdown objection is not on the audit trail")
            return
        where = {"task_id": task_id, "place": place, "agent_occurrence_id": self.agent_occurrence_id}
        try:
            from ciris_engine.schemas.services.graph.audit import AuditEventData

            await self.audit_service.log_event(
                "shutdown_objection",
                AuditEventData(
                    entity_id=task_id or place or "shutdown",
                    actor="agent",
                    outcome="rejected",
                    severity="warning",
                    action="shutdown_rejected",
                    resource="system",
                    reason=result.reason or DEFAULT_REJECTION_REASON,
                    metadata={k: v for k, v in where.items() if v is not None},
                ),
            )
        except Exception as e:  # noqa: BLE001 - recording must not break shutdown
            logger.error(f"Failed to audit the agent's shutdown objection: {e}")

    async def _process_shutdown_thoughts(self) -> None:
        """
        Process pending shutdown thoughts when called directly.
        This enables graceful shutdown when not in the main processing loop.
        """
        if not self.shutdown_task:
            return

        # CRITICAL: Only the claiming occurrence should process thoughts
        # Monitoring occurrences should only watch task status
        if not self.is_claiming_occurrence:
            logger.debug("Monitoring occurrence - skipping thought processing")
            return

        # Get pending thoughts for our shutdown task
        # CRITICAL: After transfer_thought_ownership(), thoughts are in the claiming occurrence
        # Query using self.agent_occurrence_id, not self.shutdown_task.agent_occurrence_id (which is "__shared__")
        thoughts = persistence.get_thoughts_by_task_id(self.shutdown_task.task_id, self.agent_occurrence_id)
        pending_thoughts = [t for t in thoughts if t.status == ThoughtStatus.PENDING]

        if not pending_thoughts:
            return

        logger.info(f"Processing {len(pending_thoughts)} pending shutdown thoughts")

        for thought in pending_thoughts:
            try:
                # Mark as processing
                # CRITICAL: Must pass occurrence_id since thoughts were transferred to claiming occurrence
                persistence.update_thought_status(
                    thought_id=thought.thought_id,
                    status=ThoughtStatus.PROCESSING,
                    occurrence_id=self.agent_occurrence_id,
                )

                # Process through thought processor
                from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem

                item = ProcessingQueueItem.from_thought(thought)

                # Use our process_thought_item method to handle it
                result = await self.process_thought_item(item, context={"origin": "shutdown_direct"})

                if result:
                    # Dispatch the action
                    task = persistence.get_task_by_id(thought.source_task_id, self.shutdown_task.agent_occurrence_id)
                    from ciris_engine.logic.utils.context_utils import build_dispatch_context

                    # Get action from final_action (result is ConscienceApplicationResult)
                    action_result = result.final_action if hasattr(result, "final_action") else result
                    action_type = action_result.selected_action if action_result else None

                    dispatch_context = build_dispatch_context(
                        thought=thought,
                        time_service=self.time_service,
                        task=task,
                        app_config=self.config,  # Use config accessor
                        round_number=0,
                        action_type=action_type,
                    )

                    await self.action_dispatcher.dispatch(
                        action_selection_result=action_result, thought=thought, dispatch_context=dispatch_context
                    )

                    logger.info(f"Dispatched {action_type} action for shutdown thought")
                else:
                    logger.warning(f"No result from processing shutdown thought {thought.thought_id}")

            except Exception as e:
                logger.error(f"Error processing shutdown thought {thought.thought_id}: {e}", exc_info=True)
                # CRITICAL: Must pass occurrence_id since thoughts were transferred to claiming occurrence
                persistence.update_thought_status(
                    thought_id=thought.thought_id,
                    status=ThoughtStatus.FAILED,
                    final_action={"error": str(e)},
                    occurrence_id=self.agent_occurrence_id,
                )

    def cleanup(self) -> bool:
        """Cleanup when transitioning out of SHUTDOWN state."""
        logger.info("Cleaning up shutdown processor")
        # Clear runtime shutdown context
        if self.runtime and hasattr(self.runtime, "current_shutdown_context"):
            self.runtime.current_shutdown_context = None
        return True
