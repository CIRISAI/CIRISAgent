"""What holds the agent is in its store, survives a restart, and nothing but its own command ends it."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest

from ciris_engine.logic.persistence import standing
from ciris_engine.logic.persistence.models.graph import get_graph_node, get_persist_engine
from ciris_engine.logic.utils import emergency_stop, owner_pause
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

STOP = "standing/emergency_stop"


class _Store:
    """The real one, with what can go wrong."""

    def __init__(self, real: Any) -> None:
        self.real, self.reads = real, True

    def __getattr__(self, name: str) -> Any:
        if name == "cirisgraph_get_node" and not self.reads:
            raise RuntimeError("the store does not answer")
        return getattr(self.real, name)


@pytest.fixture
def store(test_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(standing, "_store", get_persist_engine)
    monkeypatch.setattr(owner_pause, "owner_pause_path", lambda: tmp_path / "owner_pause.json")
    monkeypatch.setattr(emergency_stop, "emergency_command_path", lambda: tmp_path / "emergency_command.json")
    _restart()
    yield
    _restart()


def _restart() -> None:
    """What a new process knows: nothing."""
    for record in (emergency_stop._STOP, emergency_stop._COMMAND, owner_pause._RECORD):
        record._known_of = record._known = record._refused_by = None
    emergency_stop._unrecorded_stop = emergency_stop._unrecorded_command = None


def test_a_stop_is_in_the_store_and_stands_after_a_restart_until_it_is_ended(store: None) -> None:
    assert not emergency_stop.stop_standing()
    emergency_stop.record_emergency_stop("enough", "owner-key")
    assert get_graph_node(STOP, GraphScope.LOCAL) is not None
    assert not emergency_stop.emergency_stop_path().exists()

    _restart()
    found = emergency_stop.read_emergency_stop()
    assert emergency_stop.stop_standing() and found is not None and found.stopped_by == "owner-key"

    assert emergency_stop.clear_emergency_stop() is True
    assert not emergency_stop.stop_standing()
    _restart()
    assert not emergency_stop.stop_standing() and emergency_stop.clear_emergency_stop() is False
    emergency_stop.record_emergency_stop("again", "owner-key")
    _restart()
    assert emergency_stop.stop_standing(), "a second stop after a resume stands as well"


def test_a_stop_from_before_goes_into_the_store(store: None) -> None:
    path = emergency_stop.emergency_stop_path()
    path.write_text('{"stopped_at": "2026-12-04T10:00:00Z", "reason": "old", "stopped_by": "k"}', encoding="utf-8")
    assert emergency_stop.stop_standing()
    assert not path.exists()
    _restart()
    found = emergency_stop.read_emergency_stop()
    assert found is not None and found.reason == "old"


def test_a_damaged_one_from_before_still_holds(store: None) -> None:
    emergency_stop.emergency_stop_path().write_text("{not json", encoding="utf-8")
    for _ in range(2):
        found = emergency_stop.read_emergency_stop()
        assert emergency_stop.stop_standing() and found is not None
        assert found.reason == emergency_stop.UNREADABLE_RECORD_REASON
        _restart()


def test_a_store_that_takes_nothing_does_not_cost_the_stop(store: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuses(*_: Any) -> str:
        raise RuntimeError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr("ciris_engine.logic.persistence.models.graph.add_graph_node", refuses)
        emergency_stop.record_emergency_stop("enough", "owner-key")
        assert emergency_stop.emergency_stop_path().exists()
        _restart()
        assert emergency_stop.stop_standing()
    _restart()
    assert emergency_stop.stop_standing() and not emergency_stop.emergency_stop_path().exists()
    assert emergency_stop.clear_emergency_stop() is True
    _restart()
    assert not emergency_stop.stop_standing()


def test_a_store_that_cannot_be_read_holds_the_agent(store: None, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = _Store(get_persist_engine())
    monkeypatch.setattr(standing, "_store", lambda: broken)
    broken.reads = False
    assert emergency_stop.stop_standing() and owner_pause.read_owner_pause() is not None
    first = emergency_stop.read_emergency_stop()
    assert first == emergency_stop.read_emergency_stop(), "one moment, so that the count of changes stands still"
    with pytest.raises(emergency_stop.CommandRecordUnreadable):
        emergency_stop.last_accepted_command()
    broken.reads = True
    assert not emergency_stop.stop_standing() and owner_pause.read_owner_pause() is None
    broken.reads = False
    assert not emergency_stop.stop_standing(), "known once, it isn't asked again"


def test_a_pause_and_the_last_command(store: None) -> None:
    now = datetime.now(timezone.utc)
    assert owner_pause.write_owner_pause(owner_pause.OwnerPauseRecord(paused_by="ana", paused_at=now))
    emergency_stop.record_accepted_command(now, "one", "RESUME")  # type: ignore[arg-type]
    _restart()
    paused = owner_pause.read_owner_pause()
    assert paused is not None and paused.paused_by == "ana" and not paused.unreadable
    assert not emergency_stop.command_is_fresh(now, "one") and emergency_stop.command_is_fresh(now, "two")
    assert owner_pause.clear_owner_pause()
    _restart()
    assert owner_pause.read_owner_pause() is None


@pytest.mark.asyncio
async def test_neither_the_agent_nor_the_memory_api_can_end_or_make_one(store: None, test_db: str) -> None:
    from unittest.mock import AsyncMock

    from ciris_engine.logic.services.graph.memory_service import LocalGraphMemoryService
    from ciris_engine.logic.services.lifecycle.time import TimeService
    from ciris_engine.schemas.services.operations import MemoryOpStatus

    memory = LocalGraphMemoryService(db_path=test_db, time_service=TimeService(), secrets_service=AsyncMock())
    node = GraphNode(id=STOP, type=NodeType.CONFIG, scope=GraphScope.LOCAL, attributes={"record": "{}"})
    assert (await memory.memorize(node)).status is MemoryOpStatus.DENIED
    assert not emergency_stop.stop_standing()
    emergency_stop.record_emergency_stop("enough", "owner-key")
    assert (await memory.forget(node)).status is MemoryOpStatus.DENIED
    _restart()
    assert emergency_stop.stop_standing()
