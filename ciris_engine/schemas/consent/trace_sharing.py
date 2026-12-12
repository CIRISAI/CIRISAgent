"""Trace capture and trace sharing: what the agent reads. It writes neither.

Distinct from the user-relationship consent in :mod:`.core` (``ConsentStatus`` and
friends), which governs a *user's* data streams. This module is about ONE node's
owner deciding whether that node's reasoning traces are captured and whether the
sealed ones may leave it.

On ciris-server 0.6 both are the OWNER's, on the node:

1. the capture switch is node configuration, key ``traces.capture``, written by the
   owner in an owner session (``PUT /v1/config/traces.capture``). The agent reads it
   (``ciris_server.config_value``); it has no write verb (CC, 2026-12-04);
2. the grant to share is the owner's ``analyze:capacity`` grant, signed with the
   owner's own key. The agent reads the stance (``ciris_server.capacity_analysis_consent()``).
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

#: The node configuration key of the capture switch, and the node route the owner sets it on.
CAPTURE_CONFIG_KEY = "traces.capture"
CAPTURE_CONFIG_ROUTE = "/v1/config/traces.capture"
#: The ``error`` of the 409 an agent route answers when asked to turn capture on or off.
CAPTURE_SWITCH_ERROR = "capture_switch_is_node_config"


class CaptureSwitch(str, Enum):
    """The owner's capture switch as the agent read it from node configuration."""

    ON = "on"
    """The row says true."""

    OFF = "off"
    """The row says false."""

    UNSET = "unset"
    """The node holds no row for the key, or there is no node in this process. The owner has said nothing."""

    UNREADABLE = "unreadable"
    """The read raised, the server has no ``config_value``, or the row is not true or false. Nothing is captured."""


class CaptureSwitchRefusal(BaseModel):
    """The ``detail`` of a 409 from an agent route asked to turn trace capture on or off.

    The switch is node configuration and the owner's to write, on the node. The agent holds no write verb for it,
    so nothing was changed. ``switch`` is what stands now.
    """

    error: str = Field(CAPTURE_SWITCH_ERROR, description="capture_switch_is_node_config")
    message: str = Field(..., description="For logs; a client draws its own text from error")
    config_key: str = Field(CAPTURE_CONFIG_KEY, description="The node configuration key")
    route: str = Field(CAPTURE_CONFIG_ROUTE, description="The node route the owner sets it on (PUT, owner session)")
    requested: Optional[bool] = Field(None, description="What the caller asked for")
    switch: CaptureSwitch = Field(..., description="What the node's switch says now")


class CaptureSwitchRefusalBody(BaseModel):
    detail: CaptureSwitchRefusal


class CapacityAnalysisStance(str, Enum):
    """The owner's stance on ``analyze:capacity`` for this agent, as the node folds it."""

    GRANTED = "granted"
    REVOKED = "revoked"
    EXPIRED = "expired"
    UNSPECIFIED = "unspecified"
    #: The agent's key is the node's own key, so no grant can stand ("a key never scores itself"). Never on a
    #: folded agent install, where the node runs on a separate key. Nothing shares.
    SINGLE_KEY = "single_key"


class TraceSharingConsent(BaseModel):
    """What stands for this agent's traces. ``None`` means "could not be read" and is
    never a grant."""

    model_config = ConfigDict(defer_build=True)

    capture: Optional[bool] = Field(
        None, description="The owner's capture switch on the node is on; None when it could not be read"
    )
    stance: Optional[CapacityAnalysisStance] = Field(
        None, description="The owner's analyze:capacity stance read from the node; None when it cannot be read"
    )

    @property
    def ships(self) -> bool:
        """Traces can leave this node: captured here, and the owner's grant stands."""
        return bool(self.capture) and self.stance is CapacityAnalysisStance.GRANTED
