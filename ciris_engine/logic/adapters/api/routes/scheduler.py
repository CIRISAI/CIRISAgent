"""
Scheduler endpoints for CIRIS API v1.

Provides access to scheduled tasks and task scheduling functionality.
"""

import logging
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.api.responses import RefusalDetail, ResponseMetadata, SuccessResponse
from ciris_engine.schemas.runtime.extended import ScheduledTaskInfo
from ciris_engine.schemas.services.graph_core import GraphScope
from ciris_engine.schemas.services.operations import MemoryQuery

from ._common import RESPONSES_400_404_500_503, RESPONSES_400_500_503, RESPONSES_500_503, AuthAdminDep, AuthObserverDep

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/scheduler", tags=["scheduler"])


# Refusals


class SchedulerRefusalId(str, Enum):
    """Why one of these routes said no: ``detail.reason_id``, beside the English for a log in ``detail.message``
    (CIRISAgent#1479). A 422 is FastAPI's own and names the field; a 403 for the role is every route's."""

    UNAVAILABLE = "scheduler.unavailable"
    TIME_BOTH_GIVEN = "scheduler.time_both_given"
    TIME_MISSING = "scheduler.time_missing"
    CRON_INVALID = "scheduler.cron_invalid"
    DEFER_UNTIL_INVALID = "scheduler.defer_until_invalid"
    TASK_NOT_FOUND = "scheduler.task_not_found"
    #: The list shows the dreams the assistant has planned for itself; the scheduler does not hold them.
    DREAM_NOT_CANCELLABLE = "scheduler.dream_not_cancellable"
    FAILED = "scheduler.failed"


_REFUSALS = {
    SchedulerRefusalId.UNAVAILABLE: (503, "Task scheduler service not available"),
    SchedulerRefusalId.TIME_BOTH_GIVEN: (
        400,
        "Cannot specify both defer_until and schedule_cron. Use one or the other.",
    ),
    SchedulerRefusalId.TIME_MISSING: (
        400,
        "Must specify either defer_until (for one-time) or schedule_cron (for recurring).",
    ),
    SchedulerRefusalId.CRON_INVALID: (400, "schedule_cron is not a valid cron expression"),
    SchedulerRefusalId.DEFER_UNTIL_INVALID: (400, "defer_until is not a valid ISO time"),
    SchedulerRefusalId.TASK_NOT_FOUND: (404, "Task not found"),
    SchedulerRefusalId.DREAM_NOT_CANCELLABLE: (
        409,
        "A dream the assistant planned for itself cannot be cancelled here",
    ),
    SchedulerRefusalId.FAILED: (500, "The scheduler could not do this; the agent's log says why"),
}


def _refused(reason: SchedulerRefusalId) -> HTTPException:
    status, message = _REFUSALS[reason]
    return HTTPException(
        status_code=status, detail=RefusalDetail(reason_id=reason.value, message=message).model_dump(mode="json")
    )


# Request/Response models


class ScheduledTaskResponse(BaseModel):
    """Scheduled task information for API responses."""

    task_id: str = Field(..., description="Unique task identifier")
    name: str = Field(..., description="Human-readable task name")
    goal_description: str = Field(..., description="What the task aims to achieve")
    status: str = Field(..., description="Task status: PENDING, ACTIVE, COMPLETE, FAILED, CANCELLED")
    defer_until: Optional[str] = Field(None, description="ISO timestamp for one-time execution")
    schedule_cron: Optional[str] = Field(None, description="Cron expression for recurring tasks")
    created_at: str = Field(..., description="Creation timestamp (ISO format)")
    last_triggered_at: Optional[str] = Field(None, description="Last execution timestamp (ISO format)")
    deferral_count: int = Field(default=0, description="Number of times task was deferred")
    is_recurring: bool = Field(..., description="Whether this is a recurring task")
    trigger_prompt: Optional[str] = Field(
        None,
        description="What the assistant will be told at that time. Only for whoever planned it and for an ADMIN; "
        "None otherwise, and for a dream",
    )


class ScheduledTasksListResponse(BaseModel):
    """Response containing list of scheduled tasks."""

    tasks: List[ScheduledTaskResponse] = Field(..., description="List of scheduled tasks")
    total: int = Field(..., description="Total number of tasks")
    active_count: int = Field(..., description="Number of active/pending tasks")
    recurring_count: int = Field(..., description="Number of recurring tasks")


