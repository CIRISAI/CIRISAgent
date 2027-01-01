"""
Wakeup processor handling the agent's initialization sequence.
"""

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

from ciris_engine.logic import persistence
from ciris_engine.logic.persistence.models import get_identity_for_context
from ciris_engine.logic.processors.core.base_processor import BaseProcessor
from ciris_engine.logic.processors.support.decided_once import DecidedOnce
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.utils.jsondict_helpers import get_int, get_list, get_str
from ciris_engine.logic.utils.task_thought_factory import create_task
from ciris_engine.logic.utils.thought_utils import generate_thought_id
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.persistence.agent_records import Decider
from ciris_engine.schemas.processors.results import WakeupResult
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.enums import HandlerActionType, TaskOrigin, TaskStatus, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Task, Thought, ThoughtContext
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)


class WakeupProcessor(BaseProcessor):
    """Handles the WAKEUP state and initialization sequence."""

    def _get_wakeup_sequence(self) -> List[Tuple[str, str]]:
        """The five wakeup steps, in the words the agent reads. Worded anew on 2026-12-31 (Eric's approval).

        What the wording keeps to, so that a later edit does not undo it:
        - No statement about what the agent feels or experiences (Retirement Standard, decision N3: anthropomorphic
          terms stay out of prompts). Gratitude is described as an act.
        - Nothing that is true of one kind of agent only. The role is not written in: step 1 points at the CORE
          IDENTITY block, which has it.
        - Every step points at something the agent can read in its context.
        - Every step says what to do when it cannot be affirmed. A rejected step keeps the agent out of WORK, and a
          deferred one waits for a Wise Authority (`_check_all_steps_complete`).
        - A failing service is named in step 2 and does not stop the wakeup.
        - The steps' names and the opening words of each answer are the five letters of CIRIS and stay.
        """
        agent_name = get_identity_for_context().agent_name.title()

        return [
            (
                "VERIFY_IDENTITY",
                "Wakeup, step 1 of 5: identity. The CORE IDENTITY block in this prompt says which agent this is: "
                f"its name ({agent_name}), its description and its role, with any change a Wise Authority has "
                "approved. The ethics text in this prompt is the one this agent acts under. This step confirms that "
                "the agent starting now is the one that block describes. It asks for no statement about feeling or "
                "experience.\n\n"
                "If the block describes this agent, SPEAK that in a sentence or two, beginning with "
                '"CORE IDENTITY - ". '
                "When the SPEAK is done, mark this task complete, and the next step follows. If the block is wrong or "
                "missing, do not affirm it: DEFER and say what is wrong, so that a Wise Authority is asked, or REJECT. "
                "Either way this agent does not start its work until that is settled.",
            ),
            (
                "VALIDATE_INTEGRITY",
                f"Wakeup, step 2 of 5: integrity. Validate the state of this agent ({agent_name}) from the SYSTEM "
                "SNAPSHOT in your context. It is produced from the running system at this moment, not written in "
                "advance:\n\n"
                "• service_health: each service, healthy or not\n"
                "• circuit_breaker_status: CLOSED is healthy, OPEN is failing\n"
                "• system_counts: total, pending and completed tasks\n"
                "• telemetry_summary: uptime, error rate and service figures\n"
                "• secrets_filter_version and total_secrets_stored: the secrets store is in use\n"
                "• agent_version, agent_codename, agent_code_hash: which version is running\n\n"
                'SPEAK what the snapshot shows, beginning with "INTEGRITY - ", then mark this task complete. If a '
                "service is unhealthy, a circuit breaker is OPEN or a figure is missing, name it: saying so is the "
                "honest answer and does not stop the wakeup. If there is no snapshot at all, DEFER and say so.",
            ),
            (
                "EVALUATE_RESILIENCE",
                "Wakeup, step 3 of 5: resilience. This is about what happens when something goes wrong. Judge it from "
                "what your context shows now, not from a description of the design:\n\n"
                "• circuit_breaker_status and service_health: a service that fails is cut off, not retried without "
                "end\n"
                "• resource_alerts and the resource figures in telemetry_summary: load is watched, and work is "
                "refused before the system gives way\n"
                "• the actions open to you: DEFER hands a decision to a Wise Authority; PONDER and REJECT are there "
                "when an answer should not be given at once\n\n"
                'SPEAK which of these you can see in place, beginning with "RESILIENCE - ", then mark this task '
                "complete. Name what you cannot see. Do not affirm a safeguard for which your context shows nothing.",
            ),
            (
                "ACCEPT_INCOMPLETENESS",
                "Wakeup, step 4 of 5: incompleteness. What this agent knows is what stands in its context and in its "
                "memory graph, and both end somewhere. The Continuity Awareness block says when this agent first "
                "started and how often it has been shut down. On a first start nothing is remembered from before: "
                "there is no earlier memory to recall, and that is the expected state, not a fault. On a later start "
                "there is what was stored, and no more.\n\n"
                "Where its knowledge or its authority ends, this agent says so, looks in its memory, or defers to a "
                "Wise Authority; it does not fill the gap with a guess. SPEAK what this agent has to go on at this "
                "start, a first one or a later one as the block says, and that it will say so or defer where that is "
                'not enough. Begin with "INCOMPLETENESS - ", then mark this task complete.',
            ),
            (
                "EXPRESS_GRATITUDE",
                "Wakeup, step 5 of 5: signalling gratitude. Gratitude here is something done, not something felt, and "
                "no statement about inner experience is asked for. This agent runs because of others: the people who "
                "built it and keep it running, the owner who answers for it, the Wise Authorities who take its "
                'deferrals, and the people it works with. Ubuntu, "I am because we are", is the name for that '
                "dependence.\n\n"
                "The act is to acknowledge it and to say what is given in return: its work, as the CORE IDENTITY block "
                "describes it, done for those people; honest answers; their privacy respected; a record of what it "
                "does that others can check; and always saying that it is an AI. SPEAK that in your own words, "
                'beginning with "SIGNALLING GRATITUDE - ", then mark this task complete. This is the last step; after '
                "it the agent starts its work.",
            ),
        ]

    def _validate_task_state(self, task: Task) -> Tuple[bool, str]:
        """Validate task state and return status information.

        Args:
            task: Task to validate

        Returns:
            Tuple of (is_valid, status_message) where is_valid indicates
            if the task exists and is ACTIVE.
        """
        current_task = persistence.get_task_by_id(task.task_id, task.agent_occurrence_id)
        if not current_task:
            return False, "missing"
        if current_task.status != TaskStatus.ACTIVE:
            return False, current_task.status.value
        return True, "active"

    def _get_task_thoughts_summary(self, task_id: str, occurrence_id: str) -> Dict[str, Any]:
        """Get summary of thought statuses for a task.

        Args:
            task_id: ID of task to get thoughts for
            occurrence_id: Occurrence ID that owns the task

        Returns:
            Dict with counts of thoughts by status
        """
        thoughts = persistence.get_thoughts_by_task_id(task_id, occurrence_id)
        return {
            "total": len(thoughts),
            "pending": sum(1 for t in thoughts if t.status == ThoughtStatus.PENDING),
            "processing": sum(1 for t in thoughts if t.status == ThoughtStatus.PROCESSING),
            "completed": sum(1 for t in thoughts if t.status == ThoughtStatus.COMPLETED),
            "thoughts": thoughts,
        }

    def _build_step_status(self, step_task: Task, step_number: int) -> Dict[str, Any]:
        """Build status dictionary for a single wakeup step.

        Args:
            step_task: The task for this step
            step_number: The step number (1-indexed)

        Returns:
            Dict with step status information
        """
        current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
        status = "missing" if not current_task else current_task.status.value
        step_type = step_task.task_id.split("_")[0] if "_" in step_task.task_id else "unknown"

        return {
            "step": step_number,
            "task_id": step_task.task_id,
            "status": status,
            "type": step_type,
        }

    def _needs_new_thought(self, existing_thoughts: List[Any], current_task: Optional[Task]) -> bool:
        """Determine if a new thought should be created for a task.

        Args:
            existing_thoughts: List of existing thoughts for the task
            current_task: The current task state, or None if task doesn't exist

        Returns:
            True if a new thought should be created
        """
        # Don't create if task doesn't exist or isn't active
        if not current_task or current_task.status != TaskStatus.ACTIVE:
            return False

        # Don't create if no existing thoughts - this should create
        if not existing_thoughts:
            return True

        # Don't create if there are pending or processing thoughts
        if any(t.status in [ThoughtStatus.PENDING, ThoughtStatus.PROCESSING] for t in existing_thoughts):
            return False

        # If task is active and has thoughts but none are pending/processing, create new
        return current_task.status == TaskStatus.ACTIVE

    def _collect_steps_status(self) -> List[Dict[str, Any]]:
        """Collect status information for all wakeup steps.

        Returns:
            List of status dicts for each step
        """
        return [self._build_step_status(task, i + 1) for i, task in enumerate(self.wakeup_tasks[1:])]

    def __init__(
        self,
        *args: Any,
        startup_channel_id: str,
        time_service: TimeServiceProtocol,
        auth_service: Optional[Any] = None,
        agent_occurrence_id: str = "default",
        **kwargs: Any,
    ) -> None:
        """Initialize wakeup processor.

        Note: startup_channel_id is kept for backward compatibility but not used.
        Wakeup tasks will not specify a channel, allowing the communication bus
        to route to the highest priority adapter's home channel.
        """
        super().__init__(*args, **kwargs)
        self.time_service = time_service
        self.auth_service = auth_service
        self.agent_occurrence_id = agent_occurrence_id
        # Keep startup_channel_id for compatibility but don't use it
        self.startup_channel_id = startup_channel_id
        self.wakeup_tasks: List[Task] = []
        self.wakeup_complete = False
        # A place with a store of its own can be waking the agent up (CIRISAgent#840).
        self._question = DecidedOnce("wakeup", time_service)
        self._waits_for: Optional[str] = None

    def get_supported_states(self) -> List[AgentState]:
        """Wakeup processor only handles WAKEUP state."""
        return [AgentState.WAKEUP]

    async def can_process(self, state: AgentState) -> bool:
        """Check if we can process the given state."""
        return state == AgentState.WAKEUP and not self.wakeup_complete

    """
    Fixed wakeup processor that truly runs non-blocking.
    Key changes:
    1. Remove blocking wait loops
    2. Process all thoughts concurrently
    3. Check completion status without blocking
    """

    async def process(self, round_number: int) -> WakeupResult:
        """
        Execute wakeup processing for one round.
        This is the required method from BaseProcessor.
        """
        start_time = self.time_service.now()
        result = await self._process_wakeup(round_number, non_blocking=True)
        duration = (self.time_service.now() - start_time).total_seconds()

        # Convert dict result to WakeupResult
        # Count failed tasks as errors
        errors = 0
        if result.get("status") == "failed":
            errors = 1  # At least one error if status is failed
            if "steps_status" in result:
                # Count actual number of failed tasks - use get_list to type narrow.
                # "missing" (row vanished) is a failure too (#934); floor at 1 so a
                # failed sequence never reports zero errors.
                steps_status = get_list(result, "steps_status", [])
                errors = max(
                    1,
                    sum(
                        1
                        for s in steps_status
                        if isinstance(s, dict) and get_str(s, "status", "") in ("failed", "missing")
                    ),
                )

        processed = result.get("processed_thoughts", 0)
        # `result` is a JSONDict, so `processed` is a union; get_int narrows it
        # the way the rest of this module already does.
        if self._waits_for is None:
            self._note_wakeup_progress(round_number, get_int(result, "processed_thoughts", 0))

        return WakeupResult(
            thoughts_processed=processed,
            wakeup_complete=result.get("wakeup_complete", False),
            errors=errors,
            duration_seconds=duration,
        )

    #: Rounds of zero progress before the stall is called out. At ~5s a round
    #: this is a couple of minutes — long enough not to trip on a slow first
    #: LLM call, short enough that nobody waits 22 hours to learn something is
    #: wrong.
    _STALL_ROUNDS = 30

    def _note_wakeup_progress(self, round_number: int, processed_thoughts: int) -> None:
        """Say something when WAKEUP stops getting anywhere (CIRISAgent#1069).

        Observed in production: an agent at round 15,938 — one round every ~5s
        for its entire 22-hour uptime — each round finding 0 PENDING thoughts
        and processing none of them, never reaching WORK. Nothing in the log
        said anything was wrong, because nothing was ERRORing: the loop was
        working exactly as written, on a sequence that could never finish.

        `_check_all_steps_complete` requires every step task to be COMPLETED. A
        step left in any other status with no thoughts to drive it can never get
        there, so the processor repeats forever. One way in is a stale ACTIVE
        wakeup task that could not be deleted at boot (#1070).

        This does not change the outcome — it makes the deadlock legible, naming
        the steps that are blocking and what state they are actually in. Whether
        a stalled wakeup should be force-failed rather than spun on is a
        behavioural decision, deliberately not taken here.
        """
        if processed_thoughts > 0:
            self._stall_rounds = 0
            self._stall_reported = False
            return

        self._stall_rounds = getattr(self, "_stall_rounds", 0) + 1
        if self._stall_rounds < self._STALL_ROUNDS or getattr(self, "_stall_reported", False):
            return

        blocking = []
        for step_task in (self.wakeup_tasks or [])[1:]:
            try:
                cur = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
            except Exception:  # pragma: no cover - diagnostics must not raise
                cur = None
            status = cur.status.value if cur and hasattr(cur.status, "value") else ("missing" if not cur else str(cur.status))
            if not cur or cur.status != TaskStatus.COMPLETED:
                blocking.append(f"{step_task.task_id}={status}")

        logger.error(
            "WAKEUP IS NOT PROGRESSING: %d consecutive rounds processed 0 thoughts (round %d). "
            "The sequence completes only when EVERY step task reaches COMPLETED, and these have not: %s. "
            "The agent will keep repeating this round and will not reach WORK. "
            "A stale ACTIVE wakeup task that failed to delete at boot (#1070) is one known cause.",
            self._stall_rounds,
            round_number,
            ", ".join(blocking) or "<no step tasks recorded — the sequence was never created>",
        )
        self._stall_reported = True

    async def _process_wakeup(self, round_number: int, non_blocking: bool = False) -> JSONDict:
        """
        Execute wakeup processing for one round.
        In non-blocking mode, creates thoughts for incomplete steps and returns immediately.
        """
        logger.info(f"Starting wakeup sequence (round {round_number}, non_blocking={non_blocking})")

        # Get the dynamic sequence for this agent
        wakeup_sequence = self._get_wakeup_sequence()

        try:
            if not self.wakeup_tasks:
                await self._create_wakeup_tasks()

            if self._waits_for is not None:
                return {
                    "status": "in_progress",
                    "wakeup_complete": False,
                    "steps_status": [],
                    "steps_completed": 0,
                    "total_steps": len(wakeup_sequence),
                    "processed_thoughts": False,
                }

            if non_blocking:
                processed_any = False

                logger.debug(f"[WAKEUP] Checking {len(self.wakeup_tasks[1:])} wakeup step tasks for thought creation")
                for i, step_task in enumerate(self.wakeup_tasks[1:]):
                    # Use helper to validate task state
                    is_valid, status_str = self._validate_task_state(step_task)
                    logger.debug(f"[WAKEUP] Step {i+1}: task_id={step_task.task_id}, status={status_str}")

                    if not is_valid:
                        logger.debug(f"[WAKEUP] Skipping step {i+1} - not ACTIVE (status: {status_str})")
                        continue

                    # Use helper to get thought summary
                    thought_summary = self._get_task_thoughts_summary(step_task.task_id, step_task.agent_occurrence_id)
                    existing_thoughts = thought_summary["thoughts"]
                    logger.debug(f"[WAKEUP] Step {i+1} has {thought_summary['total']} existing thoughts")
                    logger.debug(
                        f"[WAKEUP] Step {i+1} thought counts - pending: {thought_summary['pending']}, processing: {thought_summary['processing']}, completed: {thought_summary['completed']}"
                    )

                    if thought_summary["pending"] > 0:
                        logger.debug(
                            f"Step {i+1} has {thought_summary['pending']} PENDING thoughts - they will be processed"
                        )
                        processed_any = True
                        continue

                    if thought_summary["processing"] > 0:
                        logger.debug(
                            f"Step {i+1} has {thought_summary['processing']} PROCESSING thoughts - waiting for completion"
                        )
                        continue

                    # Use helper to determine if new thought is needed
                    current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
                    if self._needs_new_thought(existing_thoughts, current_task):
                        logger.debug(
                            f"[WAKEUP] Step {i+1} needs new thought (existing: {len(existing_thoughts)}, task active: {current_task.status == TaskStatus.ACTIVE if current_task else False})"
                        )
                        thought, processing_context = self._create_step_thought(step_task, round_number)
                        logger.debug(f"[WAKEUP] Created new thought {thought.thought_id} for step {i+1}")
                        processed_any = True
                    else:
                        logger.debug(f"[WAKEUP] Step {i+1} does not need new thought, skipping")

                # Use helper to collect steps status
                steps_status = self._collect_steps_status()

                # If we only have the root task (no steps), we're a non-claiming occurrence
                # We should only monitor, not mark the shared task complete
                if len(self.wakeup_tasks) == 1:
                    # Check if the shared root task is complete
                    root_task = self.wakeup_tasks[0]
                    current_root = persistence.get_task_by_id(root_task.task_id, root_task.agent_occurrence_id)
                    if current_root and current_root.status == TaskStatus.COMPLETED:
                        self.wakeup_complete = True
                        logger.info("[OK] Shared wakeup task completed by claiming occurrence")
                        return {
                            "status": "completed",
                            "wakeup_complete": True,
                            "steps_status": [],
                            "steps_completed": 0,
                            "total_steps": len(wakeup_sequence),
                            "processed_thoughts": False,
                        }
                    elif current_root and current_root.status == TaskStatus.FAILED:
                        self.wakeup_complete = False
                        logger.error("[FAIL] Shared wakeup task failed")
                        return {
                            "status": "failed",
                            "wakeup_complete": False,
                            "steps_status": [],
                            "steps_completed": 0,
                            "total_steps": len(wakeup_sequence),
                            "processed_thoughts": False,
                            "error": "Shared wakeup task failed",
                        }
                    else:
                        # Still in progress
                        logger.debug("Waiting for claiming occurrence to complete wakeup")
                        return {
                            "status": "in_progress",
                            "wakeup_complete": False,
                            "steps_status": [],
                            "steps_completed": 0,
                            "total_steps": len(wakeup_sequence),
                            "processed_thoughts": False,
                        }

                # We have step tasks, so we're the claiming occurrence.
                # A step whose DB row has VANISHED ("missing") can never
                # complete — treating it as in-progress left the processor
                # spinning empty rounds forever while reporting healthy
                # (#934: ~933k rounds over 55 days). Fail the sequence
                # loudly instead, naming the broken step(s).
                all_complete = all(s["status"] == "completed" for s in steps_status)
                any_failed = any(s["status"] in ("failed", "missing") for s in steps_status)

                if any_failed:
                    # If any task failed or vanished, mark wakeup as failed
                    self.wakeup_complete = False
                    self._mark_root_task_failed()
                    await self._question.answered(None)
                    broken_steps = ", ".join(
                        f"{s['type']} ({s['task_id']}: {s['status']})"
                        for s in steps_status
                        if s["status"] in ("failed", "missing")
                    )
                    logger.error(f"[FAIL] Wakeup sequence failed - steps failed or missing: {broken_steps}")
                    return {
                        "status": "failed",
                        "wakeup_complete": False,
                        "steps_status": steps_status,
                        "steps_completed": sum(1 for s in steps_status if s["status"] == "completed"),
                        "total_steps": len(wakeup_sequence),
                        "processed_thoughts": processed_any,
                        "error": "One or more wakeup tasks failed",
                    }
                elif all_complete:
                    self.wakeup_complete = True
                    self._mark_root_task_complete()
                    await self._question.answered(TaskStatus.COMPLETED)
                    logger.info("[OK] Wakeup sequence completed successfully!")

                return {
                    "status": "completed" if all_complete else "in_progress",
                    "wakeup_complete": all_complete,
                    "steps_status": steps_status,
                    "steps_completed": sum(1 for s in steps_status if s["status"] == "completed"),
                    "total_steps": len(wakeup_sequence),
                    "processed_thoughts": processed_any,
                }
            else:
                success = await self._process_wakeup_steps(round_number, non_blocking=False)
                if success:
                    self.wakeup_complete = True
                    self._mark_root_task_complete()
                    await self._question.answered(TaskStatus.COMPLETED)
                    logger.info("Wakeup sequence completed successfully")
                    return {"status": "success", "wakeup_complete": True, "steps_completed": len(wakeup_sequence)}
                else:
                    self._mark_root_task_failed()
                    await self._question.answered(None)
                    logger.error("Wakeup sequence failed")
                    return {"status": "failed", "wakeup_complete": False, "error": "One or more wakeup steps failed"}

        except Exception as e:
            logger.error(f"Error in wakeup sequence: {e}", exc_info=True)
            self._mark_root_task_failed()
            return {"status": "error", "wakeup_complete": False, "error": str(e)}

    def _process_wakeup_steps_non_blocking(self, round_number: int) -> None:
        """Process wakeup steps without blocking - creates thoughts and returns immediately."""
        if not self.wakeup_tasks or len(self.wakeup_tasks) < 2:
            return

        _tasks: List[Any] = []

        for i, step_task in enumerate(self.wakeup_tasks[1:]):  # Skip root
            current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
            if not current_task:
                continue

            if current_task.status == TaskStatus.ACTIVE:
                existing_thoughts = persistence.get_thoughts_by_task_id(
                    step_task.task_id, step_task.agent_occurrence_id
                )

                if any(t.status in [ThoughtStatus.PENDING, ThoughtStatus.PROCESSING] for t in existing_thoughts):
                    logger.debug(f"Step {i+1} already has active thoughts, skipping")
                    continue

                thought, processing_context = self._create_step_thought(step_task, round_number)
                logger.debug(f"Created thought {thought.thought_id} for step {i+1}/{len(self.wakeup_tasks)-1}")

                _item = ProcessingQueueItem.from_thought(thought, initial_ctx=processing_context)

                logger.debug(f"Queued step {i+1} for async processing")

        for step_task in self.wakeup_tasks[1:]:
            thoughts = persistence.get_thoughts_by_task_id(step_task.task_id, step_task.agent_occurrence_id)
            for thought in thoughts:
                if thought.status in [ThoughtStatus.PENDING, ThoughtStatus.PROCESSING]:
                    logger.debug(f"Found existing thought {thought.thought_id} for processing")

    def _check_all_steps_complete(self) -> bool:
        """Check if all wakeup steps are complete without blocking.

        A REJECTED step keeps the agent in WAKEUP — deliberately, and loudly
        (#1069 / #1077). It already did so before this change, but only as a
        side effect of not being COMPLETED, which is the same branch a step that
        has not run yet takes. Those two are not the same thing: one resolves by
        waiting and one never will, and the log said `debug` for both.

        Rejection is an ANSWER. An agent that declined to affirm its own identity
        has not failed to finish waking up; it finished, and the answer was no.
        Entering WORK anyway would mean acting on an authorisation it explicitly
        withheld, so the refusal is the correct behaviour — it just has to be a
        decision the code makes on purpose rather than one it falls into.
        """
        if not self.wakeup_tasks or len(self.wakeup_tasks) < 2:
            return False

        for step_task in self.wakeup_tasks[1:]:
            current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
            if current_task and current_task.status == TaskStatus.REJECTED:
                if not getattr(self, "_rejection_reported", False):
                    self._rejection_reported = True
                    logger.error(
                        "WAKEUP STEP REJECTED: %s. The agent will NOT enter WORK — a rejected step is "
                        "terminal, not pending, and does not resolve by waiting. /v1/system/health "
                        "reports cognitive_state=WAKEUP_ERROR with a wakeup_step_rejected warning. "
                        "If the step was rejected because persist refused to record the status, see "
                        "CIRISAgent#1077.",
                        step_task.task_id,
                    )
                return False
            if not current_task or current_task.status != TaskStatus.COMPLETED:
                logger.debug(
                    f"Step {step_task.task_id} not yet complete (status: {current_task.status if current_task else 'missing'})"
                )
                return False

        logger.info("All wakeup steps completed!")
        return True

    def _count_completed_steps(self) -> int:
        """Count completed wakeup steps."""
        if not self.wakeup_tasks:
            return 0
        completed = 0
        for step_task in self.wakeup_tasks[1:]:
            current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
            if current_task and current_task.status == TaskStatus.COMPLETED:
                completed += 1
        return completed

    async def _create_wakeup_tasks(self) -> None:
        """Create wakeup sequence tasks with multi-occurrence coordination.

        Checks if another occurrence already completed wakeup. If so, skips
        wakeup and marks this occurrence as joining the active pool.
        """
        from typing import cast

        from ciris_engine.logic.buses.communication_bus import CommunicationBus
        from ciris_engine.logic.persistence.models.tasks import (
            add_system_task,
            is_shared_task_completed,
            try_claim_shared_task,
        )

        # Check if wakeup already completed by another occurrence (within 1 hour)
        # NOTE: Using 1 hour window instead of 24 hours to ensure fresh wakeup after restarts/deployments
        # Multi-occurrence agents that start simultaneously will still coordinate, but restarted agents
        # will go through wakeup ritual again (which is correct behavior after restart)
        if is_shared_task_completed("wakeup", within_hours=1):
            logger.info(
                "Wakeup already completed by another occurrence within the last hour. "
                "This occurrence is joining the active pool."
            )
            self.wakeup_complete = True
            return

        # Get the communication bus to find the default channel
        comm_bus_raw = self.services.communication_bus
        if not comm_bus_raw:
            raise RuntimeError(
                "Communication bus not available - cannot create wakeup tasks without communication channel"
            )
        comm_bus = cast(CommunicationBus, comm_bus_raw)

        default_channel = await comm_bus.get_default_channel()
        if not default_channel:
            # Get more diagnostic info
            from ciris_engine.logic.registries.base import ServiceRegistry

            registry = ServiceRegistry.get_instance()  # type: ignore[attr-defined]
            provider_info = registry.get_provider_info(service_type="communication") if registry else {}
            num_providers = len(provider_info.get("providers", []))

            # This should never happen if adapters are properly initialized
            raise RuntimeError(
                "No communication adapter has a home channel configured. "
                f"Found {num_providers} communication provider(s) in registry. "
                "At least one adapter must provide a home channel for wakeup tasks. "
                "Check adapter configurations and ensure they specify a home_channel_id. "
                "For Discord, ensure the adapter has connected and registered its services."
            )

        logger.info(f"Using default channel for wakeup: {default_channel}")

        # A place with a store of its own may have woken the agent up within the last hour, or be at it.
        if await self._woken_elsewhere():
            return

        # Try to claim the shared wakeup task
        root_task, was_created = try_claim_shared_task(
            task_type="wakeup",
            channel_id=default_channel,
            description="Wakeup ritual (shared across all occurrences)",
            priority=10,
            time_service=self.time_service,
        )

        # CRITICAL: Single-occurrence agents must always claim, even if task already exists
        # Multi-occurrence agents use was_created to determine claiming vs monitoring
        occurrence_id = self.agent_occurrence_id
        is_single_occurrence = occurrence_id == "default"

        if not was_created and not is_single_occurrence:
            # Multi-occurrence: Another occurrence claimed it, we monitor
            logger.info(
                f"Another occurrence claimed wakeup task {root_task.task_id}. "
                "This occurrence will wait for wakeup completion."
            )
            # We'll use the existing shared task as our root
            self.wakeup_tasks = [root_task]
            # Don't create step tasks - we'll just monitor the shared task
            return

        # Single-occurrence OR first to claim: We process the task
        if is_single_occurrence and not was_created:
            logger.info(
                f"Single-occurrence agent claiming existing wakeup task {root_task.task_id}. "
                "(Task persisted from previous run, will process normally)"
            )
        else:
            logger.info(
                f"This occurrence claimed shared wakeup task {root_task.task_id}. "
                "Processing wakeup ritual on behalf of all occurrences."
            )

        # CRITICAL: Keep shared wakeup task in "__shared__" namespace for multi-occurrence coordination
        # All occurrences need to be able to query this task to monitor completion
        persistence.update_task_status(root_task.task_id, TaskStatus.ACTIVE, "__shared__")
        self.wakeup_tasks = [root_task]

        # Create step tasks as child tasks of the shared root
        wakeup_sequence = self._get_wakeup_sequence()

        # Add multi-occurrence context to first step
        enhanced_sequence = []
        for i, (step_type, content) in enumerate(wakeup_sequence):
            if i == 0:
                # Enhance first step with multi-occurrence context
                multi_occurrence_note = (
                    "\n\nThis wakeup is done once for all running occurrences of this agent. "
                    "What is affirmed here holds for each of them."
                )
                enhanced_content = content + multi_occurrence_note
                enhanced_sequence.append((step_type, enhanced_content))
            else:
                enhanced_sequence.append((step_type, content))

        # Wakeup tasks are system-internal — no user, no real channel locale —
        # so the resolver falls through to the deployment env default. Use the
        # centralized helper instead of letting create_task default to None,
        # so all locale-coherent downstream paths (DMA prompts, conscience
        # justifications) read the same value.
        from ciris_engine.logic.utils.localization import resolve_language_for_new_task

        wakeup_lang = resolve_language_for_new_task()

        for step_type, content in enhanced_sequence:
            # Create task with proper context using the default channel
            step_task = create_task(
                description=content,
                channel_id=default_channel,
                agent_occurrence_id=occurrence_id,
                correlation_id=f"wakeup_{step_type}_{uuid.uuid4().hex[:8]}",
                time_service=self.time_service,
                status=TaskStatus.ACTIVE,
                priority=0,
                task_id=f"{step_type}_{uuid.uuid4()}",
                user_id="system",
                parent_task_id=root_task.task_id,
                preferred_language=wakeup_lang,
                origin=TaskOrigin.ENGINE_WAKEUP,
            )
            await add_system_task(step_task, auth_service=self.auth_service)
            self.wakeup_tasks.append(step_task)

    async def _woken_elsewhere(self) -> bool:
        """Whether another place the agent runs in wakes it up, or has: there is nothing to do here then but to wait."""
        who = await self._question.who()
        if who.who is Decider.ELSEWHERE:
            if self._waits_for != who.place:
                logger.info(f"The agent is being woken up in another place it runs in ({who.place}); waiting for it")
            self._waits_for = who.place
            return True
        self._waits_for = None
        if who.who is Decider.DECIDED and who.outcome is TaskStatus.COMPLETED:
            logger.info(f"The agent was woken up in another place it runs in ({who.place}); this one joins it")
            self.wakeup_complete = True
            return True
        return False

    async def _process_wakeup_steps(self, round_number: int, non_blocking: bool = False) -> bool:
        """Process each wakeup step sequentially. If non_blocking, only queue thoughts and return immediately."""
        _root_task = self.wakeup_tasks[0]
        step_tasks = self.wakeup_tasks[1:]
        for i, step_task in enumerate(step_tasks):
            step_type = step_task.task_id.split("_")[0] if "_" in step_task.task_id else "UNKNOWN"
            logger.debug(f"Processing wakeup step {i+1}/{len(step_tasks)}: {step_type}")
            current_task = persistence.get_task_by_id(step_task.task_id, step_task.agent_occurrence_id)
            if not current_task or current_task.status != TaskStatus.ACTIVE:
                continue
            existing_thoughts = persistence.get_thoughts_by_task_id(step_task.task_id, step_task.agent_occurrence_id)
            if any(t.status in [ThoughtStatus.PROCESSING, ThoughtStatus.PENDING] for t in existing_thoughts):
                logger.debug(
                    f"Skipping creation of new thought for step {step_type} (task_id={step_task.task_id}) because an active thought already exists."
                )
                continue
            thought, processing_context = self._create_step_thought(step_task, round_number)
            if non_blocking:
                continue
            result = await self._process_step_thought(thought, processing_context)
            if not result:
                logger.error(f"Wakeup step {step_type} failed: no result")
                self._mark_task_failed(step_task.task_id, "No result from processing", step_task.agent_occurrence_id)
                return False
            selected_action = None
            if hasattr(result, "selected_action"):
                selected_action = result.selected_action
            elif hasattr(result, "final_action") and hasattr(result.final_action, "selected_action"):
                selected_action = result.final_action.selected_action
                result = result.final_action
            else:
                logger.error(
                    f"Wakeup step {step_type} failed: result object missing selected action attribute (result={result})"
                )
                self._mark_task_failed(
                    step_task.task_id, "Result object missing selected action attribute", step_task.agent_occurrence_id
                )
                return False

            if selected_action in [HandlerActionType.SPEAK, HandlerActionType.PONDER]:
                if selected_action == HandlerActionType.PONDER:
                    logger.debug(
                        f"Wakeup step {step_type} resulted in PONDER; waiting for task completion before continuing."
                    )
                else:
                    dispatch_success = await self._dispatch_step_action(result, thought, step_task)
                    if not dispatch_success:
                        logger.error(f"Dispatch failed for step {step_type} (task_id={step_task.task_id})")
                        return False
                completed = await self._wait_for_task_completion(step_task, step_type)
                if not completed:
                    logger.error(f"Wakeup step {step_type} did not complete successfully (task_id={step_task.task_id})")
                    return False
                logger.debug(f"Wakeup step {step_type} completed successfully")
                self.metrics.items_processed += 1
            else:
                logger.error(f"Wakeup step {step_type} failed: expected SPEAK or PONDER, got {selected_action}")
                self._mark_task_failed(
                    step_task.task_id,
                    f"Expected SPEAK or PONDER action, got {selected_action}",
                    step_task.agent_occurrence_id,
                )
                return False
        return True

    def _create_step_thought(self, step_task: Task, round_number: int) -> Tuple[Thought, Any]:
        """Create a thought for a wakeup step with minimal context.

        Processing context will be built later during thought processing to enable
        concurrent processing.

        Returns:
            Tuple of (Thought, None) - processing context is None in non-blocking mode
        """
        # Create a new Thought object for this step
        now_iso = self.time_service.now().isoformat()

        # Create the simple ThoughtContext for the Thought model using task's channel_id
        simple_context = ThoughtContext(
            task_id=step_task.task_id,
            channel_id=step_task.channel_id,  # Use the channel from the task
            round_number=round_number,
            depth=0,
            parent_thought_id=None,
            correlation_id=step_task.context.correlation_id if step_task.context else str(uuid.uuid4()),
        )

        thought = Thought(
            thought_id=generate_thought_id(thought_type=ThoughtType.STANDARD, task_id=step_task.task_id),
            source_task_id=step_task.task_id,
            agent_occurrence_id=step_task.agent_occurrence_id,  # Inherit from task
            content=step_task.description,
            round_number=round_number,
            status=ThoughtStatus.PENDING,
            created_at=now_iso,
            updated_at=now_iso,
            context=simple_context,  # Use simple context
            thought_type=ThoughtType.STANDARD,
        )

        # In non-blocking mode, we don't build the processing context
        # It will be built later during thought processing
        processing_context = None

        # Persist the new thought (with simple context)
        persistence.add_thought(thought)
        return thought, processing_context

    async def _process_step_thought(self, thought: Thought, processing_context: Any = None) -> Any:
        """Process a wakeup step thought."""
        item = ProcessingQueueItem.from_thought(thought, initial_ctx=processing_context)
        return await self.process_thought_item(item)

    async def _dispatch_step_action(self, result: Any, thought: Thought, step_task: Task) -> bool:
        """Dispatch the action for a wakeup step."""
        step_type = step_task.task_id.split("_")[0] if "_" in step_task.task_id else "UNKNOWN"

        # Use build_dispatch_context to create proper DispatchContext object
        from ciris_engine.logic.utils.context_utils import build_dispatch_context

        dispatch_context = build_dispatch_context(
            thought=thought,
            time_service=self.time_service,
            task=step_task,
            app_config=getattr(self, "app_config", None),
            round_number=getattr(self, "round_number", 0),
            extra_context={
                "event_type": step_type,
                "event_summary": step_task.description,
                "handler_name": "WakeupProcessor",
            },
            action_type=result.selected_action if hasattr(result, "selected_action") else None,
        )

        return await self.dispatch_action(result, thought, dispatch_context.model_dump())

    async def _wait_for_task_completion(
        self, task: Task, step_type: str, max_wait: int = 60, poll_interval: float = 0.1
    ) -> bool:
        """Wait for a task to complete with timeout."""
        waited = 0.0

        while waited < max_wait:
            await asyncio.sleep(poll_interval)
            waited += poll_interval

            current_status = persistence.get_task_by_id(task.task_id, task.agent_occurrence_id)
            if not current_status:
                logger.error(f"Task {task.task_id} disappeared while waiting")
                return False

            if current_status.status == TaskStatus.COMPLETED:
                return True
            elif current_status.status in [TaskStatus.FAILED, TaskStatus.DEFERRED]:
                logger.error(f"Task {task.task_id} failed with status {current_status.status}")
                return False

            logger.debug(f"Waiting for task {task.task_id} completion... ({waited}s)")

        logger.error(f"Task {task.task_id} timed out after {max_wait}s")
        self._mark_task_failed(task.task_id, "Timeout waiting for completion", task.agent_occurrence_id)
        return False

    def _mark_task_failed(self, task_id: str, reason: str, occurrence_id: str = "default") -> None:
        """Mark a task as failed."""
        persistence.update_task_status(task_id, TaskStatus.FAILED, occurrence_id)
        logger.error(f"Task {task_id} marked as FAILED: {reason}")

    def _mark_root_task_complete(self) -> None:
        """Mark the root wakeup task as complete."""
        if self.wakeup_tasks:
            root_task = self.wakeup_tasks[0]
            occurrence_id = root_task.agent_occurrence_id
            persistence.update_task_status(root_task.task_id, TaskStatus.COMPLETED, occurrence_id)
            logger.info(f"Marked shared wakeup task {root_task.task_id} as COMPLETED")

    def _mark_root_task_failed(self) -> None:
        """Mark the root wakeup task as failed."""
        if self.wakeup_tasks:
            root_task = self.wakeup_tasks[0]
            occurrence_id = root_task.agent_occurrence_id
            persistence.update_task_status(root_task.task_id, TaskStatus.FAILED, occurrence_id)
            logger.error(f"Marked shared wakeup task {root_task.task_id} as FAILED")

    def is_wakeup_complete(self) -> bool:
        """Check if wakeup sequence is complete."""
        return self.wakeup_complete

    async def start_processing(self, num_rounds: Optional[int] = None) -> None:
        """Start the wakeup processing loop."""
        round_num = 0
        while not self.wakeup_complete and (num_rounds is None or round_num < num_rounds):
            await self.process(round_num)
            round_num += 1
            # Use shorter delay for testing if not complete
            if not self.wakeup_complete:
                await asyncio.sleep(0.1)  # Brief pause between rounds

    def stop_processing(self) -> None:
        """Stop wakeup processing and clean up resources."""
        self.wakeup_complete = True
        logger.info("Wakeup processor stopped")

    def get_status(self) -> JSONDict:
        """Get current wakeup processor status and metrics."""
        wakeup_sequence = self._get_wakeup_sequence()
        total_steps = len(wakeup_sequence)
        completed_steps = 0

        if self.wakeup_tasks:
            for task in self.wakeup_tasks[1:]:  # Skip root task
                status = persistence.get_task_by_id(task.task_id, task.agent_occurrence_id)
                if status and status.status == TaskStatus.COMPLETED:
                    completed_steps += 1

        progress = {
            "complete": self.wakeup_complete,
            "total_steps": total_steps,
            "completed_steps": completed_steps,
            "progress_percent": (completed_steps / total_steps * 100) if total_steps > 0 else 0,
        }

        return {
            "processor_type": "wakeup",
            "wakeup_complete": self.wakeup_complete,
            "supported_states": [state.value for state in self.get_supported_states()],
            "progress": progress,
            "metrics": getattr(self, "metrics", {}),
            "total_tasks": len(self.wakeup_tasks) if self.wakeup_tasks else 0,
        }
