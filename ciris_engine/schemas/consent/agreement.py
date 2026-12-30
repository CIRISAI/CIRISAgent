"""The record of somebody's agreement with the agent, as far as it says when they are forgotten."""

from datetime import datetime, timedelta, timezone
from typing import FrozenSet, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ciris_engine.schemas.consent.core import ConsentStream

#: A temporary agreement ends this long after the last message of its person.
TEMPORARY_TERM = timedelta(days=14)

#: Names that stand where a person's id stands otherwise and are no one person's: the engine's own tasks (wakeup,
#: shutdown), whoever sits at the agent's own keyboard, programs. None of them can run out of time.
NO_ONE_PERSON: FrozenSet[str] = frozenset(
    {"system", "local_user", "cli_user", "stdio_user", "home_assistant", "benchmark_client"}
)


class Agreement(BaseModel):
    """What ``consent/<person>`` says, and from ``forgotten_at`` on how far this process has come with forgetting them.

    ``forget_before`` is written before anything is deleted and ``forgotten_at`` when all of it is gone, so what was
    broken off can be seen.
    """

    model_config = ConfigDict(extra="ignore")

    person: str = Field(..., description="Whose agreement this is, as the adapters name them")
    stream: ConsentStream = Field(ConsentStream.TEMPORARY, description="What they chose")
    expires_at: Optional[datetime] = Field(None, description="When a temporary agreement ends; None: it does not")
    revoked: bool = Field(False, description="They withdrew once; a new agreement leaves this standing")
    decay_initiated: Optional[datetime] = Field(None, description="When they last withdrew")
    agreed_at: Optional[datetime] = Field(
        None, description="When they last agreed to something; None: from before 3.1.5, which did not write it down"
    )
    renewed_in: Optional[str] = Field(
        None, description="The place the agent runs in where they wrote last (``agreements.this_place``)"
    )
    told: bool = Field(True, description="They have read what a temporary agreement means")
    forget_before: Optional[datetime] = Field(
        None, description="What is older than this is forgotten, or is about to be"
    )
    forgotten_at: Optional[datetime] = Field(None, description="When the last of it was gone")
    waiting_tasks: List[str] = Field(default_factory=list, description="Tasks that had to stay: a question that waits")
    look_again_at: Optional[datetime] = Field(None, description="When to forget what an answered question left behind")
    chat_rows_owed: bool = Field(False, description="The rows of the old chat are still in the store, shown to nobody")
    chat_rows_tried_at: Optional[datetime] = Field(None, description="When it was last tried to delete them")

    @field_validator(
        "expires_at",
        "decay_initiated",
        "agreed_at",
        "forget_before",
        "forgotten_at",
        "look_again_at",
        "chat_rows_tried_at",
        mode="before",
    )
    @classmethod
    def _no_text_is_no_time(cls, value: object) -> object:
        return value or None

    @field_validator(
        "expires_at",
        "decay_initiated",
        "agreed_at",
        "forget_before",
        "forgotten_at",
        "look_again_at",
        "chat_rows_tried_at",
    )
    @classmethod
    def _in_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value

    @field_validator("waiting_tasks", mode="before")
    @classmethod
    def _nothing_waits(cls, value: object) -> object:
        return value or []

    @field_validator("revoked", "chat_rows_owed", mode="before")
    @classmethod
    def _not_said_is_no(cls, value: object) -> object:
        return bool(value)

    def over(self, now: datetime) -> bool:
        """It has run out or was withdrawn, and no new one has begun."""
        ended = self.ended_at()
        return self.stream == ConsentStream.TEMPORARY and ended is not None and ended <= now

    def ended_at(self) -> Optional[datetime]:
        """When it ends or has ended; None: it does not."""
        return self.decay_initiated if self.withdrawn() else self.expires_at

    def withdrawn(self) -> bool:
        """It ended because its person withdrew it, and they have not agreed to a new one since.

        That it was renewed later means nothing: one agent can run in several places (CIRISAgent#840), and what it
        renews in one by itself, before it has heard of the withdrawal in another, does not take back their word."""
        if not self.revoked or self.decay_initiated is None:
            return False
        if self.agreed_at is not None:
            return self.agreed_at <= self.decay_initiated
        return self.expires_at is not None and self.expires_at <= self.decay_initiated

    def broken_off(self) -> bool:
        """The forgetting was begun and did not come to its end."""
        return self.forget_before is not None and (self.forgotten_at is None or self.forgotten_at < self.forget_before)

    def forgotten(self) -> bool:
        """What came before the end of this agreement is gone."""
        if self.broken_off() or self.forgotten_at is None:
            return False
        ended = self.ended_at()
        return ended is None or self.forgotten_at >= ended


__all__ = ["Agreement", "NO_ONE_PERSON", "TEMPORARY_TERM"]
