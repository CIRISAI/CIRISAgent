"""What the agent decides once for all the places it runs in: its wakeup and its shutdown (CIRISAgent#840).

Processes that share a database agree through the shared task in it (``persistence/models/tasks.py``). Places with
stores of their own agree through a record of the agent's, which its nodes carry between them: the rule is the node's
(``ciris_server.agent_who_decides``), and it is asked before the shared task is claimed.

This is no lock. Places that cannot reach each other each decide, and so does one that has waited five minutes for
another. Where there is nobody to ask, or anything fails, the place that was asked decides.
"""

import asyncio
import logging
from typing import Optional

from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.persistence.agent_records import Decider, WhoDecides
from ciris_engine.schemas.runtime.enums import TaskStatus

logger = logging.getLogger(__name__)

#: Just after a start the node waits up to fifteen seconds to be linked to another, and eight for one that is linked to
#: answer. More than this is a node that does not answer.
SECONDS_TO_ANSWER = 30.0


def _ask(what: str, asked_ms: int) -> Optional[WhoDecides]:
    """None where no node keeps the agent's graph, or its wheel is older than ciris-server 0.7.11."""
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    ask = getattr(ciris_server, "agent_who_decides", None)
    answer = ask(what, asked_ms) if callable(ask) else None
    return WhoDecides.model_validate_json(answer) if isinstance(answer, str) else None


def _tell(what: str, asked_ms: int, outcome: Optional[str], why: Optional[str]) -> None:
    import ciris_server

    ciris_server.agent_has_decided(what, asked_ms, outcome, why)


class DecidedOnce:
    """One question this process is asked once: ``wakeup`` or ``shutdown``."""

    def __init__(self, what: str, time_service: TimeServiceProtocol) -> None:
        self._what = what
        self._time_service = time_service
        self._asked_ms: Optional[int] = None
        #: Whether other places may be waiting for what this one says.
        self._decides = False

    async def who(self) -> WhoDecides:
        """Who decides. Ask again as long as it is another place."""
        if self._asked_ms is None:
            self._asked_ms = int(self._time_service.now().timestamp() * 1000)
        try:
            who = await asyncio.wait_for(asyncio.to_thread(_ask, self._what, self._asked_ms), SECONDS_TO_ANSWER)
        except Exception as e:
            logger.warning(f"The agent's node does not say who decides its {self._what}, so this place does: {e!r}")
            who = None
        self._decides = who is not None and who.who is Decider.HERE
        return who or WhoDecides(who=Decider.HERE)

    async def answered(self, outcome: Optional[TaskStatus], why: Optional[str] = None) -> None:
        """Tell the other places what it came to here, once. None: this place could not, so another one decides."""
        if not self._decides or self._asked_ms is None:
            return
        self._decides = False
        word = outcome.value if outcome is not None else None
        try:
            await asyncio.wait_for(asyncio.to_thread(_tell, self._what, self._asked_ms, word, why), SECONDS_TO_ANSWER)
        except Exception as e:
            logger.warning(f"The agent's other places are not told of its {self._what}: {e!r}")
