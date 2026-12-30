"""Following what the agent writes in its other places (CIRISAgent#840).

One agent can run on several devices of its owner's. The node in this process brings what it wrote on the others into
this store's graph, and says which nodes that changed (``ciris_server.agent_graph_changes``). Whoever in the brain holds
a copy of something it once read from the graph is told here and reads it again: a person who has withdrawn their
consent in one place has withdrawn it in all of them, and a setting made in one is in force in the others.

It is a part of the memory service, started and stopped with it.
"""

import asyncio
import logging
import threading
import time
from typing import Awaitable, Callable, List, Optional

from ciris_engine.logic.persistence.models.agent_graph import is_put, note_put, put_everything_again
from ciris_engine.schemas.persistence.agent_records import AgentGraphChanges

logger = logging.getLogger(__name__)

#: The question reads the node's memory only.
SECONDS_BETWEEN = 5.0
#: After everything could not be put again because the store failed.
SECONDS_AFTER_FAILING = 600.0
#: How long a stop waits for the write that is being made.
SECONDS_TO_STOP = 10.0
#: After this long without an answer no node in this process keeps the agent's graph, and none will.
SECONDS_TO_ANSWER = 180.0
#: How long after everything was put it is asked whether something has stayed out since.
SECONDS_TO_MAKE_GOOD = 3600.0

#: Why nothing is recorded where nobody owns the agent.
NOBODYS = "agent_without_owner"

#: Told what other places changed. With ``changes.all`` anything may have changed, whatever ``changes.nodes`` names.
AgentGraphListener = Callable[[AgentGraphChanges], Awaitable[None]]


def _node_follows_the_agent() -> bool:
    """Whether this wheel's node says what it brings (ciris-server 0.7.11)."""
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except ImportError:
        return False
    return callable(getattr(ciris_server, "agent_graph_changes", None))


def _ask_node(since: int) -> Optional[AgentGraphChanges]:
    """None where no node keeps the agent's graph: none runs in this process yet, or its key is the agent's too."""
    import ciris_server

    answer = ciris_server.agent_graph_changes(since)
    return AgentGraphChanges.model_validate_json(answer) if isinstance(answer, str) else None


class AgentGraphWatch:
    """Asks the node every few seconds what other places changed, and tells whoever holds a copy."""

    def __init__(self) -> None:
        self._listeners: List[AgentGraphListener] = []
        self._since = 0
        self._places = 0
        self._began: Optional[float] = None
        self._owner_told: Optional[str] = None
        #: The agent as whose nodes everything here was put last, and when that was asked last.
        self._put_as: Optional[str] = None
        self._asked_at = 0.0
        self._task: Optional["asyncio.Task[None]"] = None
        self._stopping = threading.Event()  # read by the worker that puts the nodes

    @property
    def places(self) -> int:
        """In how many places the agent runs; 0 while the node has not said so yet."""
        if self._places or not _node_follows_the_agent():
            return self._places or 1  # with an earlier ciris-server an agent runs in one place
        waited = 0.0 if self._began is None else time.monotonic() - self._began
        return 1 if waited > SECONDS_TO_ANSWER else 0

    def add_listener(self, listener: AgentGraphListener) -> None:
        """Have ``listener`` told of every change from now on. Adding it twice is adding it once."""
        if listener not in self._listeners:
            self._listeners.append(listener)
            self._owner_told = None  # it has not heard who owns the agent

    def start(self) -> None:
        """Begin to ask, where there is somebody to ask."""
        if self._task is None and _node_follows_the_agent():
            self._stopping.clear()
            self._began = time.monotonic()
            self._task = asyncio.create_task(self._run(), name="agent_graph_watch")

    async def stop(self) -> None:
        """Ask no more. A write that is being made is waited for."""
        self._stopping.set()
        task, self._task = self._task, None
        if task is None:
            return
        _done, pending = await asyncio.wait({task}, timeout=SECONDS_TO_STOP)
        for late in pending:
            late.cancel()

    async def _run(self) -> None:
        failing = False
        while not self._stopping.is_set():
            pause = SECONDS_BETWEEN
            try:
                pause = await self.look()
                failing = False
            except Exception:
                # Once: it is asked again every few seconds.
                logger.log(logging.DEBUG if failing else logging.WARNING, "the agent's node was no help", exc_info=True)
                failing = True
            await self._sleep(pause)

    async def _sleep(self, seconds: float) -> None:
        end = asyncio.get_running_loop().time() + seconds
        while not self._stopping.is_set() and (left := end - asyncio.get_running_loop().time()) > 0:
            await asyncio.sleep(min(left, 0.5))

    async def look(self) -> float:
        """Ask once, and act on the answer. How long to wait before the next time."""
        changes = await asyncio.to_thread(_ask_node, self._since)
        if changes is None:
            return SECONDS_BETWEEN
        self._began = None  # it answers: whatever it does not say yet is still to come
        if changes.not_ready is None:
            self._places = changes.places
        elif changes.not_ready == NOBODYS:
            self._places = 1  # an agent that nobody owns is given no other place
        pause = await self._put_again(changes)
        self._since = changes.next
        if changes.all or changes.nodes or changes.of_another_owner or changes.owner != self._owner_told:
            await self._tell(changes)
            self._owner_told = changes.owner
        return pause

    async def _put_again(self, changes: AgentGraphChanges) -> float:
        """Put everything the agent keeps here, once for each agent this place has been, and again when something has
        stayed out since."""
        agent = changes.agent if changes.not_ready is None else None
        lately = time.monotonic() - self._asked_at < SECONDS_TO_MAKE_GOOD
        if agent is None or (agent == self._put_as and lately):
            self._put_as = agent
            return SECONDS_BETWEEN
        self._asked_at = time.monotonic()
        if await asyncio.to_thread(is_put, agent):
            self._put_as = agent
            return SECONDS_BETWEEN
        put = await asyncio.to_thread(put_everything_again, self._stopping.is_set, self._stopping.wait)
        if put.nodes or put.edges or put.failed:
            logger.info(
                "put %d nodes and %d edges into the agent's records (%d nodes changed, %d failed); it runs in %d places",
                put.nodes,
                put.edges,
                put.changed,
                put.failed,
                changes.places,
            )
        if put.unfinished is None:
            self._put_as = agent
            await asyncio.to_thread(note_put, agent)
        else:
            logger.info("not everything the agent keeps is in its records yet: %s", put.unfinished)
        # What was put as this place wrote it can read otherwise now: another place had said something later.
        changes.all = changes.all or put.changed > 0
        return SECONDS_AFTER_FAILING if put.unfinished == "failing" else SECONDS_BETWEEN

    async def _tell(self, changes: AgentGraphChanges) -> None:
        for listener in self._listeners:
            try:
                await listener(changes)
            except Exception:
                logger.exception("a listener failed on what another place of the agent changed")


__all__ = ["AgentGraphListener", "AgentGraphWatch"]
