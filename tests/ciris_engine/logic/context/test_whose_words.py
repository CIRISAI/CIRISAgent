"""A note says whose words it was made from: the engine writes that, a draft can't claim it, and the model doesn't read it.
On a real store."""

import threading
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.context.room_audience import UNKNOWN_PERSON, node_people, node_room, stamp_room
from ciris_engine.logic.context.system_snapshot_helpers import _collect_connected_nodes, _enrich_single_user_profile
from ciris_engine.logic.handlers.memory import memorize_handler
from ciris_engine.logic.handlers.memory.memorize_handler import MemorizeHandler
from ciris_engine.logic.infrastructure.handlers.shared_helpers import build_recalled_node_info, fetch_connected_nodes
from ciris_engine.logic.persistence import add_graph_edge, add_graph_node, get_graph_node
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.runtime.enums import ThoughtStatus
from ciris_engine.schemas.services.graph_core import GraphEdge, GraphNode, GraphScope, NodeType
from ciris_engine.schemas.services.operations import MemoryOpResult, MemoryOpStatus

ANA = "wa-2026-12-27-AAAAAA"
BEN = "wa-2026-12-27-BBBBBB"


@pytest.fixture
def clock() -> TimeService:
    return TimeService()


def _handler(clock: TimeService) -> MemorizeHandler:
    handler = MemorizeHandler.__new__(MemorizeHandler)
    handler.time_service = clock  # type: ignore[misc]
    memory = SimpleNamespace(memorize=AsyncMock(return_value=MemoryOpResult(status=MemoryOpStatus.OK)))
    handler.bus_manager = SimpleNamespace(memory=memory)  # type: ignore[assignment]
    handler.complete_thought_and_create_followup = Mock(side_effect=lambda **said: said["follow_up_content"])  # type: ignore[method-assign]
    return handler


def _act(person: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(channel_context=SimpleNamespace(channel_id="discord_1"), author_id=person)


@pytest.mark.asyncio
async def test_a_note_says_whose_words_it_was_made_from(test_db: str, clock: TimeService) -> None:
    handler = _handler(clock)
    draft = GraphNode(
        id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"tags": [f"from:{BEN}", "horses"]}
    )
    await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
    await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act("unknown"))  # type: ignore[arg-type]
    of_ana, of_nobody = [call.kwargs["node"] for call in handler.bus_manager.memory.memorize.await_args_list]
    assert node_people(of_ana) == [ANA] and node_room(of_ana) == "discord_1", "what the draft claimed does not count"
    assert node_people(of_nobody) == [] and of_nobody.attributes["tags"] == ["horses", "room:discord_1"]


@pytest.mark.asyncio
async def test_an_updated_note_is_of_everybody_whose_words_are_in_it(test_db: str, clock: TimeService) -> None:
    """What is written on a stored note is merged into it. The agent can go over it by itself as well, in a dream or in
    a wakeup, whose tasks carry "system" where a person's id stands otherwise."""
    handler = _handler(clock)
    draft = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "horses"})
    for person in (ANA, BEN, ANA, "unknown", "system"):
        await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(person))  # type: ignore[arg-type]
        add_graph_node(handler.bus_manager.memory.memorize.await_args.kwargs["node"], clock)
    stored = get_graph_node("n", GraphScope.LOCAL)
    assert stored is not None and sorted(node_people(stored)) == [ANA, BEN]


