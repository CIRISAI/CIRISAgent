"""
Task Scheduler Service

This service manages scheduled tasks and proactive goals for CIRIS agents.
It integrates with the time-based DEFER system to enable agents to schedule
their own future actions with human approval.

"I defer to tomorrow what I cannot complete today" - Agent self-management
"""

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from ciris_engine.logic.persistence import add_thought
from ciris_engine.logic.persistence.models.graph import add_graph_node, get_graph_node
from ciris_engine.logic.services.base_scheduled_service import BaseScheduledService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.utils.cron import is_cron, next_run
from ciris_engine.logic.utils.halt_latch import read_halt_latch
from ciris_engine.protocols.services import ServiceProtocol as TaskSchedulerServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.runtime.enums import ServiceType, TaskStatus, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.extended import ScheduledTask, ScheduledTaskInfo, ShutdownContext
from ciris_engine.schemas.runtime.models import FinalAction, Thought
from ciris_engine.schemas.services.core import ServiceCapabilities
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)


def _sanitize_for_log(value: str, max_length: int = 64) -> str:
    """Sanitize a value for safe inclusion in log messages.

    Prevents log injection (CWE-117) by:
    1. Removing newlines and carriage returns (prevent log forging)
    2. Removing control characters
    3. Truncating to max length
    4. Using allowlist of safe characters

    Args:
        value: Raw value to sanitize
        max_length: Maximum length of output

    Returns:
        Sanitized value safe for logging
    """
    if not value:
        return "unnamed"
    # Remove newlines, carriage returns, and other control characters
    sanitized = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value)
    # Truncate to max length
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return sanitized or "unnamed"


# Wakeup step-task prefixes (mirrors database_maintenance._is_wakeup_or_shutdown_task
# and the wakeup processor's step sequence). Used to NAME the wakeup step in the
# single ERROR emitted when a wakeup-step re-activation cannot proceed (#934) —
# a silently-skipped step leaves the agent spinning empty wakeup rounds forever
# while reporting healthy.
WAKEUP_STEP_PREFIXES = (
    "VERIFY_IDENTITY_",
    "VALIDATE_INTEGRITY_",
    "EVALUATE_RESILIENCE_",
    "ACCEPT_INCOMPLETENESS_",
    "EXPRESS_GRATITUDE_",
)

# Consecutive identical trigger failures before a scheduled task is dead-lettered
# (#934). Deterministic failures (missing FK target detected at trigger time) skip
# the count and quarantine immediately — retrying a constraint violation can never
# succeed (~80k futile re-fires observed on one production agent over 8 weeks).
DEAD_LETTER_THRESHOLD = 3

# Task statuses that mean this deferral has ALREADY BEEN ANSWERED, so an
# expiring timer must not resurrect the row (NULLWORKS RC3 finding F2).
#
# `WiseAuthorityService.resolve_deferral` marks the original deferred task
# COMPLETED for BOTH outcomes — an approval and a rejection — records the
# outcome on the row, and (only when approved) carries the work forward on a
# NEW `[WA GUIDANCE]` task that holds the freshly issued approval envelope.
# Without this set, a stale one-time timer firing after a human answered would
# flip that COMPLETED row back to ACTIVE and re-pend its thought: a rejection
# silently re-entering the pipeline, or an approval re-run on the old task,
# which by construction does NOT hold the approval envelope. Time may prompt
# reconsideration; it must never overturn — or stand in for — a human's answer.
RESOLVED_TASK_STATUSES: FrozenSet[TaskStatus] = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.REJECTED}
)


#: A planned task that starts later than this after its hour says so.
_LATE_AFTER = timedelta(minutes=10)


