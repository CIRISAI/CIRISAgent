"""A store that records what the agent keeps, for tests with a wheel that does not yet (CIRISAgent#840).

The graph is a real one, in SQLite, written through the wheel's own engine. Only persist's ``agent_graph_*`` methods
are put over it here, and they say what persist 63.7.0 says of them. What only persist can answer, how the words of two
places come together, is tested there and with two real nodes in CIRISServer.
"""

import json
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

import pytest

from ciris_engine.logic.persistence._substrate import Engine


class EngineWithRecords:
    """The wheel's engine with the methods for what the agent keeps."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        #: What is recorded, by scope and id: the node as it was put last.
        self.nodes: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.edges: Dict[str, Dict[str, Any]] = {}
        self.forgotten: Set[Tuple[str, str]] = set()
        #: Why no record can be made, for every node or for one.
        self.reason: Optional[str] = None
        self.reasons: Dict[str, str] = {}
        #: Called before a node is written by either door, with its id: another writer who comes in between.
        self.before_put: Callable[[str], None] = lambda node_id: None
        self.puts: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._engine, name)

    def write_elsewhere(self, node_id: str, scope: str, **attributes: Any) -> None:
        """What another place wrote of a node, brought to this graph."""
        node = json.loads(self._engine.cirisgraph_get_node(node_id, scope))
        read = node["version"]
        node["attributes"] = {**node["attributes"], **attributes}
        self._engine.cirisgraph_upsert_node(json.dumps({**node, "version": read + 1}), read)

    def cirisgraph_upsert_node(self, node_json: str, expected_version: int) -> Any:
        self.before_put(json.loads(node_json)["node_id"])
        return self._engine.cirisgraph_upsert_node(node_json, expected_version)

    def agent_graph_put_node(self, node_json: str, expected_version: int) -> str:
        node = json.loads(node_json)
        self.before_put(node["node_id"])
        self.puts.append(node["node_id"])
        self._engine.cirisgraph_upsert_node(node_json, expected_version)
        now = json.loads(self._engine.cirisgraph_get_node(node["node_id"], node["scope"]))
        reason = self.reason or self.reasons.get(node["node_id"])
        if reason is None:
            self.nodes[(node["scope"], node["node_id"])] = node
        return self._answer(now["version"], reason)

    def agent_graph_put_edge(self, edge_json: str) -> str:
        edge = json.loads(edge_json)
        if any((edge["scope"], edge[end]) in self.forgotten for end in ("source_node_id", "target_node_id")):
            return self._answer(0, "node_forgotten")
        self._engine.cirisgraph_upsert_edge(edge_json)
        if self.reason is None:
            self.edges[edge["edge_id"]] = edge
        return self._answer(0, self.reason)

    def agent_graph_forget_node(self, node_id: str, scope: str) -> bool:
        there = self._engine.cirisgraph_delete_node(node_id, scope, True)
        recorded = self.nodes.pop((scope, node_id), None) is not None
        self.forgotten.add((scope, node_id))
        return bool(there or recorded)

    @staticmethod
    def _answer(version: int, reason: Optional[str]) -> str:
        answer: Dict[str, Any] = {"version": version, "recorded": reason is None}
        if reason is not None:
            answer["reason"] = reason
        return json.dumps(answer)


@pytest.fixture
def records_engine(persist_engine: Engine) -> Iterator[EngineWithRecords]:
    """The wired engine of a test, with records. ``persist_engine`` takes it away again."""
    from ciris_engine.logic.persistence.models.graph import set_persist_engine

    engine = EngineWithRecords(persist_engine)
    set_persist_engine(engine)  # type: ignore[arg-type]
    yield engine
