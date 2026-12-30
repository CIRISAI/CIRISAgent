"""What persist and the node say of the agent's records (CIRISAgent#840).

The nodes the agent keeps in every place it runs in have a record each: a row the agent signs, sealed to its own keys.
Persist writes them and projects them into the graph of each place; the node carries them between the places and says
which nodes have changed. These are their answers. A newer wheel may say more than is read here.
"""

import json
from enum import Enum
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ciris_engine.schemas.runtime.enums import TaskStatus


class StoredNode(BaseModel):
    """A node as the store gives it and takes it back. What is not named here is carried along as it is."""

    node_id: str = Field(..., description="Its id in its scope")
    scope: str = Field(..., description="Its scope, in persist's upper case")
    node_type: str = Field(..., description="Its type")
    version: int = Field(0, description="Its version in this store")
    attributes: Any = Field(default_factory=dict, description="What it says")
    updated_at: Optional[str] = Field(None, description="When it was written last")
    created_at: Optional[str] = Field(None, description="When it was first written")

    model_config = ConfigDict(extra="allow", defer_build=True)

    @field_validator("attributes", mode="before")
    @classmethod
    def _once_decoded(cls, value: Any) -> Any:
        """Some old rows hold them encoded twice."""
        return (json.loads(value) if value else {}) if isinstance(value, str) else value


class StoredEdge(BaseModel):
    """An edge as the store gives it and takes it back."""

    edge_id: str = Field(..., description="Its id")
    source_node_id: str = Field(..., description="Where it begins")
    target_node_id: str = Field(..., description="Where it ends")
    scope: str = Field(..., description="Its scope, in persist's upper case")

    model_config = ConfigDict(extra="allow", defer_build=True)


class AgentPut(BaseModel):
    """How a node or an edge was written (``Engine.agent_graph_put_node``, ``agent_graph_put_edge``)."""

    version: int = Field(..., description="The node's version now; 0 for an edge")
    recorded: bool = Field(..., description="Whether a record says so: only then do the other places have it")
    reason: Optional[str] = Field(None, description="Why there is no record")

    model_config = ConfigDict(extra="ignore", defer_build=True)


class GraphNodeAt(BaseModel):
    """One node of the graph, as persist names it."""

    scope: str = Field(..., description="Its scope, in persist's upper case")
    node_id: str = Field(..., description="Its id in that scope")

    model_config = ConfigDict(extra="ignore", frozen=True, defer_build=True)


class AgentGraphChanges(BaseModel):
    """What other places changed since the last question (``ciris_server.agent_graph_changes``)."""

    next: int = Field(..., description="What to ask with next time")
    all: bool = Field(..., description="Whether anything may have changed: the nodes named are not all of them")
    nodes: List[GraphNodeAt] = Field(default_factory=list, description="The nodes other places wrote or forgot")
    agent: Optional[str] = Field(None, description="The agent whose records the graph keeps")
    not_ready: Optional[str] = Field(None, description="Why nothing is recorded yet")
    places: int = Field(0, description="How many places the agent runs in, this one among them")
    keyless: int = Field(0, description="How many of them cannot read what the others write")
    owner: Optional[str] = Field(None, description="Who owns the agent, once that is known")
    of_another_owner: bool = Field(
        False, description="Whether something of a former owner's has gone from the graph since the last question"
    )

    model_config = ConfigDict(extra="ignore", defer_build=True)


class PutAgain(BaseModel):
    """What came of putting everything the agent keeps into its records once more."""

    nodes: int = Field(0, description="Nodes that were put")
    edges: int = Field(0, description="Edges that were put")
    changed: int = Field(0, description="Nodes that read otherwise since: another place's words were brought to them")
    failed: int = Field(0, description="Nodes and edges that could not be put; the log names them")
    unfinished: Optional[str] = Field(None, description="Why it ended before the last one")

    model_config = ConfigDict(extra="forbid", defer_build=True)


class Decider(str, Enum):
    """Who decides what the agent decides once for all its places."""

    HERE = "here"
    ELSEWHERE = "elsewhere"
    DECIDED = "decided"


class WhoDecides(BaseModel):
    """The node's answer to a place that was asked something (``ciris_server.agent_who_decides``)."""

    who: Decider = Field(..., description="This place, another one that is deciding, or one that has decided")
    place: Optional[str] = Field(None, description="The key of that other place")
    at_ms: Optional[int] = Field(None, description="Since when it decides, or when it had decided; POSIX ms")
    outcome: Optional[TaskStatus] = Field(None, description="What it came to")
    why: Optional[str] = Field(None, description="The agent's reason, where it gave one")

    model_config = ConfigDict(extra="ignore", frozen=True, defer_build=True)


__all__ = [
    "AgentGraphChanges",
    "AgentPut",
    "Decider",
    "GraphNodeAt",
    "PutAgain",
    "StoredEdge",
    "StoredNode",
    "WhoDecides",
]