def _zone_of(task: ScheduledTask) -> Optional[ZoneInfo]:
    """Whose clock a repeating task goes by; None is the machine's."""
    if not task.timezone:
        return None
    try:
        return ZoneInfo(task.timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning("No time zone %s on this machine; its own clock counts", _sanitize_for_log(task.timezone))
        return None


def _planned_request(task: ScheduledTask, now: datetime) -> str:
    """What the agent is asked when a planned task is due: the person's words, and that they planned them."""
    when = "at this time" if task.defer_until is None else f"for {task.defer_until.isoformat(timespec='minutes')}"
    late = task.defer_until is not None and now - task.defer_until > _LATE_AFTER
    return (
        f"Respond to a request that @{task.user_id} planned {when}, on {task.created_at.isoformat(timespec='minutes')}"
        f"{' (it is late, because the agent was not running then)' if late else ''}. "
        f"They called it '{task.name}' and gave its purpose as '{task.goal_description}'. "
        f"The request: '{task.trigger_prompt}'"
    )


def _has_recorded_resolution(task_id: str) -> bool:
    """Did a wise authority already answer this deferral?

    Reads the SIGNED resolution record that
    ``WiseAuthorityService.resolve_deferral`` writes into
    ``context["deferral"]["resolution"]``.

    Takes a task_id and reads the RAW PERSISTED ROW, not a ``Task``, and that
    is load-bearing: ``_persist_row_to_task`` materializes ``TaskContext`` from
    seven named fields and drops everything else the row carries, ``deferral``
    included. An earlier version of this function accepted a ``Task`` and was
    therefore always False in production — a guard that could never fire, which
    is worse than no guard because the code around it reads as protected.

    Status alone cannot answer this under concurrency, but the record can, and
    the asymmetry is what makes it reliable: ``update_task_status`` writes ONLY
    the status column, never context. So if this timer clobbers a resolution
    that landed mid-window, the WA's record is still sitting in the row
    afterwards and says so. The marker is monotonic — once written it is never
    removed — which is exactly the property a status field lacks.
    """
    from ciris_engine.logic.persistence import get_task_raw_context

    context = get_task_raw_context(task_id)
    deferral = context.get("deferral")
    if not isinstance(deferral, dict):
        return False
    return bool(deferral.get("resolution"))


class TaskSchedulerService(BaseScheduledService, TaskSchedulerServiceProtocol):
    """
    Manages scheduled tasks and integrates with the DEFER system.

    This service enables agents to be proactive by scheduling future actions,
    either through one-time deferrals or recurring schedules.
    """

    #: Whose open tasks are kept in the store for the next start; None keeps them for this one only.
    _occurrence: Optional[str] = None

    def __init__(
        self,
        time_service: TimeServiceProtocol,
        check_interval_seconds: int = 60,
        occurrence: Optional[str] = None,
        old_file: Optional[Path] = None,
    ) -> None:
        super().__init__(run_interval_seconds=float(check_interval_seconds), time_service=time_service)
        self._occurrence = occurrence
        self._old_file = old_file
        self.check_interval = check_interval_seconds
        self._active_tasks: Dict[str, ScheduledTask] = {}
        self._shutdown_event = asyncio.Event()
        self._something_planned = asyncio.Event()

        # Dead-letter quarantine (#934): tasks that deterministically fail
        # (missing FK target) or fail DEAD_LETTER_THRESHOLD consecutive times
        # are moved here — they stop re-firing and stay visible via
        # get_scheduled_tasks() / the /v1/scheduler API with status FAILED.
        self._dead_lettered_tasks: Dict[str, ScheduledTask] = {}
        self._task_failure_counts: Dict[str, int] = {}

        # Task tracking metrics
        self._tasks_scheduled = 0
        self._tasks_triggered = 0
        self._tasks_completed = 0
        self._tasks_failed = 0
        self._tasks_dead_lettered = 0
        self._recurring_tasks = 0
        self._oneshot_tasks = 0

    def get_service_type(self) -> ServiceType:
        """Get service type."""
        return ServiceType.MAINTENANCE

    def _get_actions(self) -> List[str]:
        """Get list of actions this service provides."""
        return ["schedule_task", "cancel_task", "get_scheduled_tasks"]

    def _check_dependencies(self) -> bool:
        """Check if all dependencies are available."""
        return True  # Only needs time service which is provided

    async def _on_start(self) -> None:
        """Called when service starts."""
        await super()._on_start()

        await self._load_active_tasks()

        logger.info(f"TaskSchedulerService started with {len(self._active_tasks)} active tasks")

    async def _on_stop(self) -> None:
        """Called when service stops."""
        self._shutdown_event.set()
        await super()._on_stop()

    async def _load_active_tasks(self) -> None:
        """Take up the open tasks of the last run: what people planned, and the timers of deferrals.

        They lived in memory only, so every restart lost all of them (#1478); on a phone that is several times a day.
        A one-time task whose hour passed meanwhile runs now. A repeating one waits for its next time: at nine in the
        evening nobody wants what was meant for the morning.
        """
        if self._occurrence is None:
            return
        self._take_in_the_old_file()
        try:
            kept = get_graph_node(self._node_id, GraphScope.LOCAL)
            attributes = kept.attributes if kept is not None else {}
            found = attributes.get("tasks") if isinstance(attributes, dict) else None
            saved = found if isinstance(found, list) else []
        except Exception as error:
            logger.error("The scheduled tasks could not be read: %s", type(error).__name__)
            return
        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        for task in self._tasks_of(saved):
            if task.schedule_cron:
                task.last_triggered_at = now
            self._active_tasks[task.task_id] = task

    @staticmethod
    def _tasks_of(saved: List[Any]) -> List[ScheduledTask]:
        tasks = []
        for entry in saved:
            try:
                tasks.append(ScheduledTask.model_validate(entry))
            except ValidationError as error:
                logger.error("One saved task could not be read and is left out: %d fault(s)", error.error_count())
        return tasks

    @property
    def _node_id(self) -> str:
        """Occurrences share a store, and each keeps its own timers."""
        return f"planned_tasks/{self._occurrence}"

    def _take_in_the_old_file(self) -> None:
        """Until 3.1.6 they were in a file beside the store. It goes once the store has them."""
        if self._old_file is None or not self._old_file.exists():
            return
        try:
            tasks = self._tasks_of(list(json.loads(self._old_file.read_text(encoding="utf-8"))["tasks"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.error("The scheduled tasks in %s could not be read: %s", self._old_file, type(error).__name__)
            return
        if self._put(tasks):
            self._old_file.unlink(missing_ok=True)

    def _save(self) -> None:
        """Write the open tasks down, in one step. A failure is said and costs the next start, not this task."""
        if self._occurrence is not None:
            self._put(list(self._active_tasks.values()))

    def _put(self, tasks: List[ScheduledTask]) -> bool:
        node = GraphNode(
            id=self._node_id,
            type=NodeType.CONFIG,
            scope=GraphScope.LOCAL,
            # Without what is None: a version before a field came doesn't know its name, and would leave the task out.
            attributes={"tasks": [task.model_dump(mode="json", exclude_none=True) for task in tasks]},
            updated_by="task_scheduler",
        )
        try:
            add_graph_node(node, self._time_service or TimeService())
        except Exception as error:
            logger.error("The scheduled tasks could not be saved and will be gone after a restart: %s", error)
            return False
        return True

    def _create_scheduled_task(
        self,
        task_id: str,
        name: str,
        goal_description: str,
        trigger_prompt: str,
        origin_thought_id: str,
        defer_until: Optional[str] = None,
        schedule_cron: Optional[str] = None,
        channel_id: Optional[str] = None,
        user_id: Optional[str] = None,
        zone: Optional[str] = None,
    ) -> ScheduledTask:
        """Create a new scheduled task."""
        return ScheduledTask(
            channel_id=channel_id,
            user_id=user_id,
            timezone=zone,
            task_id=task_id,
            name=name,
            goal_description=goal_description,
            status="PENDING",
            defer_until=defer_until,
            schedule_cron=schedule_cron,
            trigger_prompt=trigger_prompt,
            origin_thought_id=origin_thought_id,
            created_at=(self._time_service.now() if self._time_service else datetime.now(timezone.utc)).isoformat(),
            last_triggered_at=None,
            deferral_count=0,
            deferral_history=[],
        )

    async def _wait_for_next_run(self) -> None:
        """A minute, or until the next task is due, so that a timer of five minutes takes five and not six.

        What is due already and still here waits the minute: a halt holds it, or it has failed and is tried again.
        """
        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        coming = [when for when in map(self._next_time, self._active_tasks.values()) if when is not None and when > now]
        seconds = min([self._run_interval, *((when - now).total_seconds() for when in coming)])
        self._something_planned.clear()
        try:
            await asyncio.wait_for(self._something_planned.wait(), timeout=max(seconds, 0.05))
        except asyncio.TimeoutError:
            pass

    def _next_time(self, task: ScheduledTask) -> Optional[datetime]:
        """When a task is due next, or was due; None when that can't be told."""
        if not task.schedule_cron:
            return task.defer_until
        try:
            return next_run(task.schedule_cron, task.last_triggered_at or task.created_at, _zone_of(task))
        except ValueError:
            return None

    async def _run_scheduled_task(self) -> None:
        """Check for due tasks and trigger them."""
        # CC 4.2.1.1: under a standing constitutional halt nothing fires. A due
        # task stays due, so on resume each fires ONCE however many of its times
        # passed: a cron task re-bases on its single trigger (`last_triggered_at`),
        # which is what coalesces the missed fires.
        if (await read_halt_latch(fresh=True)).halted:
            return
        # The owner's emergency stop holds the scheduler the same way: a due
        # task stays due and fires once after the owner's RESUME.
        from ciris_engine.logic.utils import emergency_stop

        if emergency_stop.stop_standing():
            return

        # Check for due tasks
        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        due_tasks = self._get_due_tasks(now)

        for task in due_tasks:
            await self._trigger_task(task)

    def _get_due_tasks(self, current_time: datetime) -> List[ScheduledTask]:
        """Get all tasks that are due for execution."""
        due_tasks = []

        for task in self._active_tasks.values():
            if self._is_task_due(task, current_time):
                due_tasks.append(task)

        return due_tasks

    def _is_task_due(self, task: ScheduledTask, current_time: datetime) -> bool:
        """Check if a task is due for execution."""
        # One-time deferred task
        if task.defer_until:
            # defer_until is always a datetime per the type annotation
            return current_time >= task.defer_until

        # Cron-style recurring task
        if task.schedule_cron:
            return self._should_trigger_cron(task, current_time)

        return False

    def _should_trigger_cron(self, task: ScheduledTask, current_time: datetime) -> bool:
        """Whether a time of a repeating task has come since it last ran, or since it was planned."""
        try:
            return current_time >= next_run(
                task.schedule_cron or "", task.last_triggered_at or task.created_at, _zone_of(task)
            )
        except ValueError:
            logger.error(f"Invalid cron expression for task {_sanitize_for_log(task.task_id)}")
            return False

    def _wakeup_step_name(self, task_id: str) -> Optional[str]:
        """Return the wakeup step name if task_id is a wakeup step task, else None."""
        for prefix in WAKEUP_STEP_PREFIXES:
            if task_id.startswith(prefix):
                return prefix.rstrip("_")
        return None

    def _dead_letter_task(self, task: ScheduledTask, root_cause: str) -> None:
        """Quarantine a scheduled task that can never (or will no longer) succeed (#934).

        The task stops re-firing, is marked FAILED, and remains visible via
        get_scheduled_tasks() / the scheduler API. Exactly ONE ERROR is emitted
        at the transition — not one per minute forever.
        """
        task.status = "FAILED"
        self._active_tasks.pop(task.task_id, None)
        self._task_failure_counts.pop(task.task_id, None)
        self._dead_lettered_tasks[task.task_id] = task
        self._tasks_dead_lettered += 1
        # Single transition ERROR: task_id + name + origin thought (the closest
        # thing a ScheduledTask has to a correlation id) + root cause.
        logger.error(
            f"Dead-lettered scheduled task {_sanitize_for_log(task.task_id)} "
            f"({_sanitize_for_log(task.name)}): {_sanitize_for_log(root_cause, max_length=256)} "
            f"[origin_thought_id={_sanitize_for_log(task.origin_thought_id)}]. "
            "Task will not re-fire; inspect via /v1/scheduler/tasks?status=FAILED."
        )
        self._save()

    def _reactivate_deferred_task(self, task: ScheduledTask, deferred_task_id: str) -> bool:
        """Re-activate a self-deferred task + its deferred thought.

        Returns True when reactivation proceeded (normal completion follows);
        False when the task was dead-lettered (caller must stop).

        The re-activation deliberately touches ONLY rows that already exist —
        it never inserts a thought FK'd to the synthetic scheduled-task id
        (the #934 `FOREIGN KEY constraint failed` loop that kept a production
        agent spinning ~933k empty wakeup rounds over 55 days).

        **What the timer grants, and what it does not** (NULLWORKS RC3, F2).
        Two things are easy to conflate here and are deliberately kept apart:

        * *Reconsideration* — the agent may look at this work again. That is
          exactly what an expiring `defer_until` buys, and it is why this method
          sets the task ACTIVE rather than PENDING (see (1) below).
        * *Execution* — the deferred consequential action may proceed. A timer
          buys none of this, and nothing on this path grants it.

        The separation holds structurally rather than by a flag checked here,
        which is why there is no approval bit in this method to look for:

        * A tool declaring ``ToolDMAGuidance(requires_approval=True)`` executes
          only when the **task's** ``TaskEnvelope`` was issued by an approval
          authority (``WISE_AUTHORITY``/``NODE_OWNER``) and names that tool —
          ``ThoughtProcessor._enforce_tool_approval`` ->
          ``authorization.tool_approval.envelope_approves_tool``. Absence of an
          envelope is denial; a DEPLOYMENT_RESOLVED envelope is denial even when
          it enumerates the tool.
        * Approval is **issuance, never widening**. ``TaskEnvelope`` is frozen
          and has no widening method, and the only producer of an approval
          envelope is ``WiseAuthorityService.resolve_deferral``, which mints it
          onto the **new** ``[WA GUIDANCE]`` task it creates when a human says
          yes — never onto the row this method touches.

        So a task resurrected by the clock alone re-enters the pipeline holding
        exactly the envelope it already had, which is not an approval; the gate
        denies the tool and defers again. The clock buys another round of
        thinking. Only a human buys the action. Locked by
        ``tests/ciris_engine/logic/infrastructure/authorization/test_timed_deferral_is_not_approval.py``.
        """
        from ciris_engine.logic.persistence import (
            get_task_by_id_any_occurrence,
            update_task_status,
            update_thought_status,
        )

        safe_deferred_id = _sanitize_for_log(deferred_task_id)
        logger.info(f"Reactivating deferred task {safe_deferred_id}")

        # Resolve the REAL deferred task row across occurrences — wakeup step
        # tasks live on the claiming occurrence, not necessarily "default".
        deferred_task = get_task_by_id_any_occurrence(deferred_task_id)
        if deferred_task is None:
            step_name = self._wakeup_step_name(deferred_task_id)
            if step_name:
                root_cause = (
                    f"wakeup step {step_name} cannot be re-activated: deferred task row "
                    "no longer exists — the wakeup sequence cannot complete"
                )
            else:
                root_cause = "deferred task row no longer exists — nothing to reactivate"
            self._dead_letter_task(task, root_cause)
            return False

        # (0) A human's answer outranks the clock (NULLWORKS RC3 F2). If the WA
        # resolved this deferral while the timer was still running, the task row
        # is already COMPLETED with its outcome recorded — approved work moved on
        # to a fresh [WA GUIDANCE] task, rejected work stopped. Flipping that row
        # back to ACTIVE would let an expiring timer re-open a question a human
        # has closed, and re-pend the very thought a WA refused. Not a
        # dead-letter: the deferral was answered, so the one-time scheduled task
        # retires normally on the caller's happy path.
        if deferred_task.status in RESOLVED_TASK_STATUSES or _has_recorded_resolution(deferred_task_id):
            resolved_status = getattr(deferred_task.status, "value", deferred_task.status)
            logger.info(
                f"Reactivate {safe_deferred_id}: skipped — task is already "
                f"{_sanitize_for_log(str(resolved_status), 32)}, which means this deferral was "
                "resolved before the timer expired. A timer does not re-open a question a "
                "wise authority already answered."
            )
            return True

        occurrence_id = deferred_task.agent_occurrence_id

        # (1) Task: deferred -> ACTIVE. PENDING is NOT sufficient: only the
        # WORK processor promotes PENDING→ACTIVE (activate_pending_tasks), the
        # wakeup processor skips non-ACTIVE steps, and
        # get_pending_thoughts_for_active_tasks() filters thoughts to ACTIVE
        # tasks — so a task re-pended during WAKEUP left its thought invisible
        # and the agent kept spinning empty rounds (#934 layer B).
        if not update_task_status(deferred_task_id, TaskStatus.ACTIVE, occurrence_id):
            raise RuntimeError(f"failed to set deferred task {deferred_task_id} ACTIVE")

        # (1a) LOST-RACE REPAIR. The check above is a read; this is the write;
        # they are not one atomic step, and on a horizontally scaled deployment
        # a WA can answer in between. The substrate offers no conditional
        # status update — `engine.task_update_status` takes no expected value —
        # so this cannot be a compare-and-set at this tier (upstream ask: a
        # conditional task_update_status, the same shape as the existing
        # task_try_claim_shared).
        #
        # It can still be made safe, because the two writers touch DIFFERENT
        # columns: resolve_deferral upserts status AND context, while
        # update_task_status writes status alone. So a resolution that landed
        # inside the window survives our clobber in context, and finding it
        # here means we lost. Put the answer back and retire the timer.
        #
        # Deliberately BEFORE the thought is re-pended: re-pending a thought a
        # WA refused is the actual harm, and it is the step that cannot be
        # undone by rewriting a status.
        if _has_recorded_resolution(deferred_task_id):
            update_task_status(deferred_task_id, TaskStatus.COMPLETED, occurrence_id)
            logger.warning(
                f"Reactivate {safe_deferred_id}: a wise authority answered while this timer was "
                "firing. Restored the resolved status and retired the timer without re-pending "
                "the thought — a timer does not overturn a human's answer, and losing a race "
                "does not make it one."
            )
            return True

        # (2) Thought: re-pend the deferred thought. Setting the task ACTIVE
        # alone is NOT enough — get_tasks_needing_seed_thought only seeds
        # tasks that have ZERO thoughts, and the original deferred thought
        # still exists, so without this the thought stays DEFERRED forever
        # and the agent never reconsiders (the missing transition of #865).
        if task.origin_thought_id:
            if not update_thought_status(
                thought_id=task.origin_thought_id,
                status=ThoughtStatus.PENDING,
                occurrence_id=occurrence_id,
            ):
                logger.warning(
                    f"Reactivate {safe_deferred_id}: deferred thought "
                    f"{_sanitize_for_log(task.origin_thought_id)} not found to re-pend; "
                    "task is ACTIVE — processor will generate a fresh thought"
                )
            else:
                logger.info(
                    f"Reactivated deferred task {safe_deferred_id}: task ACTIVE + thought "
                    f"{_sanitize_for_log(task.origin_thought_id)} re-pended"
                )
        else:
            logger.info(
                f"Reactivated deferred task {safe_deferred_id}: task ACTIVE "
                "(no origin thought; a fresh seed thought will be generated)"
            )
        return True

    def _start_planned_task(self, task: ScheduledTask) -> None:
        """At its hour, what a person planned becomes a task of its own in their chat, as if they asked for it now.

        It used to look for a task row of its own id, which nothing had ever made, so every task planned in the app
        ended as FAILED at its first hour (#1477).

        The person is not in front of the agent now, so the task carries no verified sender and the rights of the
        least role: planning something is not a way to keep a role that was taken away since.
        """
        from ciris_engine.logic.infrastructure.authorization.envelope_issuer import (
            attach_envelope_to_task,
            issue_deployment_envelope_from_cache,
        )
        from ciris_engine.logic.persistence.models.tasks import add_task
        from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id
        from ciris_engine.logic.utils.task_thought_factory import create_task
        from ciris_engine.schemas.runtime.enums import TaskOrigin
        from ciris_engine.schemas.runtime.task_envelope import RequesterAuthorization

        assert task.channel_id is not None
        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        planned = create_task(
            description=_planned_request(task, now),
            channel_id=task.channel_id,
            agent_occurrence_id=get_current_occurrence_id(),
            correlation_id=f"{task.task_id}_{int(now.timestamp())}",
            time_service=self._time_service,
            user_id=task.user_id,
            origin=TaskOrigin.USER,
        )
        try:
            envelope = issue_deployment_envelope_from_cache(
                task_id=planned.task_id,
                agent_occurrence_id=planned.agent_occurrence_id,
                requester=RequesterAuthorization(user_id=task.user_id, channel_id=task.channel_id),
                time_service=self._time_service,
            )
            attach_envelope_to_task(planned, envelope)
        except Exception as error:
            logger.warning("Planned task %s runs without tools: no envelope (%s)", planned.task_id, error)
        add_task(planned)

    def _create_scheduled_thought(self, task: ScheduledTask) -> bool:
        """Create the trigger thought for a regular scheduled task.

        Returns True when the thought was created (normal completion follows);
        False when the task was dead-lettered because its FK target is gone.
        """
        from ciris_engine.logic.persistence import get_task_by_id_any_occurrence

        # Validate the FK target BEFORE inserting. A ScheduledTask can outlive
        # its task row (cleanup, data wipe, a one-time defer whose task already
        # completed); creating a thought with a dangling source_task_id violates
        # the thoughts→tasks foreign key ("FOREIGN KEY constraint failed") —
        # deterministically, on every trigger, forever. Quarantine instead (#934).
        source_task = get_task_by_id_any_occurrence(task.task_id)
        if source_task is None:
            self._dead_letter_task(
                task,
                "source task row does not exist — creating its thought would "
                "violate the thoughts→tasks foreign key on every trigger",
            )
            return False

        now_iso = (self._time_service.now() if self._time_service else datetime.now(timezone.utc)).isoformat()
        thought = Thought(
            thought_id=f"thought_{(self._time_service.now() if self._time_service else datetime.now(timezone.utc)).timestamp()}",
            content=task.trigger_prompt,
            status=ThoughtStatus.PENDING,
            thought_type=ThoughtType.SCHEDULED,
            source_task_id=task.task_id,
            agent_occurrence_id=source_task.agent_occurrence_id,
            created_at=now_iso,
            updated_at=now_iso,
            final_action=FinalAction(
                action_type="SCHEDULED_TASK",
                action_params={
                    "scheduled_task_id": task.task_id,
                    "scheduled_task_name": task.name,
                    "goal_description": task.goal_description,
                    "trigger_type": "scheduled",
                },
                reasoning=f"Scheduled task '{task.name}' triggered",
            ),
        )
        add_thought(thought)
        return True

    async def _trigger_task(self, task: ScheduledTask) -> None:
        """Trigger a scheduled task by creating a new thought or reactivating a deferred task."""
        # Sanitize for logging (CWE-117)
        safe_name = _sanitize_for_log(task.name)
        safe_task_id = _sanitize_for_log(task.task_id)
        try:
            logger.info(f"Triggering scheduled task: {safe_name} ({safe_task_id})")

            # Increment triggered counter
            self._tasks_triggered += 1

            # Check if this is a deferred task reactivation. The deferred task id
            # lives in deferral_history — ScheduledTask sets extra="forbid" and
            # has NO `.metadata` attribute, so the old `task.metadata` check was
            # dead code that silently never reactivated anything (#865). The
            # deferring thought is task.origin_thought_id.
            deferred_task_id: Optional[str] = None
            if task.deferral_history:
                last_entry = task.deferral_history[-1]
                if isinstance(last_entry, dict):
                    deferred_task_id = last_entry.get("deferred_task_id")

            if deferred_task_id:
                if not self._reactivate_deferred_task(task, deferred_task_id):
                    return  # dead-lettered — must not re-fire or count as triggered success
            elif task.channel_id:
                self._start_planned_task(task)
            else:
                if not self._create_scheduled_thought(task):
                    return  # dead-lettered

            # Update scheduled task status
            await self._update_task_triggered(task)

            # If one-time task, mark as complete
            if task.defer_until and not task.schedule_cron:
                await self._complete_task(task)

            # Success clears the consecutive-failure streak.
            self._task_failure_counts.pop(task.task_id, None)

        except Exception as trigger_error:
            # Increment failed counter
            self._tasks_failed += 1
            # Track CONSECUTIVE failures per task; after DEAD_LETTER_THRESHOLD
            # the task is quarantined with one ERROR instead of re-firing
            # every interval forever (#934).
            failures = self._task_failure_counts.get(task.task_id, 0) + 1
            self._task_failure_counts[task.task_id] = failures
            if failures >= DEAD_LETTER_THRESHOLD:
                self._dead_letter_task(
                    task,
                    f"{failures} consecutive trigger failures; last: "
                    f"{type(trigger_error).__name__}: {trigger_error}",
                )
            else:
                # Sanitize task_id for logging (CWE-117) - don't log exception details
                logger.error(
                    f"Failed to trigger task {safe_task_id}: task execution error "
                    f"(consecutive failure {failures}/{DEAD_LETTER_THRESHOLD})"
                )

    async def _update_task_triggered(self, task: ScheduledTask) -> None:
        """Update task after triggering."""
        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        now_iso = now.isoformat()

        # Update in-memory task
        task.last_triggered_at = now
        if task.schedule_cron:
            task.status = "ACTIVE"
            logger.info(
                f"Task {_sanitize_for_log(task.name)} runs next at "
                f"{next_run(task.schedule_cron, now, _zone_of(task)).isoformat()}"
            )

    async def _complete_task(self, task: ScheduledTask) -> None:
        """Mark a task as complete."""
        task.status = "COMPLETE"

        # Increment completed counter
        self._tasks_completed += 1

        # Remove from active tasks
        if task.task_id in self._active_tasks:
            del self._active_tasks[task.task_id]
            self._save()

    async def schedule_task(
        self,
        name: str,
        goal_description: str,
        trigger_prompt: str,
        origin_thought_id: str,
        defer_until: Optional[str] = None,
        schedule_cron: Optional[str] = None,
        channel_id: Optional[str] = None,
        user_id: Optional[str] = None,
        zone: Optional[str] = None,
    ) -> ScheduledTask:
        """
        Schedule a new task.

        Args:
            name: Human-readable task name
            goal_description: What the task aims to achieve
            trigger_prompt: Prompt to use when creating the thought
            origin_thought_id: ID of the thought that created this task
            defer_until: ISO timestamp for one-time execution
            schedule_cron: Cron expression for recurring tasks (e.g. '0 9 * * *' for daily at 9am)
            channel_id: The chat of the person who planned it. At its hour it becomes a task of its own there.
            user_id: Who planned it
            zone: Whose clock schedule_cron goes by, such as 'Africa/Nairobi'; the machine's when None

        Returns:
            The created ScheduledTask
        """
        # Validate cron expression if provided
        if schedule_cron:
            if not is_cron(schedule_cron):
                raise ValueError(f"Invalid cron expression: {schedule_cron}")

        now = self._time_service.now() if self._time_service else datetime.now(timezone.utc)
        # The time alone is no name: of two planned in one tick of the clock the second took the place of the first.
        task_id = f"task_{int(now.timestamp())}_{uuid.uuid4().hex[:6]}"

        task = self._create_scheduled_task(
            task_id=task_id,
            name=name,
            goal_description=goal_description,
            trigger_prompt=trigger_prompt,
            origin_thought_id=origin_thought_id,
            defer_until=defer_until,
            schedule_cron=schedule_cron,
            channel_id=channel_id,
            user_id=user_id,
            zone=zone,
        )

        # Add to active tasks
        self._active_tasks[task_id] = task
        self._save()
        self._something_planned.set()

        # Increment task counters
        self._tasks_scheduled += 1
        if schedule_cron:
            self._recurring_tasks += 1
        else:
            self._oneshot_tasks += 1

        # Log scheduling details - sanitize user-controlled data to prevent log injection (CWE-117)
        safe_name = _sanitize_for_log(name)
        safe_task_id = _sanitize_for_log(task_id)
        if defer_until:
            # defer_until is validated datetime string, but sanitize anyway for defense in depth
            safe_defer = _sanitize_for_log(defer_until, max_length=30)
            logger.info(f"Scheduled one-time task: {safe_name} ({safe_task_id}) for {safe_defer}")
        elif schedule_cron:
            first = next_run(schedule_cron, task.created_at, _zone_of(task)).isoformat()
            logger.info(f"Scheduled recurring task: {safe_name} ({safe_task_id}). Next run: {first}")
        else:
            logger.info(f"Scheduled task: {safe_name} ({safe_task_id})")

        return task

    async def schedule_deferred_task(
        self, thought_id: str, task_id: str, defer_until: str, reason: str, context: Optional[JSONDict] = None
    ) -> ScheduledTask:
        """
        Schedule a deferred task for future reactivation.

        This is specifically for the DEFER handler to schedule tasks
        that should be reactivated at a specific time.

        Args:
            thought_id: ID of the thought that deferred
            task_id: ID of the task being deferred
            defer_until: ISO timestamp when to reactivate
            reason: Reason for deferral
            context: Additional context for the deferral

        Returns:
            The created ScheduledTask
        """
        name = f"Reactivate task {task_id}"
        goal_description = f"Reactivate deferred task: {reason}"
        trigger_prompt = f"Task {task_id} scheduled for reactivation"

        # Create the scheduled task
        scheduled_task = await self.schedule_task(
            name=name,
            goal_description=goal_description,
            trigger_prompt=trigger_prompt,
            origin_thought_id=thought_id,
            defer_until=defer_until,
            schedule_cron=None,  # One-time execution
        )

        # Store the deferral information in the deferral_history
        scheduled_task.deferral_count += 1
        scheduled_task.deferral_history.append(
            {
                "deferred_task_id": task_id,
                "deferral_reason": reason,
                "deferred_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        self._save()  # once more: which task it wakes has only just been added

        # Sanitize for logging (CWE-117)
        safe_task_id = _sanitize_for_log(task_id)
        safe_defer = _sanitize_for_log(defer_until, max_length=30)
        logger.info(f"Scheduled deferred task {safe_task_id} for reactivation at {safe_defer}")

        return scheduled_task

    async def cancel_task(self, task_id: str) -> bool:
        """
        Cancel a scheduled task.

        Args:
            task_id: ID of the task to cancel

        Returns:
            True if task was cancelled, False if not found
        """
        if task_id in self._active_tasks:
            task = self._active_tasks[task_id]
            task.status = "CANCELLED"
            del self._active_tasks[task_id]
            self._save()
            self._task_failure_counts.pop(task_id, None)
            # Sanitize task name and ID for logging to prevent log injection (CWE-117)
            safe_name = _sanitize_for_log(task.name)
            safe_id = _sanitize_for_log(task_id)
            logger.info(f"Cancelled task: {safe_name} ({safe_id})")
            return True

        if task_id in self._dead_lettered_tasks:
            task = self._dead_lettered_tasks.pop(task_id)
            task.status = "CANCELLED"
            safe_name = _sanitize_for_log(task.name)
            safe_id = _sanitize_for_log(task_id)
            logger.info(f"Cleared dead-lettered task: {safe_name} ({safe_id})")
            return True

        return False

    async def get_scheduled_tasks(self) -> List[ScheduledTaskInfo]:
        """Get all scheduled tasks, including dead-lettered (status FAILED) ones."""
        tasks = []
        for task in list(self._active_tasks.values()) + list(self._dead_lettered_tasks.values()):
            tasks.append(
                ScheduledTaskInfo(
                    task_id=task.task_id,
                    name=task.name,
                    goal_description=task.goal_description,
                    status=task.status,
                    defer_until=task.defer_until.isoformat() if task.defer_until else None,
                    schedule_cron=task.schedule_cron,
                    created_at=(
                        task.created_at.isoformat() if isinstance(task.created_at, datetime) else task.created_at
                    ),
                    last_triggered_at=(
                        task.last_triggered_at.isoformat()
                        if task.last_triggered_at and isinstance(task.last_triggered_at, datetime)
                        else task.last_triggered_at
                    ),
                    deferral_count=task.deferral_count,
                    trigger_prompt=task.trigger_prompt,
                    user_id=task.user_id,
                    timezone=task.timezone,
                )
            )
        return tasks

    async def _defer_task(self, task_id: str, defer_until: str, reason: str) -> bool:
        """
        Defer a task to a later time (internal method).

        Args:
            task_id: ID of the task to defer
            defer_until: New ISO timestamp for execution
            reason: Reason for deferral

        Returns:
            True if task was deferred, False if not found
        """
        if task_id in self._active_tasks:
            task = self._active_tasks[task_id]
            # Convert ISO string to datetime
            from datetime import datetime

            until = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
            task.defer_until = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
            task.deferral_count += 1
            task.deferral_history.append(
                {
                    "deferred_at": (
                        self._time_service.now() if self._time_service else datetime.now(timezone.utc)
                    ).isoformat(),
                    "deferred_until": defer_until,
                    "reason": reason,
                }
            )
            # Sanitize for logging (CWE-117)
            safe_name = _sanitize_for_log(task.name)
            safe_task_id = _sanitize_for_log(task_id)
            safe_defer = _sanitize_for_log(defer_until, max_length=30)
            logger.info(f"Deferred task: {safe_name} ({safe_task_id}) until {safe_defer}")
            return True

        return False

    async def _handle_shutdown(self, context: ShutdownContext) -> None:
        """
        Handle graceful shutdown (internal method). The open tasks are saved whenever they change, not here.

        Args:
            context: Shutdown context with reason and reactivation info
        """
        logger.info(f"Handling shutdown for {len(self._active_tasks)} active tasks")

        # If expected reactivation, log when tasks should resume
        if context.expected_reactivation:
            logger.info(
                f"Agent expected to reactivate at {context.expected_reactivation}. " "Tasks will resume at that time."
            )

    def get_capabilities(self) -> ServiceCapabilities:
        """Get service capabilities with custom metadata."""
        # Get base capabilities
        capabilities = super().get_capabilities()

        # Add custom metadata using model_copy
        if capabilities.metadata:
            capabilities.metadata = capabilities.metadata.model_copy(
                update={
                    "features": ["cron_scheduling", "one_time_defer"]
                    + (["task_persistence"] if self._occurrence is not None else []),
                    "cron_support": True,
                    "description": "Task scheduling and deferral service",
                }
            )

        return capabilities

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect enhanced task scheduler metrics."""
        metrics = super()._collect_custom_metrics()

        # Calculate task success rate
        success_rate = 0.0
        total_finished = self._tasks_completed + self._tasks_failed
        if total_finished > 0:
            success_rate = self._tasks_completed / total_finished

        # Count recurring vs one-shot
        recurring = 0
        oneshot = 0
        for task in self._active_tasks.values():
            if task.schedule_cron:
                recurring += 1
            else:
                oneshot += 1

        metrics.update(
            {
                "active_tasks": float(len(self._active_tasks)),
                "check_interval": float(self.check_interval),
                "tasks_scheduled": float(self._tasks_scheduled),
                "tasks_triggered": float(self._tasks_triggered),
                "tasks_completed": float(self._tasks_completed),
                "tasks_failed": float(self._tasks_failed),
                "tasks_dead_lettered": float(len(self._dead_lettered_tasks)),
                "task_success_rate": success_rate,
                "recurring_tasks": float(recurring),
                "oneshot_tasks": float(oneshot),
            }
        )

        return metrics

    async def get_metrics(self) -> Dict[str, float]:
        """
        Get all task scheduler service metrics including base, custom, and v1.4.3 specific.
        """
        # Get all base + custom metrics
        metrics = self._collect_metrics()

        # Add v1.4.3 specific scheduler metrics
        metrics.update(
            {
                "tasks_scheduled_total": float(self._tasks_scheduled),
                "tasks_completed_total": float(self._tasks_completed),
                "tasks_failed_total": float(self._tasks_failed),
                "tasks_dead_lettered": float(len(self._dead_lettered_tasks)),
                "tasks_pending": float(len(self._active_tasks)),
                "scheduler_uptime_seconds": self._calculate_uptime(),
            }
        )

        return metrics

    async def is_healthy(self) -> bool:
        """Check if the service is healthy."""
        return bool(self._task and not self._shutdown_event.is_set())
