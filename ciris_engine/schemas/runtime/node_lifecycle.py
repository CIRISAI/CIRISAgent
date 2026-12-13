"""What one host lifecycle call to the node did (ciris_engine.logic.utils.node_lifecycle)."""

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class NodeLifecycleAction(str, Enum):
    """The two things a phone's app shell tells its node."""

    BACKGROUND = "background"  # the app has been in the background past the callback grace: sleep
    FOREGROUND = "foreground"  # the app is in use again: wake


class NodeLifecycleResult(BaseModel):
    """One sleep or wake request, as it ended.

    `called` says whether the node's verb was reached at all, `ok` whether it
    returned. The six report fields are `ciris_server.enter_background`'s own
    answer (ciris-server 0.6.11) and stay None for a wake or a failed sleep.
    """

    action: NodeLifecycleAction
    trigger: str = Field(description="Who asked: host:android, host:ios, ...")
    called: bool = Field(description="The node's verb was called")
    ok: bool = Field(description="The verb was called and returned")
    skipped: Optional[str] = Field(default=None, description="Why the verb was not called, when it was not")
    error: Optional[str] = Field(default=None, description="'<ExceptionType>: <message>' when the import or the call raised")
    duration_ms: int = Field(ge=0, description="Wall time of the request")
    phase: Optional[str] = Field(default=None, description="ciris_server.lifecycle_phase() afterwards, when readable")
    drained: Optional[bool] = Field(default=None, description="No pass was still running when the sleep returned")
    still_in_pass: Optional[int] = Field(default=None, description="Passes still running at the deadline")
    waited_ms: Optional[int] = Field(default=None, description="How long the sleep waited for running passes")
    transport_suspended: Optional[bool] = Field(default=None, description="The mesh transport closed too")
    transport: Optional[str] = Field(default=None, description="suspended, not_quiescent or none_registered")
    calls_left: Optional[int] = Field(default=None, description="Live calls on this device the sleep left")
    calls_joined: Optional[int] = Field(
        default=None, description="skipped=call_live: calls this device has joined, or is joining, that held the sleep off"
    )
    calls_ringing: Optional[int] = Field(
        default=None, description="skipped=call_live: incoming rings on this device that held the sleep off"
    )

    model_config = ConfigDict(extra="forbid")
