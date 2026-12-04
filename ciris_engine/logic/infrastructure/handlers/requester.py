"""Who asked for the task an action runs under, and whether the consciences released that action.

The engine's facts behind three ACTION_RESULT members of trace format 4.0.0 (RATCHET crc-v1e, sections 1 and 5):
``requester_kind``, ``requester_id`` and ``benefit_exchanged``. They are read once per dispatch, here, and carried on
the :class:`ActionResponse`; the trace emitter turns them into the three members.

- The requester is the verified sender of the message the thought answers (``verified_sender_of``: the thought's own
  sender first, then the task's), the same subject a prompt's context manifest names. No verified sender: nobody
  requested the task (wakeup, a task the agent started itself).
- The owner is the node's named owner (``read_owner_record``), matched by subject id, as intake matches it. A Wise
  Authority who is not the owner is not the owner. An unread owner is None, never "not the owner": a reader must not
  count an exchange with another on a reading it does not have.
- Released: the action handed to dispatch is the one a conscience pass judged, every required faculty ran and passed
  it, and nothing overrode it. The engine's fallback after a stopped last attempt is an override, so it is not
  released.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any, Optional

from ciris_engine.logic.formatters.verified_sender import verified_sender_of
from ciris_engine.schemas.processors.core import ConscienceApplicationResult
from ciris_engine.schemas.runtime.reviewed_action_admission import REQUIRED_REVIEW_FACULTIES
from ciris_engine.schemas.services.runtime_control import RequesterFacts

logger = logging.getLogger(__name__)

#: The facts of the dispatch in flight. Set by ``ActionDispatcher.dispatch`` and read where the dispatcher reports
#: ACTION_COMPLETE, so every response it builds (ran, refused, failed) carries the same reading.
_CURRENT: contextvars.ContextVar[Optional[RequesterFacts]] = contextvars.ContextVar("requester_facts", default=None)


def released_by_conscience(action_selection_result: Any) -> bool:
    """Whether dispatch was handed the action a conscience pass judged and passed, with every required faculty run."""
    result = action_selection_result
    if not isinstance(result, ConscienceApplicationResult):
        return False
    if result.overridden or result.conscience_unavailable:
        return False
    return REQUIRED_REVIEW_FACULTIES <= set(result.review_passes)


def requester_subject_id(thought: Any, task: Any) -> Optional[str]:
    """The verified subject id of whoever asked for this; None when nobody did."""
    sender = verified_sender_of(thought, task)
    user_id = sender.user_id if sender is not None else None
    return user_id if isinstance(user_id, str) and user_id else None


async def _is_owner(subject_id: str) -> Optional[bool]:
    try:
        from ciris_engine.logic.utils.node_ownership import read_owner_record

        record = await read_owner_record()
    except Exception as exc:  # noqa: BLE001 - an unread owner is unknown, not "another"
        logger.debug("requester: the node owner could not be read (%s)", type(exc).__name__)
        return None
    if record is None:
        return None
    return record.wa_id == subject_id


async def read_requester_facts(action_selection_result: Any, thought: Any, task: Any) -> RequesterFacts:
    """The requester and release facts of one dispatch."""
    subject_id = requester_subject_id(thought, task)
    return RequesterFacts(
        subject_id=subject_id,
        is_owner=await _is_owner(subject_id) if subject_id is not None else None,
        released_by_conscience=released_by_conscience(action_selection_result),
    )


def set_current(facts: Optional[RequesterFacts]) -> "contextvars.Token[Optional[RequesterFacts]]":
    return _CURRENT.set(facts)


def reset_current(token: "contextvars.Token[Optional[RequesterFacts]]") -> None:
    _CURRENT.reset(token)


def current() -> Optional[RequesterFacts]:
    return _CURRENT.get()
