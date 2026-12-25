"""
Agent API response schemas - fully typed replacements for Dict[str, Any].
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.types import JSONDict


class MessageContext(BaseModel):
    """Context information for messages."""

    model_config = ConfigDict(defer_build=True)

    channel_id: Optional[str] = Field(
        None,
        description="Channel/conversation ID. A name of your own keeps a conversation apart, and is yours alone "
        "unless you are an admin; somebody else's room is refused",
    )
    thread_id: Optional[str] = Field(None, description="Thread ID if in thread")
    reply_to_id: Optional[str] = Field(None, description="Message being replied to")
    metadata: Optional[JSONDict] = Field(None, description="Additional metadata")


class AgentLineage(BaseModel):
    """Agent lineage information."""

    model_config = ConfigDict(defer_build=True)

    model: str = Field(..., description="Base model used")
    version: str = Field(..., description="Agent version")
    parent_id: Optional[str] = Field(None, description="Parent agent ID if derived")
    creation_context: str = Field(..., description="How agent was created")
    adaptations: List[str] = Field(default_factory=list, description="Applied adaptations")


class ServiceAvailability(BaseModel):
    """Service availability counts by type."""

    model_config = ConfigDict(defer_build=True)

    graph: int = Field(0, description="Graph services available")
    core: int = Field(0, description="Core services available")
    infrastructure: int = Field(0, description="Infrastructure services available")
    governance: int = Field(0, description="Governance services available")
    special: int = Field(0, description="Special services available")


class ActiveTask(BaseModel):
    """Active task information."""

    model_config = ConfigDict(defer_build=True)

    task_id: str = Field(..., description="Unique task ID")
    type: str = Field(..., description="Task type")
    status: str = Field(..., description="Current status")
    description: Optional[str] = Field(None, description="Task description")
    created_at: datetime = Field(..., description="When task was created")
    priority: Optional[str] = Field(None, description="Task priority")
