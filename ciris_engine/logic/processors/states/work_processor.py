"""
Work processor handling normal task and thought processing.
Enhanced with proper context building and service passing.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ciris_engine.logic.utils.jsondict_helpers import get_int
from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.logic.processors.core.thought_processor import ThoughtProcessor
    from ciris_engine.logic.infrastructure.handlers.action_dispatcher import ActionDispatcher

from ciris_engine.logic import persistence
from ciris_engine.logic.processors.core.base_processor import BaseProcessor
from ciris_engine.logic.processors.support.task_manager import TaskManager
from ciris_engine.logic.processors.support.thought_manager import ThoughtManager
from ciris_engine.logic.services.infrastructure.resource_monitor.pressure import pressure_gate_of

# ServiceProtocol import removed - processors aren't services
from ciris_engine.logic.utils.context_utils import build_dispatch_context
from ciris_engine.logic.utils.round_timing import RoundPhase, format_phase_totals, round_phase_timer, timed_phase
from ciris_engine.schemas.processors.results import WorkResult
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.enums import ServiceType, TaskStatus, ThoughtStatus
from ciris_engine.schemas.runtime.models import Task
from ciris_engine.schemas.services.budget_envelope import PROPOSAL_TICKET_STATUS
from ciris_engine.schemas.services.resources_core import ResourceAction

logger = logging.getLogger(__name__)

#: Tasks handled by their own processors; a failed thought never closes them here.
_TASKS_NOT_CLOSED_ON_FAILURE = frozenset({"WAKEUP_ROOT", "SYSTEM_TASK"})

#: Provider fault codes (``llm_service._root_provider_fault``) that the
#: failed-task notice names. Any other code keeps the generic notice.
_FAULT_NOTICE_KEYS = {
    "insufficient_quota": "agent.error_llm_out_of_credit",
    "invalid_api_key": "agent.error_llm_key_rejected",
    "model_not_found": "agent.error_llm_model_not_found",
    "rate_limited": "agent.error_llm_rate_limited",
    "policy_blocked": "agent.error_llm_policy_blocked",
    # Provider spending limits (#1366 item 20), by OpenRouter's limit_source.
    "in_flight_budget": "agent.error_llm_in_flight_budget",
    "request_too_large": "agent.error_llm_request_too_large",
    "key_limit": "agent.error_llm_key_limit",
    "budget_limit": "agent.error_llm_budget_limit",
}


class WorkProcessor(BaseProcessor):
    """Handles the WORK state for normal task/thought processing."""

    def __init__(
        self,
        config_accessor: Any,  # ConfigAccessor
        thought_processor: "ThoughtProcessor",
        action_dispatcher: "ActionDispatcher",
        services: Any,  # JSONDict - using Any to avoid circular import issues
        startup_channel_id: Optional[str] = None,
        agent_occurrence_id: str = "default",
        **kwargs: Any,
    ) -> None:
        """Initialize work processor."""
        self.startup_channel_id = startup_channel_id
        self.agent_occurrence_id = agent_occurrence_id
        super().__init__(config_accessor, thought_processor, action_dispatcher, services, **kwargs)

        workflow_config = getattr(self.config, "workflow", None)
        if workflow_config:
            max_active_tasks = getattr(workflow_config, "max_active_tasks", 10)
            max_active_thoughts = getattr(workflow_config, "max_active_thoughts", 50)
        else:
            max_active_tasks = 10
            max_active_thoughts = 50

        # Direct attribute access for type safety
        time_service = services.time_service
        if not time_service:
            raise ValueError("time_service is required in services")

        from typing import cast

        from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol

        self.time_service = cast(TimeServiceProtocol, time_service)
        self.task_manager = TaskManager(
            max_active_tasks=max_active_tasks,
            time_service=self.time_service,
            agent_occurrence_id=self.agent_occurrence_id,
        )
        self.thought_manager = ThoughtManager(
            time_service=self.time_service,
            max_active_thoughts=max_active_thoughts,
            default_channel_id=self.startup_channel_id,
            agent_occurrence_id=self.agent_occurrence_id,
        )
        self.last_activity_time = self.time_service.now()
        self.idle_rounds = 0
        # Admission counters at the previous round line (the line reports deltas).
        self._admitted_seen = 0
        self._refused_seen = 0

    async def _admit_new_work(self) -> Tuple[int, int]:
        """Phases 0 and 1 -- take on new work -- within the admission headroom.

        Admission control. With no headroom under the active-thought ceiling
        (or SHED held by another resource) nothing new is taken on: no shared
        ticket is claimed (a pressured occurrence must not take work a healthy
        peer could do), no continuation task is created, and queued tasks stay
        PENDING. Tasks already active keep generating and processing their
        thoughts, so in-flight work finishes and the pressure can drain. With
        some headroom, at most that many tasks are activated: only the excess
        waits.

        Returns (tickets_discovered, tasks_activated).
        """
        headroom: Optional[int] = None
        gate = pressure_gate_of(self.resource_monitor)
        if gate is not None:
            headroom = gate.activation_headroom()
            if headroom == 0:
                gate.note_shed_round()
                logger.debug(
                    "Phases 0-1 skipped: no admission headroom (shed: %s)",
                    ", ".join(gate.resources(ResourceAction.SHED)) or "at the active-thought ceiling",
                )
                return 0, 0

        # Phase 0: Ticket discovery (claims shared tickets, creates tasks for incomplete tickets)
        logger.debug("Phase 0: Discovering incomplete tickets...")
        tickets_discovered = await self._discover_incomplete_tickets()
        logger.debug(f"Discovered {tickets_discovered} incomplete tickets")

        # Phase 1: Task activation
        logger.debug("Phase 1: Activating pending tasks...")
        activated = (
            self.task_manager.activate_pending_tasks()
            if headroom is None
            else self.task_manager.activate_pending_tasks(limit=headroom)
        )
        return tickets_discovered, activated

    def get_supported_states(self) -> List[AgentState]:
        """Work processor handles WORK and PLAY states."""
        return [AgentState.WORK, AgentState.PLAY]

    async def can_process(self, state: AgentState) -> bool:
        """Check if we can process the given state."""
        return state in self.get_supported_states()

    async def process(self, round_number: int) -> WorkResult:
        """Execute one round of work processing."""
        logger.debug(f"WorkProcessor.process called for round {round_number}")
        start_time = self.time_service.now()

        round_metrics: JSONDict = {
            "round_number": round_number,
            "tasks_activated": 0,
            "thoughts_generated": 0,
            "thoughts_processed": 0,
            "errors": 0,
            "was_idle": False,
        }

        try:
            # Phases 0-1: take on new work (ticket discovery, task activation) -- gated by SHED
            _tickets_discovered, activated = await self._admit_new_work()
            logger.debug(f"Activated {activated} tasks")
            round_metrics["tasks_activated"] = activated

            # Phase 2: Seed thought generation
            logger.debug("Phase 2: Generating seed thoughts...")
            tasks_needing_seed = self.task_manager.get_tasks_needing_seed()
            logger.debug(f"Found {len(tasks_needing_seed)} tasks needing seed thoughts")
            generated = self.thought_manager.generate_seed_thoughts(tasks_needing_seed, round_number)
            logger.debug(f"Generated {generated} seed thoughts")
            round_metrics["thoughts_generated"] = generated

            # Phase 2.5: Recovery thought generation for tasks with updated info but no active thoughts
            logger.debug("Phase 2.5: Generating recovery thoughts...")
            tasks_needing_recovery = self.task_manager.get_tasks_needing_recovery()
            if tasks_needing_recovery:
                logger.info(f"[RECOVERY] Found {len(tasks_needing_recovery)} tasks needing recovery thoughts")
                recovery_generated = self.thought_manager.generate_recovery_thoughts(
                    tasks_needing_recovery, round_number
                )
                logger.debug(f"Generated {recovery_generated} recovery thoughts")
                # Add recovery thoughts to total (generated was set on line 121)
                round_metrics["thoughts_generated"] = generated + recovery_generated

            # Phase 2.6: a message that arrived while the agent was refusing a task
            # gets its own task — the refusal is never rewritten (#1250).
            self.task_manager.requeue_updates_from_rejected_tasks()

            # Phase 3: Populate processing queue
            logger.debug("Phase 3: Populating processing queue...")
            queue_size = self.thought_manager.populate_queue(round_number)
            logger.debug(f"Queue size after population: {queue_size}")
            round_metrics["queued"] = queue_size

            if queue_size > 0:
                # Phase 4: Process thought batch
                logger.debug("Phase 4: Processing thought batch...")
                batch = self.thought_manager.get_queue_batch()
                logger.debug(f"Got batch of {len(batch)} thoughts to process")
                processed = await self._process_batch(batch, round_number)
                logger.debug(f"Processed {processed} thoughts")
                round_metrics["thoughts_processed"] = processed

                # Update activity tracking
                self.last_activity_time = start_time
                self.idle_rounds = 0
                round_metrics["was_idle"] = False
            else:
                # Idle mode is disabled - no automatic transitions.
                round_metrics["was_idle"] = True

            # Update metrics
            self.metrics.rounds_completed += 1

        except Exception as e:
            logger.error(f"Error in work round {round_number}: {e}", exc_info=True)
            errors = get_int(round_metrics, "errors", 0)
            round_metrics["errors"] = errors + 1
            self.metrics.errors += 1

        # Calculate round duration
        end_time = self.time_service.now()
        duration = (end_time - start_time).total_seconds()
        round_metrics["duration_seconds"] = duration

        # Only log at INFO level if work was actually done
        thoughts_processed = get_int(round_metrics, "thoughts_processed", 0)
        tasks_activated = get_int(round_metrics, "tasks_activated", 0)
        gate = pressure_gate_of(self.resource_monitor)
        if gate is not None:
            gate.note_round(thoughts_processed, duration)
        if thoughts_processed > 0 or tasks_activated > 0:
            self._log_round(round_number, thoughts_processed, duration, get_int(round_metrics, "queued", 0))
        else:
            round_phase_timer.drain()  # an idle round's stray samples belong to no round
            logger.debug(f"Work round {round_number}: idle (no pending work)")

        return WorkResult(
            tasks_processed=round_metrics.get("tasks_activated", 0),
            thoughts_processed=round_metrics.get("thoughts_processed", 0),
            errors=round_metrics.get("errors", 0),
            duration_seconds=duration,
        )

    def _log_round(self, round_number: int, thoughts: int, duration: float, queued: int) -> None:
        """One line per work round: where its time went, and the pressure it ran under.

        Phase totals are thought-seconds (see round_timing): compare a phase's
        per-thought share across rounds; one that climbs while the batch size
        holds is the one growing with accumulated state.
        """
        totals, loop_lag = round_phase_timer.drain()
        parts = [
            f"Work round {round_number}: completed ({thoughts} thoughts, {duration:.2f}s)",
            f"phases {format_phase_totals(totals)}",
            f"loop lag max {loop_lag:.2f}s",
        ]
        monitor = self.resource_monitor
        snapshot = getattr(monitor, "snapshot", None)
        gate = pressure_gate_of(monitor)
        if snapshot is not None and gate is not None:
            levels = monitor.get_pressure_levels() if hasattr(monitor, "get_pressure_levels") else {}
            adm = gate.admission
            parts.append(
                f"thoughts_active {snapshot.thoughts_active} (live {adm.estimate}/{adm.ceiling}), queued {queued}, "
                f"cpu {snapshot.cpu_average_1m}% (1m), rss {snapshot.memory_mb}MB"
            )
            parts.append(
                "pressure "
                + (", ".join(f"{name}={level.value}" for name, level in sorted(levels.items())) or "normal")
                + f"; throttle [{', '.join(gate.resources(ResourceAction.THROTTLE))}]"
                + f" shed [{', '.join(gate.resources(ResourceAction.SHED))}]"
            )
            drain = f"{adm.drain_per_second:.2f}/s" if adm.drain_per_second else "unmeasured"
            parts.append(
                f"admission admitted {adm.admitted_total - getattr(self, '_admitted_seen', 0)} refused "
                f"{adm.refused_total - getattr(self, '_refused_seen', 0)} since last round, drain {drain}, "
                f"Retry-After {adm.retry_after()}s"
            )
            self._admitted_seen, self._refused_seen = adm.admitted_total, adm.refused_total
        logger.info(" | ".join(parts))

    async def _process_batch(self, batch: List[Any], round_number: int) -> int:
        """Process a batch of thoughts in PARALLEL using asyncio.gather."""
        import asyncio

        if not batch:
            return 0

        logger.info(f"[BATCH] Processing {len(batch)} thoughts in PARALLEL")

        batch = self.thought_manager.mark_thoughts_processing(batch, round_number)
        if not batch:
            logger.warning("No thoughts could be marked as PROCESSING")
            return 0

        # Create tasks for parallel execution
        tasks = [self._process_single_thought(item) for item in batch]

        # Execute all thoughts in parallel
        results = await asyncio.gather(*tasks, return_exceptions=True)

        processed_count = 0
        for item, result in zip(batch, results):
            try:
                if isinstance(result, Exception):
                    logger.error(f"Error processing thought {item.thought_id}: {result}", exc_info=True)
                    await self._fail_thought(item, str(result))
                else:
                    processed_count += 1
                    if result is None:
                        logger.debug(f"Thought {item.thought_id} was re-queued")
                    else:
                        await self._dispatch_thought_result(item, result)
            except Exception as e:
                logger.error(f"Error handling result for thought {item.thought_id}: {e}", exc_info=True)
                await self._fail_thought(item, str(e))

        logger.info(f"[BATCH] Completed {processed_count}/{len(batch)} thoughts")
        return processed_count

    async def _process_single_thought(self, item: Any) -> Any:
        """Process a single thought item."""
        return await self.process_thought_item(item)

    async def _dispatch_thought_result(self, item: Any, result: Any) -> None:
        """Dispatch the result of thought processing."""
        thought_id = item.thought_id

        # Extract action from ConscienceApplicationResult if needed
        action_result = result.final_action if hasattr(result, "final_action") else result
        selected_action = action_result.selected_action if hasattr(action_result, "selected_action") else "unknown"

        logger.debug(f"Dispatching action {selected_action} for thought {thought_id}")

        thought_obj = await persistence.async_get_thought_by_id(thought_id, self.agent_occurrence_id)
        if not thought_obj:
            logger.error(f"Could not retrieve thought {thought_id} for dispatch")
            return

        task = persistence.get_task_by_id(item.source_task_id, self.agent_occurrence_id)
        dispatch_context = build_dispatch_context(
            thought=thought_obj,
            time_service=self.time_service,
            task=task,
            app_config=self.config,
            round_number=getattr(item, "round_number", 0),
            extra_context=getattr(item, "initial_context", {}),
            action_type=selected_action if result else None,
        )

        try:
            with timed_phase(RoundPhase.DISPATCH):
                await self.dispatch_action(result, thought_obj, dispatch_context.model_dump())
        except Exception as e:
            logger.error(f"Error dispatching action for thought {thought_id}: {e}")
            self._mark_thought_failed(thought_id, f"Dispatch failed: {str(e)}")

    def _mark_thought_failed(self, thought_id: str, error: str) -> None:
        """Mark a thought as failed."""
        persistence.update_thought_status(
            thought_id=thought_id, status=ThoughtStatus.FAILED, final_action={"error": error}
        )

    async def _fail_thought(self, item: Any, error: str) -> None:
        """Mark a thought FAILED, and close its task if nothing else can answer it."""
        self._mark_thought_failed(item.thought_id, error)
        source_task_id = getattr(item, "source_task_id", None)
        if source_task_id:
            await self._close_task_left_without_thoughts(str(source_task_id), item.thought_id, error)

    async def _close_task_left_without_thoughts(self, task_id: str, thought_id: str, error: str) -> None:
        """A task whose last live thought failed must not stay ACTIVE (CIRISAgent#1264).

        Nothing re-seeds an ACTIVE task once it has thoughts, so a task whose only
        live thought raised (a DMA that exhausted its LLM retries, say) sat ACTIVE
        with no work: no reply, no completion, and an interact() caller waiting out
        its whole window for an answer that could never come. The task is marked
        FAILED, and the channel is told unless the task already spoke. The notice is
        sent under this task's scope, so the API adapter hands it only to a request
        this task owns, never to the next request on the channel.
        """
        task = persistence.get_task_by_id(task_id, self.agent_occurrence_id)
        if task is None or task.status not in (TaskStatus.ACTIVE, TaskStatus.PENDING):
            return
        if task.task_id in _TASKS_NOT_CLOSED_ON_FAILURE or task.parent_task_id == "WAKEUP_ROOT":
            return
        thoughts = persistence.get_thoughts_by_task_id(task_id, self.agent_occurrence_id)
        if any(t.status in (ThoughtStatus.PENDING, ThoughtStatus.PROCESSING) for t in thoughts):
            return  # another thought is still live and can answer

        persistence.update_task_status(task_id, TaskStatus.FAILED, self.agent_occurrence_id)
        logger.warning(
            "Task %s FAILED: its last live thought %s failed (%s); no thought is left to answer it",
            task_id,
            thought_id,
            error[:200],
        )

        already_spoke = any(
            t.final_action is not None and str(t.final_action.action_type).lower() == "speak" for t in thoughts
        )
        if already_spoke:
            return
        await self._notify_task_failed(task, thought_id)

    async def _notify_task_failed(self, task: Task, thought_id: str) -> None:
        """Tell the task's channel the request could not be processed (best-effort)."""
        bus = getattr(self.services, "communication_bus", None)
        channel_id = task.channel_id
        if bus is None or not channel_id or channel_id.startswith("__") or channel_id == "system":
            return
        from ciris_engine.logic.infrastructure.authorization.reasoning_scope import reasoning_scope

        # CC 4.2.1.1: the notice is the agent speaking, from outside the act gate.
        from ciris_engine.logic.utils.halt_latch import refuse_agent_send_under_halt
        from ciris_engine.logic.utils.localization import get_preferred_language, get_string
        from ciris_engine.schemas.runtime.accord_halt import AgentSendSurface

        if await refuse_agent_send_under_halt(AgentSendSurface.TASK_FAILURE_NOTICE, channel_id):
            return

        message = get_string(get_preferred_language(), self._task_failure_message_key())
        try:
            with reasoning_scope(task_id=task.task_id, thought_id=thought_id, phase="task_failure_notice"):
                await bus.send_message_sync(channel_id=channel_id, content=message, handler_name="WorkProcessor")
        except Exception as e:  # noqa: BLE001 - the task is already FAILED; the notice is best-effort
            logger.warning("Could not notify channel %s that task %s failed: %s", channel_id, task.task_id, e)

    def _task_failure_message_key(self) -> str:
        """The notice for a failed task: the provider's reason when it gave one we can name.

        A billing refusal, a rejected key or an unknown model all used to reach
        the user as "I encountered an issue processing your request", which sends
        them to retry something that cannot work. The reason is the provider's
        structured fault code, recorded by the LLM service and only while no call
        has succeeded since (``live_fault_code``). Anything else keeps the
        generic notice.
        """
        for code in self._live_llm_fault_codes():
            key = _FAULT_NOTICE_KEYS.get(code)
            if key:
                return key
        return "agent.error_generic"

    def _live_llm_fault_codes(self) -> List[str]:
        registry = getattr(self, "service_registry", None)
        codes: List[str] = []
        try:
            providers = registry._services.get(ServiceType.LLM, []) if registry is not None else []
            if not isinstance(providers, (list, tuple)):
                return []
            for sp in providers:
                service = getattr(sp, "instance", sp)
                reader = getattr(service, "live_fault_code", None)
                code = reader() if callable(reader) else ""
                if isinstance(code, str) and code:
                    codes.append(code)
        except Exception:  # noqa: BLE001 - the notice must still go out, generic if need be
            return []
        return codes

    def _should_skip_ticket_by_status(self, ticket_status: str) -> bool:
        """Check if ticket should be skipped based on status.

        Note (#938): agent-created *proposals* ride ``blocked`` — the persist
        substrate's ticket-status enum is closed, so there is no ``proposed``
        variant to add without a CIRISPersist change. ``blocked`` is already
        skipped here and is not listed by either discovery query, which is what
        makes "a proposal never becomes an executing task" hold. Do not remove
        ``blocked`` from this list without re-reading
        ``ciris_engine/schemas/services/budget_envelope.py``.
        """
        return ticket_status in [
            PROPOSAL_TICKET_STATUS,  # == "blocked"; proposals awaiting human approval
            "deferred",
            "completed",
            "failed",
            "cancelled",
        ]

    def _attempt_claim_pending_ticket(self, ticket: Dict[str, Any]) -> bool:
        """Attempt to atomically claim a pending ticket.

        Args:
            ticket: Ticket dictionary

        Returns:
            True if claim succeeded, False otherwise
        """
        from ciris_engine.logic.persistence.models.tickets import update_ticket_status

        ticket_id = ticket.get("ticket_id")
        if not ticket_id:
            return False

        # Only claim tickets with agent_occurrence_id="__shared__"
        if ticket.get("agent_occurrence_id") != "__shared__":
            logger.debug(f"Ticket {ticket_id} not shared, skipping claim attempt")
            return False

        # Skip tickets with certain statuses
        if self._should_skip_ticket_by_status(ticket.get("status", "")):
            logger.debug(f"Ticket {ticket_id} has status {ticket.get('status')}, skipping")
            return False

        # Atomic claiming: only update if ticket is still __shared__
        success = update_ticket_status(
            ticket_id,
            "assigned",
            notes=f"Claimed by occurrence {self.agent_occurrence_id}",
            agent_occurrence_id=self.agent_occurrence_id,
            require_current_occurrence_id="__shared__",
        )

        if not success:
            logger.debug(f"Failed to claim ticket {ticket_id} (already claimed by another occurrence)")
            return False

        return True

    def _create_seed_task_for_ticket(self, ticket: Dict[str, Any]) -> bool:
        """Create seed task for newly claimed ticket.

        Args:
            ticket: Ticket dictionary

        Returns:
            True if task creation succeeded, False otherwise
        """
        # Routed through persist substrate (CIRISAgent#763); ticket-context
        # carry-through happens via task.context.__agent_ticket__ which the
        # migrated _task_to_persist_payload mirrors into context_json.
        import json
        import uuid

        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        ticket_id = ticket.get("ticket_id")
        if not ticket_id:
            return False

        task_id = f"TICKET-{ticket_id}-{self.time_service.now().strftime('%Y%m%d%H%M%S')}"
        ticket_metadata = ticket.get("metadata", {})
        ticket_sop = ticket.get("sop", "UNKNOWN")
        current_stage = ticket_metadata.get("current_stage", "starting")

        ticket_context_payload = {
            "ticket_id": ticket_id,
            "ticket_sop": ticket_sop,
            "ticket_type": ticket.get("ticket_type"),
            "ticket_status": "assigned",
            "ticket_metadata": ticket_metadata,
            "ticket_priority": ticket.get("priority", 5),
            "ticket_email": ticket.get("email"),
            "ticket_user_identifier": ticket.get("user_identifier"),
            "is_ticket_task": True,
            # Required TaskContext fields synthesized so downstream readers
            # that load the row via map_row_to_task get a valid context.
            "correlation_id": str(uuid.uuid4()),
            "channel_id": self.startup_channel_id or "ticket_processing",
            "agent_occurrence_id": self.agent_occurrence_id,
        }

        now = self.time_service.now().isoformat()
        payload = {
            "task_id": task_id,
            "channel_id": self.startup_channel_id or "ticket_processing",
            "agent_occurrence_id": self.agent_occurrence_id,
            "description": f"Process ticket {ticket_id} (SOP: {ticket_sop}, Stage: {current_stage})",
            "status": TaskStatus.PENDING.value,
            "priority": ticket.get("priority", 5),
            "created_at": now,
            "updated_at": now,
            "parent_task_id": None,
            "context": ticket_context_payload,
        }

        try:
            engine = get_persist_engine()
            if engine is None:
                logger.error(f"Failed to create task {task_id}: persist engine not initialized")
                return False
            engine.task_upsert(json.dumps(payload))
            logger.info(f"Claimed ticket {ticket_id} and created seed task {task_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to create task {task_id}: {e}")
            return False

    def _should_process_ticket_for_continuation(self, ticket: Dict[str, Any]) -> bool:
        """Check if ticket should be processed for continuation task creation.

        Args:
            ticket: Ticket dictionary

        Returns:
            True if ticket should be processed, False otherwise
        """
        ticket_id = ticket.get("ticket_id")
        if not ticket_id:
            return False

        # Only process tickets assigned to this occurrence
        if ticket.get("agent_occurrence_id") != self.agent_occurrence_id:
            logger.debug(f"Ticket {ticket_id} assigned to different occurrence, skipping")
            return False

        # Skip if ticket has become BLOCKED or DEFERRED
        if self._should_skip_ticket_by_status(ticket.get("status", "")):
            logger.debug(f"Ticket {ticket_id} is {ticket.get('status')}, skipping task creation")
            return False

        return True

    def _has_existing_task_for_ticket(self, ticket_id: str) -> bool:
        """Check if there's already a pending or active task for this ticket.

        Args:
            ticket_id: Ticket ID

        Returns:
            True if task exists, False otherwise
        """
        # Routed through persist substrate (CIRISAgent#763); paginate
        # PENDING + ACTIVE tasks for the occurrence and prefix-match on
        # task_id. Persist's `task_list` filter is equality-only, so the
        # `LIKE TICKET-<id>-%` prefix match happens client-side here.
        from ciris_engine.logic.persistence.models.tasks import get_tasks_by_status

        task_prefix = f"TICKET-{ticket_id}-"

        try:
            for status in (TaskStatus.PENDING, TaskStatus.ACTIVE):
                tasks = get_tasks_by_status(status, self.agent_occurrence_id)
                if any(t.task_id.startswith(task_prefix) for t in tasks):
                    logger.debug(f"Ticket {ticket_id} already has pending/active task, skipping")
                    return True
            return False
        except Exception as e:
            logger.warning(f"Failed to check for existing tasks for ticket {ticket_id}: {e}")
            return False

    def _is_ticket_deferred(self, ticket_metadata: Dict[str, Any], ticket_id: str) -> bool:
        """Check if ticket is deferred.

        Args:
            ticket_metadata: Ticket metadata dictionary
            ticket_id: Ticket ID for logging

        Returns:
            True if ticket is deferred, False otherwise
        """
        from datetime import datetime, timezone

        # Check for deferral until specific time
        deferred_until_str = ticket_metadata.get("deferred_until")
        if deferred_until_str:
            try:
                # Ensure we have a string before calling fromisoformat
                if isinstance(deferred_until_str, str):
                    deferred_until = datetime.fromisoformat(deferred_until_str)
                    if deferred_until > datetime.now(timezone.utc):
                        logger.debug(f"Ticket {ticket_id} deferred until {deferred_until_str}, skipping")
                        return True
                else:
                    logger.warning(f"Invalid deferred_until type for ticket {ticket_id}: {type(deferred_until_str)}")
            except (ValueError, TypeError):
                logger.warning(f"Invalid deferred_until format for ticket {ticket_id}: {deferred_until_str}")

        # Check for awaiting human response
        if ticket_metadata.get("awaiting_human_response"):
            logger.debug(f"Ticket {ticket_id} awaiting human response, skipping")
            return True

        return False

    def _create_continuation_task_for_ticket(self, ticket: Dict[str, Any]) -> bool:
        """Create continuation task for active ticket.

        Args:
            ticket: Ticket dictionary

        Returns:
            True if task creation succeeded, False otherwise
        """
        # Routed through persist substrate (CIRISAgent#763).
        import json
        import uuid

        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        ticket_id = ticket.get("ticket_id")
        if not ticket_id:
            return False

        ticket_metadata = ticket.get("metadata", {})
        ticket_sop = ticket.get("sop", "UNKNOWN")
        current_stage = ticket_metadata.get("current_stage", "unknown")
        ticket_status = ticket.get("status", "")

        continuation_task_id = f"TICKET-{ticket_id}-{self.time_service.now().strftime('%Y%m%d%H%M%S')}"
        ticket_channel_id = self.startup_channel_id or "ticket_processing"

        ticket_context_payload = {
            "channel_id": ticket_channel_id,
            "ticket_id": ticket_id,
            "ticket_sop": ticket_sop,
            "ticket_type": ticket.get("ticket_type"),
            "ticket_status": ticket_status,
            "ticket_metadata": ticket_metadata,
            "ticket_priority": ticket.get("priority", 5),
            "ticket_email": ticket.get("email"),
            "ticket_user_identifier": ticket.get("user_identifier"),
            "is_ticket_task": True,
            "correlation_id": str(uuid.uuid4()),
            "agent_occurrence_id": self.agent_occurrence_id,
        }

        now = self.time_service.now().isoformat()
        payload = {
            "task_id": continuation_task_id,
            "channel_id": ticket_channel_id,
            "agent_occurrence_id": self.agent_occurrence_id,
            "description": f"Continue ticket {ticket_id} (SOP: {ticket_sop}, Stage: {current_stage})",
            "status": TaskStatus.PENDING.value,
            "priority": ticket.get("priority", 5),
            "created_at": now,
            "updated_at": now,
            "parent_task_id": None,
            "context": ticket_context_payload,
        }

        try:
            engine = get_persist_engine()
            if engine is None:
                logger.error(
                    f"Failed to create continuation task {continuation_task_id}: persist engine not initialized"
                )
                return False
            engine.task_upsert(json.dumps(payload))
            logger.info(f"Created continuation task {continuation_task_id} for ticket {ticket_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to create continuation task {continuation_task_id}: {e}")
            return False

    async def _discover_incomplete_tickets(self) -> int:
        """Discover incomplete tickets and create tasks for them.

        Two-phase discovery for multi-occurrence coordination:
        1. Phase 1: Atomically claim PENDING tickets with agent_occurrence_id="__shared__"
        2. Phase 2: Create continuation tasks for ASSIGNED/IN_PROGRESS tickets

        Returns:
            Number of tasks created for tickets
        """
        from ciris_engine.logic.persistence.models.tickets import list_tickets

        tasks_created = 0

        try:
            # Phase 1: Claim PENDING tickets with __shared__
            tasks_created += await self._process_pending_tickets()

            # Phase 2: Create continuation tasks for ASSIGNED/IN_PROGRESS tickets
            tasks_created += await self._process_active_tickets()

            if tasks_created > 0:
                logger.info(f"Ticket discovery: created {tasks_created} tasks (claimed + continued)")

        except Exception as e:
            logger.error(f"Error discovering incomplete tickets: {e}", exc_info=True)

        return tasks_created

    async def _process_pending_tickets(self) -> int:
        """Process PENDING tickets and claim them atomically.

        Returns:
            Number of tasks created
        """
        from ciris_engine.logic.persistence.models.tickets import list_tickets

        tasks_created = 0
        # Beside the event loop, here and below: every round looks, and a busy store answers late (12-25: 35 s).
        pending_tickets = await asyncio.to_thread(list_tickets, status="pending")

        for ticket in pending_tickets:
            # Attempt to claim the ticket
            if not self._attempt_claim_pending_ticket(ticket):
                continue

            # Create seed task for newly claimed ticket
            if self._create_seed_task_for_ticket(ticket):
                tasks_created += 1
            else:
                ticket_id = ticket.get("ticket_id", "unknown")
                logger.warning(f"Claimed ticket {ticket_id} but failed to create task")

        return tasks_created

    async def _process_active_tickets(self) -> int:
        """Process ASSIGNED/IN_PROGRESS tickets and create continuation tasks.

        Returns:
            Number of tasks created
        """
        from ciris_engine.logic.persistence.models.tickets import list_tickets

        tasks_created = 0
        assigned_tickets = await asyncio.to_thread(list_tickets, status="assigned")
        in_progress_tickets = await asyncio.to_thread(list_tickets, status="in_progress")
        active_tickets = assigned_tickets + in_progress_tickets

        for ticket in active_tickets:
            ticket_id = ticket.get("ticket_id")
            if not ticket_id:
                continue

            # Check if ticket should be processed
            if not self._should_process_ticket_for_continuation(ticket):
                continue

            # Check for existing tasks
            if self._has_existing_task_for_ticket(ticket_id):
                continue

            # Check for deferral
            ticket_metadata = ticket.get("metadata", {})
            if self._is_ticket_deferred(ticket_metadata, ticket_id):
                continue

            # Create continuation task
            if self._create_continuation_task_for_ticket(ticket):
                tasks_created += 1
            else:
                logger.warning(f"Failed to create continuation task for ticket {ticket_id}")

        return tasks_created

    def get_idle_duration(self) -> float:
        """Get duration in seconds since last activity."""
        return (self.time_service.now() - self.last_activity_time).total_seconds()

    def should_transition_to_dream(self) -> bool:
        """
        Check if we should recommend transitioning to DREAM state.

        DISABLED: Idle mode transitions are disabled.

        Returns:
            Always returns False (idle mode disabled)
        """
        # Idle mode disabled - no automatic transitions
        return False

    # ServiceProtocol implementation
    async def start_processing(self, num_rounds: Optional[int] = None) -> None:
        """Start the work processing loop."""
        import asyncio

        round_num = 0
        self._running = True

        while self._running and (num_rounds is None or round_num < num_rounds):
            await self.process(round_num)
            round_num += 1

            if self.should_transition_to_dream():
                logger.info("Work processor recommends transitioning to DREAM state due to inactivity")
                break

            await asyncio.sleep(1)  # Brief pause between rounds

    def stop_processing(self) -> None:
        """Stop work processing and clean up resources."""
        self._running = False
        logger.info("Work processor stopped")

    def get_status(self) -> JSONDict:
        """Get current work processor status and metrics."""
        work_stats = {
            "last_activity": self.last_activity_time.isoformat(),
            "idle_duration_seconds": self.get_idle_duration(),
            "idle_rounds": self.idle_rounds,
            "active_tasks": self.task_manager.get_active_task_count(),
            "pending_tasks": self.task_manager.get_pending_task_count(),
            "pending_thoughts": self.thought_manager.get_pending_thought_count(),
            "processing_thoughts": self.thought_manager.get_processing_thought_count(),
            "total_rounds": self.metrics.rounds_completed,
            "total_processed": self.metrics.items_processed,
            "total_errors": self.metrics.errors,
        }
        return {
            "processor_type": "work",
            "supported_states": [state.value for state in self.get_supported_states()],
            "is_running": getattr(self, "_running", False),
            "work_stats": work_stats,
            "metrics": getattr(self, "metrics", {}),
            "startup_channel_id": self.startup_channel_id,
            "should_transition_to_dream": self.should_transition_to_dream(),
        }