class CreateScheduledTaskRequest(BaseModel):
    """Request to create a new scheduled task."""

    name: str = Field(..., min_length=1, max_length=200, description="Human-readable task name")
    goal_description: str = Field(..., min_length=1, max_length=1000, description="What the task aims to achieve")
    trigger_prompt: str = Field(..., min_length=1, max_length=2000, description="Prompt to execute when triggered")
    defer_until: Optional[str] = Field(
        None, description="ISO timestamp for one-time execution (mutually exclusive with schedule_cron)"
    )
    schedule_cron: Optional[str] = Field(
        None, description="Cron expression for recurring tasks (e.g., '0 9 * * *' for daily at 9am)"
    )


class CancelTaskResponse(BaseModel):
    """Response after canceling a task."""

    success: bool = Field(..., description="Whether the task was cancelled")
    task_id: str = Field(..., description="ID of the cancelled task")
    message: str = Field(..., description="Status message")


class SchedulerStatsResponse(BaseModel):
    """Scheduler statistics."""

    tasks_scheduled_total: int = Field(..., description="Total tasks ever scheduled")
    tasks_completed_total: int = Field(..., description="Total tasks completed")
    tasks_failed_total: int = Field(..., description="Total tasks that failed")
    tasks_dead_lettered: int = Field(
        default=0,
        description="Tasks quarantined after deterministic/repeated trigger failures (#934); list via /scheduler/tasks?status=FAILED",
    )
    tasks_pending: int = Field(..., description="Currently pending tasks")
    recurring_tasks: int = Field(..., description="Number of recurring tasks")
    oneshot_tasks: int = Field(..., description="Number of one-time tasks")
    scheduler_uptime_seconds: float = Field(..., description="Scheduler service uptime")


# Helper functions


def _get_task_scheduler(request: Request) -> Any:
    """Get task scheduler from app state with validation."""
    task_scheduler = getattr(request.app.state, "task_scheduler", None)
    if not task_scheduler:
        raise _refused(SchedulerRefusalId.UNAVAILABLE)
    return task_scheduler


def _convert_to_response(task_info: ScheduledTaskInfo, auth: AuthContext) -> ScheduledTaskResponse:
    """Convert ScheduledTaskInfo to API response format, for the one who asks."""
    may_read = auth.role.has_permission(UserRole.ADMIN) or task_info.user_id == auth.user_id
    return ScheduledTaskResponse(
        task_id=task_info.task_id,
        name=task_info.name,
        goal_description=task_info.goal_description,
        status=task_info.status,
        defer_until=task_info.defer_until,
        schedule_cron=task_info.schedule_cron,
        created_at=task_info.created_at,
        last_triggered_at=task_info.last_triggered_at,
        deferral_count=task_info.deferral_count,
        is_recurring=task_info.schedule_cron is not None,
        trigger_prompt=task_info.trigger_prompt if may_read else None,
    )


#: The ids of the dreams the assistant plans for itself; they live in its memory, not in the scheduler.
_DREAM_PREFIX = "dream_schedule_"


async def _get_dream_schedules_from_graph(request: Request) -> List[ScheduledTaskInfo]:
    """The dreams the agent has planned for itself, read the way its processor reads them (`_check_scheduled_dream`)."""
    memory_service = getattr(request.app.state, "memory_service", None)
    if not memory_service:
        logger.debug("Memory service not available for dream schedule query")
        return []
    try:
        nodes = await memory_service.recall(
            MemoryQuery(node_id=f"{_DREAM_PREFIX}*", scope=GraphScope.LOCAL, type=None, include_edges=False, depth=1)
        )
    except Exception as e:
        logger.warning(f"Failed to query dream schedules from graph: {e}")
        return []

    now = datetime.now(timezone.utc)
    dreams: List[ScheduledTaskInfo] = []
    for node in nodes:
        attributes = node.attributes if isinstance(node.attributes, dict) else node.attributes.model_dump()
        try:
            planned = datetime.fromisoformat(str(attributes.get("scheduled_for")).replace("Z", "+00:00"))
        except ValueError:
            continue
        dreams.append(
            ScheduledTaskInfo(
                task_id=node.id,
                name="Dream Session",
                goal_description="Scheduled introspection and memory consolidation",
                status="ACTIVE" if planned <= now else "PENDING",  # ACTIVE: due or past due
                defer_until=planned.isoformat(),
                schedule_cron=None,  # Dream sessions are one-time, then rescheduled
                created_at=(node.updated_at or planned).isoformat(),
                last_triggered_at=None,
                deferral_count=0,
                trigger_prompt=None,
                user_id=None,
            )
        )
    return dreams


