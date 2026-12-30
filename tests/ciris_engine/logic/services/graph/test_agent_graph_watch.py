"""The brain is told what the agent wrote in its other places (CIRISAgent#840)."""

import asyncio
import json
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from ciris_engine.logic.services.graph import agent_graph_watch
from ciris_engine.logic.services.graph.agent_graph_watch import SECONDS_AFTER_FAILING, SECONDS_BETWEEN, AgentGraphWatch
from ciris_engine.schemas.persistence.agent_records import AgentGraphChanges, PutAgain


class Node:
    """What ``ciris_server.agent_graph_changes`` answers, and what is put into the records when it is time to."""

    def __init__(self) -> None:
        self.answer: Optional[Dict[str, Any]] = {"next": 0, "all": False, "nodes": [], "places": 1, "keyless": 0}
        self.asked: List[int] = []
        self.put = PutAgain()
        self.puts = 0
        self.noted: Optional[str] = None

    def agent_graph_changes(self, since: int) -> Optional[str]:
        self.asked.append(since)
        return None if self.answer is None else json.dumps(self.answer)

    def put_everything_again(self, _stop: Any, _rest: Any) -> PutAgain:
        self.puts += 1
        return self.put

    def is_put(self, agent: str) -> bool:
        return self.noted == agent

    def note_put(self, agent: Optional[str]) -> None:
        self.noted = agent

    def says(self, **what: Any) -> None:
        assert self.answer is not None
        self.answer.update(what)


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    node = Node()
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(agent_graph_changes=node.agent_graph_changes))
    for name in ("put_everything_again", "is_put", "note_put"):
        monkeypatch.setattr(agent_graph_watch, name, getattr(node, name))
    return node


@pytest.fixture
def told() -> List[AgentGraphChanges]:
    return []


@pytest.fixture
def watch(node: Node, told: List[AgentGraphChanges]) -> AgentGraphWatch:
    async def listener(changes: AgentGraphChanges) -> None:
        told.append(changes)

    watch = AgentGraphWatch()
    watch.add_listener(listener)
    watch.add_listener(listener)  # a second start of whoever listens
    return watch


@pytest.mark.asyncio
async def test_a_listener_hears_of_what_changed_and_of_nothing_else(
    node: Node, watch: AgentGraphWatch, told: List[AgentGraphChanges]
) -> None:
    await watch.look()
    assert told == []

    node.says(next=3, nodes=[{"scope": "LOCAL", "node_id": "consent/42"}])
    await watch.look()
    assert [n.node_id for n in told[0].nodes] == ["consent/42"] and not told[0].all

    node.says(nodes=[])
    await watch.look()
    assert len(told) == 1
    assert node.asked == [0, 0, 3], "it asks from where it was"


@pytest.mark.asyncio
async def test_what_was_there_before_the_agent_had_records_is_put_once_for_each_agent(
    node: Node, watch: AgentGraphWatch
) -> None:
    node.says(agent=None, not_ready="agent_without_owner")
    await watch.look()
    assert node.puts == 0

    node.says(agent="agent-1", not_ready=None)
    await watch.look()
    await watch.look()
    assert node.puts == 1

    # The key of this place was added to another agent: what it kept is that agent's now, and has no record as such.
    node.says(agent="agent-2")
    await watch.look()
    assert node.puts == 2

    # What was written while the agent had no owner is in no record. Where nothing was, nothing is put again.
    node.says(not_ready="agent_without_owner")
    await watch.look()
    node.says(not_ready=None)
    await watch.look()
    assert node.puts == 2
    node.says(not_ready="agent_without_owner")
    await watch.look()
    node.note_put(None)  # as the write of it does
    node.says(not_ready=None)
    await watch.look()
    assert node.puts == 3


@pytest.mark.asyncio
async def test_what_stayed_out_meanwhile_is_made_good_within_the_hour(
    node: Node, watch: AgentGraphWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server runs for weeks, and what one write missed would be missing in the other places until its next start."""
    node.says(agent="agent-1")
    await watch.look()
    node.note_put(None)  # as a write does that could not be recorded for a moment
    await watch.look()
    assert node.puts == 1
    monkeypatch.setattr(agent_graph_watch, "SECONDS_TO_MAKE_GOOD", 0.0)
    await watch.look()
    await watch.look()
    assert node.puts == 2


@pytest.mark.asyncio
async def test_a_start_puts_nothing_that_was_put_before(node: Node) -> None:
    """With a year of memory that would be minutes of work for a phone, at every start."""
    node.says(agent="agent-1")
    for _ in range(2):
        await AgentGraphWatch().look()
    assert node.puts == 1


@pytest.mark.asyncio
async def test_whoever_listens_hears_who_owns_the_agent(
    node: Node, watch: AgentGraphWatch, told: List[AgentGraphChanges]
) -> None:
    node.says(agent="agent-1", owner="her")
    await watch.look()
    await watch.look()
    assert [changes.owner for changes in told] == ["her"], "once, though nothing has changed"

    late: List[AgentGraphChanges] = []

    async def listens(changes: AgentGraphChanges) -> None:
        late.append(changes)

    watch.add_listener(listens)
    await watch.look()
    assert [changes.owner for changes in late] == ["her"]

    node.says(of_another_owner=True)
    await watch.look()
    assert late[-1].of_another_owner


@pytest.mark.asyncio
async def test_in_how_many_places_the_agent_runs(
    node: Node, watch: AgentGraphWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody's 14 days run out by the records of one place while it is not known whether there are others."""
    assert watch.places == 0
    node.says(places=0, not_ready="not_synced")
    await watch.look()
    assert watch.places == 0
    node.says(places=2, not_ready=None)
    await watch.look()
    assert watch.places == 2
    node.says(places=0, not_ready="waiting")
    await watch.look()
    assert watch.places == 2, "as it last said"
    node.says(places=0, not_ready="agent_without_owner")
    await watch.look()
    assert watch.places == 1, "an agent that nobody owns is given no other place"

    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace())
    assert AgentGraphWatch().places == 1, "an earlier ciris-server knows one place only"


