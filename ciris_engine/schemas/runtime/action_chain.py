"""Effect references and parameter provenance carried on ACTION_RESULT (logic/infrastructure/handlers/action_chain.py)."""

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class EffectKind(str, Enum):
    MESSAGE = "message"  # text handed to a communication adapter
    TOOL_CALL = "tool_call"  # one tool execution through the tool bus
    TICKET = "ticket"  # a ticket a tool filed, by its ticket id


class EffectRef(BaseModel):
    """One external effect an action produced."""

    kind: EffectKind = Field(..., description="What the effect is")
    id: str = Field(..., min_length=1, max_length=128, description="The store's own identifier")
    handed_sha256: Optional[str] = Field(
        None,
        description=(
            "sha256 of what the agent handed over: a message's text as given to the adapter (an adapter may "
            "append to it before delivery), a tool call's result data, a ticket's fields as returned"
        ),
    )

    model_config = ConfigDict(extra="forbid", frozen=True)


class ParameterSource(str, Enum):
    DRAFTER = "drafter"
    SECOND_PASS = "second_pass"
    ENGINE = "engine"