# Endpoints


@router.get("/tasks", response_model=None, responses=RESPONSES_500_503)
async def list_scheduled_tasks(
    request: Request,
    auth: AuthObserverDep,
    status: Annotated[
        Optional[str], Query(description="Filter by status: PENDING, ACTIVE, COMPLETE, FAILED, CANCELLED")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200, description="Maximum tasks to return")] = 50,
) -> SuccessResponse[ScheduledTasksListResponse]:
    """
    List all scheduled tasks.

    Returns information about scheduled tasks including their status,
    schedule (one-time or recurring), and execution history.
    Also includes dream schedules from the graph memory.
    """
    task_scheduler = _get_task_scheduler(request)

    try:
        # Get all scheduled tasks from TaskSchedulerService
        tasks: List[ScheduledTaskInfo] = await task_scheduler.get_scheduled_tasks()

        # Also get dream schedules from graph memory
        dream_tasks = await _get_dream_schedules_from_graph(request)

        # Merge task lists (dream tasks won't have duplicates since they have different IDs)
        all_tasks = tasks + dream_tasks

        # Apply status filter if provided
        if status:
            all_tasks = [t for t in all_tasks if t.status.upper() == status.upper()]

        # Sort by defer_until (soonest first), with None values at end
        all_tasks.sort(key=lambda t: t.defer_until or "9999-12-31")

        # The counts are of all of them; the list is cut afterwards. Counted from the cut list, a page that was full
        # said there were no more, and the repeating ones, which sort last, were the first to be missing (#1480).
        response = ScheduledTasksListResponse(
            tasks=[_convert_to_response(t, auth) for t in all_tasks[:limit]],
            total=len(all_tasks),
            active_count=sum(1 for t in all_tasks if t.status in ("PENDING", "ACTIVE")),
            recurring_count=sum(1 for t in all_tasks if t.schedule_cron is not None),
        )

        return SuccessResponse(
            data=response,
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list scheduled tasks: {e}")
        raise _refused(SchedulerRefusalId.FAILED)


@router.get("/stats", response_model=None, responses=RESPONSES_500_503)
async def get_scheduler_stats(
    request: Request,
    auth: AuthObserverDep,
) -> SuccessResponse[SchedulerStatsResponse]:
    """
    Get scheduler statistics.

    Returns metrics about the task scheduler including total tasks,
    completion rates, and service uptime.
    """
    task_scheduler = _get_task_scheduler(request)

    try:
        # Get metrics from scheduler
        metrics = await task_scheduler.get_metrics()

        response = SchedulerStatsResponse(
            tasks_scheduled_total=int(metrics.get("tasks_scheduled_total", 0)),
            tasks_completed_total=int(metrics.get("tasks_completed_total", 0)),
            tasks_failed_total=int(metrics.get("tasks_failed_total", 0)),
            tasks_dead_lettered=int(metrics.get("tasks_dead_lettered", 0)),
            tasks_pending=int(metrics.get("tasks_pending", 0)),
            recurring_tasks=int(metrics.get("recurring_tasks", 0)),
            oneshot_tasks=int(metrics.get("oneshot_tasks", 0)),
            scheduler_uptime_seconds=float(metrics.get("scheduler_uptime_seconds", 0)),
        )

        return SuccessResponse(
            data=response,
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get scheduler stats: {e}")
        raise _refused(SchedulerRefusalId.FAILED)


@router.post("/tasks", response_model=None, responses=RESPONSES_400_500_503)
async def create_scheduled_task(
    request: Request,
    task_request: CreateScheduledTaskRequest,
    auth: AuthAdminDep,
) -> SuccessResponse[ScheduledTaskResponse]:
    """
    Create a new scheduled task.

    Requires ADMIN role. Tasks can be scheduled as one-time (using defer_until)
    or recurring (using schedule_cron with cron expression format).

    Cron format: minute hour day-of-month month day-of-week
    Examples:
    - "0 9 * * *" - Daily at 9:00 AM
    - "0 9 * * 1" - Every Monday at 9:00 AM
    - "0 */2 * * *" - Every 2 hours
    """
    task_scheduler = _get_task_scheduler(request)

    # Validate: must have either defer_until or schedule_cron, not both
    if task_request.defer_until and task_request.schedule_cron:
        raise _refused(SchedulerRefusalId.TIME_BOTH_GIVEN)

    if not task_request.defer_until and not task_request.schedule_cron:
        raise _refused(SchedulerRefusalId.TIME_MISSING)

    try:
        # Create the task
        # origin_thought_id is set to a placeholder since this is API-created
        scheduled_task = await task_scheduler.schedule_task(
            name=task_request.name,
            goal_description=task_request.goal_description,
            trigger_prompt=task_request.trigger_prompt,
            origin_thought_id=f"api_created_{uuid.uuid4().hex[:8]}",
            defer_until=task_request.defer_until,
            schedule_cron=task_request.schedule_cron,
            # At its hour it becomes a task in the chat of whoever planned it, where the answer goes too.
            channel_id=f"api_{auth.user_id}",
            user_id=auth.user_id,
        )

        # Convert to response format
        response = ScheduledTaskResponse(
            task_id=scheduled_task.task_id,
            name=scheduled_task.name,
            goal_description=scheduled_task.goal_description,
            status=scheduled_task.status,
            defer_until=scheduled_task.defer_until.isoformat() if scheduled_task.defer_until else None,
            schedule_cron=scheduled_task.schedule_cron,
            created_at=(
                scheduled_task.created_at.isoformat()
                if isinstance(scheduled_task.created_at, datetime)
                else scheduled_task.created_at
            ),
            last_triggered_at=(
                scheduled_task.last_triggered_at.isoformat() if scheduled_task.last_triggered_at else None
            ),
            deferral_count=scheduled_task.deferral_count,
            is_recurring=scheduled_task.schedule_cron is not None,
            trigger_prompt=scheduled_task.trigger_prompt,
        )

        logger.info(f"Created scheduled task: {scheduled_task.task_id} - {scheduled_task.name}")

        return SuccessResponse(
            data=response,
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )

    except ValueError as e:
        # Exactly one of the two was given, so it is the one that could not be read.
        logger.info("Scheduled task refused: %s", type(e).__name__)
        raise _refused(
            SchedulerRefusalId.CRON_INVALID if task_request.schedule_cron else SchedulerRefusalId.DEFER_UNTIL_INVALID
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create scheduled task: {e}")
        raise _refused(SchedulerRefusalId.FAILED)


@router.delete("/tasks/{task_id}", response_model=None, responses=RESPONSES_400_404_500_503)
async def cancel_scheduled_task(
    request: Request,
    task_id: str,
    auth: AuthAdminDep,
) -> SuccessResponse[CancelTaskResponse]:
    """
    Cancel a scheduled task.

    Requires ADMIN role. Cancels the specified task, preventing future executions.
    For recurring tasks, this stops all future executions.
    """
    task_scheduler = _get_task_scheduler(request)
    if task_id.startswith(_DREAM_PREFIX):
        raise _refused(SchedulerRefusalId.DREAM_NOT_CANCELLABLE)

    try:
        success = await task_scheduler.cancel_task(task_id)

        if not success:
            raise _refused(SchedulerRefusalId.TASK_NOT_FOUND)

        # Log without user-controlled task_id to prevent log injection (CWE-117)
        logger.info("Scheduled task cancelled successfully")

        response = CancelTaskResponse(success=True, task_id=task_id, message=f"Task {task_id} has been cancelled")

        return SuccessResponse(
            data=response,
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )

    except HTTPException:
        raise
    except Exception as e:
        # Log without user-controlled task_id to prevent log injection (CWE-117)
        logger.error(f"Failed to cancel task: {e}")
        raise _refused(SchedulerRefusalId.FAILED)
