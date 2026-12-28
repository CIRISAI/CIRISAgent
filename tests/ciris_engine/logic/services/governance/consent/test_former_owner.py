"""Another owner is handed nothing of the former one's, and nobody's words go by mistake (CIRISAgent#840).

On a real store. What ciris-server does when somebody else owns the agent, taking what the agent kept out of the graph, is
played by deleting those nodes.
"""

import os
import sqlite3
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional

import pytest
import pytest_asyncio

from ciris_engine.logic.persistence import get_graph_node, get_task_by_id
from ciris_engine.logic.persistence.models.graph import get_nodes_by_type, get_persist_engine
from ciris_engine.logic.persistence.models.kept_nodes import is_kept
from ciris_engine.logic.persistence.models.tasks import walk_tasks
from ciris_engine.schemas.persistence.agent_records import AgentGraphChanges
from ciris_engine.schemas.runtime.enums import TaskOrigin, TaskStatus
from ciris_engine.schemas.services.graph_core import GraphScope, NodeType
from tests.ciris_engine.logic.services.governance.consent.test_forgetting import (  # noqa: F401 - fixtures
    ANA,
    BEN,
    WORDS,
    Clock,
    Home,
    owner_is,
)

FIRST, SECOND = "sha-256:the-first-owner", "sha-256:the-second-owner"


@pytest_asyncio.fixture
async def home(test_db: str, tmp_path: Path, owner_is: Dict[str, Optional[bool]]) -> AsyncIterator[Home]:  # noqa: F811
    if not hasattr(get_persist_engine(), "correlation_delete_many"):
        pytest.skip("this wheel's store cannot delete chat rows")
    made = Home(Clock(), tmp_path)
    await made.consent.start()
    yield made
    await made.consent.stop()


async def _says(home: Home, owner: Optional[str], went: bool = False) -> None:  # noqa: F811
    changes = AgentGraphChanges(next=1, all=False, agent="agent-1", places=1, owner=owner, of_another_owner=went)
    await home.consent.on_agent_graph_changes(changes)


def _node_takes_what_was_kept() -> None:
    """As ciris-server does: whatever the agent kept is out of the graph, its services' notes are not."""
    engine = get_persist_engine()
    assert engine is not None
    for scope in GraphScope:
        for kind in NodeType:
            for node in get_nodes_by_type(kind.value, scope):
                if is_kept(kind, node.id):
                    engine.cirisgraph_delete_node(node.id, scope.value.upper(), True)


def _tables_with(path: str, word: str) -> List[str]:
    found = []
    store = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    for (table,) in store.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        rows = store.execute(f'SELECT * FROM "{table}"').fetchall()
        if any(word in (v.decode(errors="ignore") if isinstance(v, bytes) else str(v)) for row in rows for v in row):
            found.append(table)
    store.close()
    return found


async def _a_time_with(home: Home, *people: str) -> Path:  # noqa: F811
    for person in people:
        await home.talk(person)
    home.note("pattern_tool_usage_2_1766700000", content=WORDS)
    home.note("behavioral_th_1_thought", NodeType.BEHAVIORAL, content=WORDS)
    home.secrets.stored["a key"] = home.clock.now()
    archive = home.archived("20261227_120000", *people)
    os.utime(archive, (home.clock.now().timestamp(), home.clock.now().timestamp()))
    return archive


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_in_between", [False, True])
async def test_another_owner_finds_nothing_of_the_former_time(
    home: Home, test_db: str, ended_in_between: bool  # noqa: F811
) -> None:
    await _says(home, FIRST)
    archive = await _a_time_with(home, ANA, BEN)
    home.clock.forward(1)
    _node_takes_what_was_kept()
    if ended_in_between:
        # The node said that something went, and this process ended before it had acted.
        home.consent = home.service()
        await home.consent.start()
    await _says(home, SECOND, went=not ended_in_between)

    assert _tables_with(test_db, WORDS) == [] and not archive.exists() and not home.secrets.stored
    assert list(walk_tasks()) == [] and home.chat(ANA) == home.chat(BEN) == []

    # What begins now is the new owner's, also when the node says it once more, and after a new start.
    home.clock.forward(1)
    task = await home.talk(BEN)
    home.secrets.stored["a new key"] = home.clock.now()
    await _says(home, SECOND, went=True)
    home.consent = home.service()
    await home.consent.start()
    await _says(home, SECOND)
    assert get_task_by_id(task) is not None and len(home.notes_of(BEN)) == 3 and home.chat(BEN)
    assert list(home.secrets.stored) == ["a new key"]