@pytest.mark.asyncio
async def test_without_any_answer_it_is_one_place(
    node: Node, watch: AgentGraphWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The node keeps the agent's graph in the process it runs in. Where none does, no other place writes here."""
    node.answer = None
    watch.start()
    assert watch.places == 0
    monkeypatch.setattr(agent_graph_watch, "SECONDS_TO_ANSWER", 0.0)
    await asyncio.sleep(0.01)
    assert watch.places == 1
    await watch.stop()


@pytest.mark.asyncio
async def test_what_reads_otherwise_after_it_was_put_is_told_too(
    node: Node, watch: AgentGraphWatch, told: List[AgentGraphChanges]
) -> None:
    node.says(agent="agent-1")
    node.put = PutAgain(nodes=5)
    await watch.look()
    assert told == []

    node.says(agent="agent-2")
    node.put = PutAgain(nodes=5, changed=1)
    await watch.look()
    assert len(told) == 1 and told[0].all


@pytest.mark.asyncio
@pytest.mark.parametrize("why, pause", [("waiting", SECONDS_BETWEEN), ("failing", SECONDS_AFTER_FAILING)])
async def test_what_could_not_be_put_is_put_later(node: Node, watch: AgentGraphWatch, why: str, pause: float) -> None:
    node.says(agent="agent-1")
    node.put = PutAgain(nodes=5, unfinished=why)
    assert await watch.look() == pause
    node.put = PutAgain(nodes=9)
    assert await watch.look() == SECONDS_BETWEEN
    await watch.look()
    assert node.puts == 2


@pytest.mark.asyncio
async def test_one_listener_that_fails_does_not_keep_it_from_the_others(
    node: Node, told: List[AgentGraphChanges]
) -> None:
    async def fails(_: AgentGraphChanges) -> None:
        raise RuntimeError("a listener")

    async def listener(changes: AgentGraphChanges) -> None:
        told.append(changes)

    watch = AgentGraphWatch()
    watch.add_listener(fails)
    watch.add_listener(listener)
    node.says(next=1, nodes=[{"scope": "LOCAL", "node_id": "consent/42"}])
    await watch.look()
    assert len(told) == 1


@pytest.mark.asyncio
async def test_it_asks_until_it_is_stopped(
    node: Node, watch: AgentGraphWatch, told: List[AgentGraphChanges], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_graph_watch, "SECONDS_BETWEEN", 0.0)
    node.answer = None  # no node runs yet
    watch.start()
    watch.start()
    await asyncio.sleep(0.05)
    assert node.asked and set(node.asked) == {0} and told == []

    node.answer = {"next": 1, "all": True, "nodes": []}
    async with asyncio.timeout(5):
        while not told:
            await asyncio.sleep(0.01)
    await asyncio.wait_for(watch.stop(), 5)
    asked = len(node.asked)
    await asyncio.sleep(0.05)
    assert len(node.asked) == asked
    await watch.stop()  # twice is once


@pytest.mark.asyncio
async def test_a_node_that_fails_is_asked_again(
    node: Node, watch: AgentGraphWatch, told: List[AgentGraphChanges], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_graph_watch, "SECONDS_BETWEEN", 0.0)
    fine, times = node.agent_graph_changes, []

    def first_fails(since: int) -> Optional[str]:
        times.append(since)
        if len(times) < 3:
            raise RuntimeError("the node")
        return fine(since)

    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(agent_graph_changes=first_fails))
    node.says(next=1, all=True)
    watch.start()
    async with asyncio.timeout(5):
        while not told:
            await asyncio.sleep(0.01)
    await watch.stop()


@pytest.mark.asyncio
async def test_with_a_wheel_that_does_not_say_it_nothing_is_asked(
    watch: AgentGraphWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace())
    watch.start()
    assert watch._task is None
    await watch.stop()