@pytest.mark.asyncio
async def test_what_was_there_before_does_not_become_the_words_of_whoever_adds_to_it(
    test_db: str, clock: TimeService
) -> None:
    """Ben's own node, a room's node and a note of the agent's own do not say whose they are. A note from before 3.1.4
    that was made in Ben's own chat with the agent is Ben's."""

    def stored(node_id: str, kind: NodeType, **says: object) -> str:
        add_graph_node(GraphNode(id=node_id, type=kind, scope=GraphScope.LOCAL, attributes=says), clock)
        return node_id

    nobodys = [
        stored(f"user/{BEN}", NodeType.USER, created_by="UserEnrichment", preferred_language="de"),
        stored("channel/discord_1", NodeType.CHANNEL, name="garden"),
        stored("a-dream", NodeType.CONCEPT, content="x", tags=["room:discord_1"]),
    ]
    bens = stored("older", NodeType.CONCEPT, content="x", tags=[f"room:api_{BEN}"])
    handler = _handler(clock)
    for node_id in [*nobodys, bens] * 2:
        before = get_graph_node(node_id, GraphScope.LOCAL)
        assert before is not None
        draft = GraphNode(id=node_id, type=before.type, scope=GraphScope.LOCAL, attributes={"likes": "tea"})
        await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
        add_graph_node(handler.bus_manager.memory.memorize.await_args.kwargs["node"], clock)
    for node_id in nobodys:
        after = get_graph_node(node_id, GraphScope.LOCAL)
        assert after is not None and node_people(after) == [ANA, UNKNOWN_PERSON], "and it goes on saying so"
    of_both = get_graph_node(bens, GraphScope.LOCAL)
    assert of_both is not None and node_people(of_both) == [ANA, BEN]


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_read_fails_the_act_and_holds_nobody_up(
    test_db: str, clock: TimeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_on: List[threading.Thread] = []

    def refuses(*_: object) -> None:
        asked_on.append(threading.current_thread())
        raise RuntimeError("the store")

    monkeypatch.setattr(memorize_handler, "get_graph_node", refuses)
    handler = _handler(clock)
    draft = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "horses"})
    said = await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
    assert said == "Failed to memorize node 'n': RuntimeError: the store"
    assert handler.complete_thought_and_create_followup.call_args.kwargs["status"] == ThoughtStatus.FAILED
    handler.bus_manager.memory.memorize.assert_not_awaited()
    assert asked_on and asked_on[0] is not threading.main_thread(), "the event loop went on"


@pytest.mark.asyncio
async def test_the_model_does_not_read_whose_words_a_note_was_made_from(test_db: str, clock: TimeService) -> None:
    notes = {
        name: GraphNode(
            id=name,
            type=NodeType.CONCEPT,
            scope=GraphScope.LOCAL,
            attributes={"content": name, "tags": ["horses", f"from:{ANA}"]},
        )
        for name in ("a", "b")
    }
    for note in notes.values():
        add_graph_node(note, clock)
    add_graph_node(GraphNode(id=f"user/{ANA}", type=NodeType.USER, scope=GraphScope.LOCAL, attributes={}), clock)
    for source in ("a", f"user/{ANA}"):
        add_graph_edge(GraphEdge(source=source, target="b", relationship="r", scope=GraphScope.LOCAL))
    recall = AsyncMock(side_effect=lambda query=None, recall_query=None, **_: [notes[(query or recall_query).node_id]])
    connected = await fetch_connected_nodes(notes["a"], SimpleNamespace(memory=SimpleNamespace(recall=recall)), "x")  # type: ignore[arg-type]
    of_person = await _collect_connected_nodes(SimpleNamespace(recall=recall), ANA)  # type: ignore[arg-type]
    shown = [build_recalled_node_info(notes["a"]), *connected, *of_person]
    assert [node.attributes["tags"] for node in shown] == [["horses"]] * 3
    notes[f"user/{ANA}"] = GraphNode(
        id=f"user/{ANA}", type=NodeType.USER, scope=GraphScope.LOCAL, attributes={"tags": ["kind", f"from:{ANA}"]}
    )
    memory = SimpleNamespace(
        recall=AsyncMock(side_effect=lambda query: [notes[query.node_id]] if query.node_id in notes else [])
    )
    profile = await _enrich_single_user_profile(ANA, memory, "x")  # type: ignore[arg-type]
    assert profile is not None and profile.memorized_attributes["tags"] == '["kind"]'


def test_a_note_keeps_its_room_when_nobody_is_named() -> None:
    node = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "x"})
    assert stamp_room(node, "discord_1").attributes == {"content": "x", "tags": ["room:discord_1"]}