@pytest.mark.asyncio
async def test_one_person_by_another_name_loses_nothing(home: Home) -> None:  # noqa: F811
    """What the agent keeps is still there, so nobody else owns it: a new key, or a name that is written otherwise."""
    await _says(home, FIRST)
    archive = await _a_time_with(home, ANA)
    home.clock.forward(1)
    for owner in (SECOND, None, SECOND, FIRST):
        await _says(home, owner)
    assert len(home.notes_of(ANA)) == 3 and home.chat(ANA) and archive.exists() and len(list(walk_tasks())) == 1
    assert list(home.secrets.stored) == ["a key"]


@pytest.mark.asyncio
async def test_the_first_owner_a_place_hears_of_is_no_other(home: Home) -> None:  # noqa: F811
    """Every install that is updated to 3.1.5 hears of its owner for the first time."""
    await _a_time_with(home, ANA)
    home.clock.forward(1)
    await _says(home, None)
    await _says(home, FIRST)
    await _says(home, FIRST)
    assert len(home.notes_of(ANA)) == 3 and home.chat(ANA) and len(list(walk_tasks())) == 1


@pytest.mark.asyncio
async def test_that_something_went_is_remembered_until_the_owner_is_named(
    home: Home, test_db: str
) -> None:  # noqa: F811
    await _a_time_with(home, ANA)
    home.clock.forward(1)
    _node_takes_what_was_kept()
    await _says(home, None, went=True)
    assert home.chat(ANA), "it is not known yet whose it is"
    await _says(home, SECOND)
    assert _tables_with(test_db, WORDS) == []


@pytest.mark.asyncio
async def test_what_was_broken_off_is_gone_on_with(
    home: Home, test_db: str, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    await _says(home, FIRST)
    await _a_time_with(home, ANA)
    home.clock.forward(1)
    _node_takes_what_was_kept()

    def ends(*_: object) -> None:
        raise RuntimeError("the process ends")

    with monkeypatch.context() as patch:
        patch.setattr(home.consent.former_owner, "_delete_what_is_stored", ends)
        with pytest.raises(RuntimeError):
            await _says(home, SECOND, went=True)
    home.clock.forward(1)
    task = home.message(BEN, "good morning")
    home.consent = home.service()
    await home.consent.start()
    await _says(home, SECOND)
    assert _tables_with(test_db, WORDS) == []
    assert get_task_by_id(task) is not None, "it was written after somebody else owned the agent"


@pytest.mark.asyncio
async def test_what_the_engine_is_doing_goes_on(home: Home) -> None:  # noqa: F811
    await _says(home, FIRST)
    runs = home.message("engine", "a dream", status=TaskStatus.ACTIVE, origin=TaskOrigin.ENGINE_DREAM)
    over = home.message("engine", "an old dream", origin=TaskOrigin.ENGINE_DREAM)
    waits = home.message(ANA, "a question", status=TaskStatus.DEFERRED)
    home.clock.forward(1)
    _node_takes_what_was_kept()
    await _says(home, SECOND, went=True)
    assert get_task_by_id(runs) is not None
    assert get_task_by_id(over) is None and get_task_by_id(waits) is None


@pytest.mark.asyncio
async def test_this_place_goes_on_being_the_place_it_was(home: Home) -> None:  # noqa: F811
    """What it is called and since when it forgets is about the place, and no word of anybody's."""
    await _says(home, FIRST)
    await _a_time_with(home, ANA)
    home.clock.forward(20)
    await home.consent.cleanup_expired()  # notes how far it has come with forgetting her
    kept = ("consent_forgetting/this place", "consent_forgetting_began", "consent_forgetting_took_over")
    before = {name: get_graph_node(name, GraphScope.LOCAL) for name in kept}
    assert get_graph_node(f"consent_forgetting/{ANA}", GraphScope.LOCAL) is not None
    home.clock.forward(1)
    _node_takes_what_was_kept()
    await _says(home, SECOND, went=True)
    assert get_graph_node(f"consent_forgetting/{ANA}", GraphScope.LOCAL) is None
    for name, node in before.items():
        now = get_graph_node(name, GraphScope.LOCAL)
        assert (now is None) == (node is None) and (node is None or now is None or now.attributes == node.attributes)
