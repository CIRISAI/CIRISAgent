"""Putting what the agent keeps into its records once more (CIRISAgent#840).

A write goes into the node's record as it is made (``graph.add_graph_node``). What was written while no record could be
made is in none: with an older wheel, while nobody owned the agent, after its key's record had ended, or as the agent
this place was before its key was added to another one. So everything is put again as soon as the node names an agent
that it was not put as here, after each update, and after something has stayed out. What a record already says is not
written twice.

A phone does this beside everything else: what the agent needs first goes first, and after each node it rests for as
long as that took.
"""

import json
import logging
import time
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.persistence._substrate import Conflict, Engine
from ciris_engine.logic.persistence.db.paging import next_page_cursor
from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.persistence.models.kept_nodes import KEPT_TYPES, is_kept
from ciris_engine.schemas.persistence.agent_records import AgentPut, PutAgain, StoredEdge, StoredNode
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

_PAGE = 100

#: Who the agent is, what people have agreed to, how it is set and whom it knows. Then everything else.
_FIRST: Tuple[NodeType, ...] = (
    NodeType.IDENTITY,
    NodeType.IDENTITY_AMENDMENT,
    NodeType.CONSENT,
    NodeType.DECAY,
    NodeType.CONFIG,
    NodeType.USER,
    NodeType.CHANNEL,
)

#: The longest rest after one node.
_LONGEST_REST = 2.0

#: A note of this place's: as which agent everything here was put, and by which version of the software.
_PUT = "agent_records/put"

#: This many failures and it is the store that fails, not one node: everything is put again later.
_FAILURES_BEFORE_GIVING_UP = 20


class _Again:
    """One round over everything the agent keeps in this store."""

    def __init__(self, engine: Engine, stop: Callable[[], bool], rest: Callable[[float], object]) -> None:
        self._engine = engine
        self._stop = stop
        self._rest = rest
        self._ends: Dict[str, bool] = {}
        self._edges_put: Set[str] = set()
        self.out = PutAgain()

    def run(self) -> PutAgain:
        scopes = sorted(graph.PERSIST_SCOPES)
        with_edges = [s for s in scopes if self._engine.cirisgraph_count_edges(s)]
        for node_type in (*_FIRST, *sorted(KEPT_TYPES - frozenset(_FIRST))):
            for scope in scopes:
                for node in self._nodes(scope, node_type.value):
                    if is_kept(node_type, node.node_id):
                        began = time.monotonic()
                        self._put_node(node)
                        self._put_edges_of(node.node_id, with_edges)
                        self._rest(min(time.monotonic() - began, _LONGEST_REST))
                    if self.out.unfinished is None and self._stop():
                        self.out.unfinished = "stopped"
                    if self.out.unfinished is not None:
                        return self.out
        return self.out

    def _nodes(self, scope: str, node_type: str) -> Iterator[StoredNode]:
        wanted = json.dumps({"scope": scope, "node_type": node_type})
        cursor: Optional[str] = None
        while True:
            page = json.loads(self._engine.cirisgraph_query_nodes(wanted, cursor, _PAGE))
            for item in page["items"]:
                yield StoredNode.model_validate(item)
            cursor = next_page_cursor(page)
            if not page["items"] or cursor is None:
                return

    def _put_node(self, node: StoredNode) -> None:
        """Put a node as the store has it: the time it was written stays, which says what stands against what."""
        as_read = node.version
        try:
            for _ in range(graph.ATTEMPTS):
                try:
                    answer = self._engine.agent_graph_put_node(node.model_dump_json(), node.version)
                except Conflict:
                    # Another place's words have just been brought to it, or somebody here has written it.
                    now = self._engine.cirisgraph_get_node(node.node_id, node.scope)
                    if now is None:
                        return
                    node = StoredNode.model_validate_json(now)
                    continue
                put = AgentPut.model_validate_json(answer)
                if self._counted(put):
                    self.out.nodes += 1
                    self.out.changed += put.version != as_read
                return
            # It changes faster than it can be read: whoever writes it puts it as well.
        except Exception:
            self._failed("node", node.node_id, node.scope)

    def _put_edges_of(self, node_id: str, scopes: List[str]) -> None:
        for scope in scopes:
            for item in json.loads(self._engine.cirisgraph_get_edges_for_node(node_id, scope, "both", None)):
                edge = StoredEdge.model_validate(item)
                if self.out.unfinished is not None or edge.edge_id in self._edges_put:
                    continue
                self._edges_put.add(edge.edge_id)
                if all(self._end_is_kept(end, scope) for end in (edge.source_node_id, edge.target_node_id)):
                    self._put_edge(edge)

    def _put_edge(self, edge: StoredEdge) -> None:
        try:
            put = AgentPut.model_validate_json(self._engine.agent_graph_put_edge(edge.model_dump_json()))
            self.out.edges += self._counted(put)
        except Exception:
            self._failed("edge", edge.edge_id, edge.scope)

    def _end_is_kept(self, node_id: str, scope: str) -> bool:
        kept = self._ends.get(node_id)
        if kept is None:
            kept = self._ends[node_id] = graph.end_is_kept(self._engine, node_id, scope)
        return kept

    def _counted(self, put: AgentPut) -> bool:
        """Whether it was put. A reason that is not the node's own holds for all of them: there is no use in going on."""
        if put.recorded or put.reason in graph.STAYS_HERE:
            return True
        if put.reason != graph.NODE_FORGOTTEN:
            self.out.unfinished = put.reason or "not recorded"
        return False

    def _failed(self, what: str, name: str, scope: str) -> None:
        logger.warning("could not put the %s %s/%s into its record", what, name, scope, exc_info=True)
        self.out.failed += 1
        if self.out.failed >= _FAILURES_BEFORE_GIVING_UP:
            self.out.unfinished = "failing"


def put_everything_again(
    stop: Callable[[], bool] = lambda: False, rest: Callable[[float], object] = time.sleep
) -> PutAgain:
    """Put every node and edge the agent keeps in this store into its record. Takes a while where there are many that
    have none, so not on the event loop; ``stop`` ends it early, and ``rest`` is how it waits after each node."""
    engine = graph.get_persist_engine()
    if engine is None or not graph.keeps_records(engine):
        return PutAgain(unfinished="no records")
    return _Again(engine, stop, rest).run()


def _put_as() -> JSONDict:
    note = graph.get_graph_node(_PUT, GraphScope.LOCAL)
    return note.attributes if note is not None and isinstance(note.attributes, dict) else {}


def is_put(agent: str) -> bool:
    """Whether everything the agent keeps here was put as this agent, by this version, and nothing stayed out since."""
    noted = _put_as()
    return noted.get("agent") == agent and noted.get("software") == CIRIS_VERSION


def something_stayed_out() -> None:
    """The agent wrote something that could not be recorded for now."""
    if _put_as().get("agent") is not None:
        note_put(None)


def note_put(agent: Optional[str]) -> None:
    """Write down that everything was put as this agent. None: something stayed out, and all of it is put once more."""
    from ciris_engine.logic.services.lifecycle.time import TimeService

    graph.add_graph_node(
        GraphNode(
            id=_PUT,
            type=NodeType.CONFIG,
            scope=GraphScope.LOCAL,
            # Not `version`: that is a number in every node, and the app's memory page fails on a word in its place.
            attributes={"agent": agent, "software": CIRIS_VERSION},
            updated_by="agent_graph",
        ),
        TimeService(),
    )


__all__ = ["is_put", "note_put", "put_everything_again", "something_stayed_out"]
