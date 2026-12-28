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

    def agent_graph_changes(self, since: int) -> Optional[str]:
        self.asked.append(since)
        return None if self.answer is None else json.dumps(self.answer)

    def put_everything_again(self, _stop: Any) -> PutAgain:
        self.puts += 1
        return self.put

    def says(self, **what: Any) -> None:
        assert self.answer is not None
        self.answer.update(what)


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    node = Node()
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(agent_graph_changes=node.agent_graph_changes))
    monkeypatch.setattr(agent_graph_watch, "put_everything_again", node.put_everything_again)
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

    # What was written while the agent had no owner is in no record.
    node.says(not_ready="agent_without_owner")
    await watch.look()
    node.says(not_ready=None)
    await watch.look()
    assert node.puts == 3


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
