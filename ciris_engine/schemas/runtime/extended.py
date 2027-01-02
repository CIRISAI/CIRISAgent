"""What the agent is to do at a time, and what it is told when it is to stop."""

from datetime import datetime, timezone
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ScheduledTask(BaseModel):
    """
    A scheduled goal or future commitment.

    Tasks represent higher-level goals that generate Thoughts when triggered.
    This integrates with the DEFER time-based system for agent self-scheduling.
    """

    task_id: str = Field(..., description="Unique identifier")
    name: str = Field(..., description="Human-readable task name")
    goal_description: str = Field(..., description="What the task aims to achieve")
    status: str = Field(default="PENDING", description="PENDING, ACTIVE, COMPLETE, FAILED")

    # Scheduling - integrates with DEFER system
    defer_until: Optional[datetime] = Field(None, description="Timestamp for one-time execution")
    schedule_cron: Optional[str] = Field(None, description="Cron expression for recurring tasks")

    # Execution
    trigger_prompt: str = Field(..., description="Prompt for thought creation when triggered")
    origin_thought_id: str = Field(..., description="Thought that created this task")
    created_at: datetime = Field(..., description="Creation timestamp")
    last_triggered_at: Optional[datetime] = Field(None, description="Last execution timestamp")

    # A task a person planned: at its hour it becomes a task of its own in their chat
    channel_id: Optional[str] = Field(None, description="Chat the result goes to; None for a timer of the engine")
    user_id: Optional[str] = Field(None, description="Who planned it")
    timezone: Optional[str] = Field(None, description="Whose clock schedule_cron goes by; the machine's when None")

    # Self-deferral tracking
    deferral_count: int = Field(default=0, description="Times agent has self-deferred")
    deferral_history: List[Dict[str, str]] = Field(
        default_factory=list, description="History of self-deferrals with reasons"
    )

    @field_validator("defer_until", "created_at", "last_triggered_at")
    @classmethod
    def _a_time_without_a_zone_is_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        """Every time here is compared with the present one. One that named no zone could not be, and the error stopped
        the check for all tasks, every minute, until the next start."""
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value

    model_config = ConfigDict(extra="forbid", defer_build=True)


class ScheduledTaskInfo(BaseModel):
    """Information about a scheduled task for API responses."""

    task_id: str = Field(..., description="Unique identifier")
    name: str = Field(..., description="Human-readable task name")
    goal_description: str = Field(..., description="What the task aims to achieve")
    status: str = Field(default="PENDING", description="PENDING, ACTIVE, COMPLETE, FAILED")
    defer_until: Optional[str] = Field(None, description="ISO timestamp for one-time execution")
    schedule_cron: Optional[str] = Field(None, description="Cron expression for recurring tasks")
    created_at: str = Field(..., description="Creation timestamp (ISO format)")
    last_triggered_at: Optional[str] = Field(None, description="Last execution timestamp (ISO format)")
    deferral_count: int = Field(default=0, description="Times agent has self-deferred")
    trigger_prompt: Optional[str] = Field(None, description="What the agent will be told when it is due")
    user_id: Optional[str] = Field(None, description="Who planned it; None for a timer of the engine")
    timezone: Optional[str] = Field(None, description="Whose clock schedule_cron goes by; the machine's when None")

    model_config = ConfigDict(extra="forbid", defer_build=True)


class ShutdownContext(BaseModel):
    """Context provided to agent during graceful shutdown."""

    is_terminal: bool = Field(..., description="Whether shutdown is permanent")
    reason: str = Field(..., description="Reason for shutdown")
    expected_reactivation: Optional[datetime] = Field(None, description="Timestamp of expected reactivation")
    agreement_context: Optional[str] = Field(None, description="Message if shutdown is at previously negotiated time")
    initiated_by: str = Field(..., description="Who initiated the shutdown")
    allow_deferral: bool = Field(default=True, description="Whether agent can defer the shutdown")

    model_config = ConfigDict(extra="forbid", defer_build=True)


__all__ = ["ScheduledTask", "ScheduledTaskInfo", "ShutdownContext"]
