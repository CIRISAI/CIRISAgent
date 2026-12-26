"""One agent in several places wakes up once and decides on its shutdown once (CIRISAgent#840).

The node says who decides (``ciris_server.agent_who_decides``, tested with two real nodes in CIRISServer,
``tests/agent_places_v62.rs``). Here it is played by a script, and the tasks are in a real store.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple
from unittest.mock import AsyncMock, Mock

import ciris_server
import pytest

from ciris_engine.logic import persistence
from ciris_engine.logic.persistence.models.tasks import get_latest_shared_task
from ciris_engine.logic.processors.states import shutdown_processor as shutdown_module
from ciris_engine.logic.processors.states import wakeup_processor as wakeup_module
from ciris_engine.logic.processors.states.shutdown_processor import (
    SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS,
    ShutdownProcessor,
)
from ciris_engine.logic.processors.states.wakeup_processor import WakeupProcessor
from ciris_engine.logic.processors.support import decided_once
from ciris_engine.logic.processors.support.decided_once import DecidedOnce
from ciris_engine.schemas.persistence.agent_records import Decider
from ciris_engine.schemas.processors.base import ProcessorServices
from ciris_engine.schemas.runtime.enums import TaskStatus

HERE = {"who": "here"}
ELSEWHERE = {"who": "elsewhere", "place": "the-phone", "at_ms": 1_760_000_000_000}
AGREED = {"who": "decided", "place": "the-phone", "at_ms": 1_760_000_000_000, "outcome": "completed"}
OBJECTED = {**AGREED, "outcome": "rejected", "why": "somebody is in the middle of a sentence"}

START = datetime(2025, 10, 7, 12, 0, 0, tzinfo=timezone.utc)
START_MS = int(START.timestamp() * 1000)


class Node:
    """Answers what it was given, the last answer again and again."""

    def __init__(self) -> None:
        self.answers: List[Any] = [HERE]
        self.asked: List[Tuple[str, int]] = []
        self.told: List[Tuple[str, int, Optional[str], Optional[str]]] = []

    def who_decides(self, what: str, asked_ms: int) -> Optional[str]:
        self.asked.append((what, asked_ms))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer) if answer is not None else None

    def has_decided(self, what: str, asked_ms: int, outcome: Optional[str], why: Optional[str] = None) -> None:
        self.told.append((what, asked_ms, outcome, why))


@pytest.fixture
def node(monkeypatch):
    node = Node()
    monkeypatch.setattr(ciris_server, "agent_who_decides", node.who_decides, raising=False)
    monkeypatch.setattr(ciris_server, "agent_has_decided", node.has_decided, raising=False)
    return node


@pytest.fixture
def clock():
    clock = Mock()
    clock.now.return_value = START
    clock.now_iso.return_value = START.isoformat()
    return clock


@pytest.fixture
def parts(records_engine, clock, monkeypatch):
    """What both processors are made of, over a store of their own."""
    identity = Mock(agent_name="Ada", agent_role="companion", description="")
    monkeypatch.setattr(wakeup_module, "get_identity_for_context", lambda: identity)
    asked_to_stop = Mock()
    asked_to_stop.get_shutdown_reason.return_value = "closing for the night"
    asked_to_stop.is_force_shutdown.return_value = False
    monkeypatch.setattr(shutdown_module, "get_shutdown_manager", lambda: asked_to_stop)
    bus = Mock(get_default_channel=AsyncMock(return_value="the-channel"))
    audit = Mock(log_event=AsyncMock())
    services = ProcessorServices(
        time_service=clock, communication_bus=bus, audit_service=audit, resource_monitor=Mock()
    )
    return dict(config_accessor=Mock(), thought_processor=Mock(), action_dispatcher=Mock(), services=services)


@pytest.fixture
def waking(parts, clock):
    return WakeupProcessor(**parts, startup_channel_id="", time_service=clock)


@pytest.fixture
def stopping(parts, clock):
    processor = ShutdownProcessor(**parts, time_service=clock)
    processor._process_shutdown_thoughts = AsyncMock()  # the agent's thinking is not what is tested
    return processor


# ---------------------------------------------------------------- the question


@pytest.mark.asyncio
async def test_without_a_node_that_says_it_this_place_decides(clock, monkeypatch):
    monkeypatch.delattr(ciris_server, "agent_who_decides", raising=False)
    question = DecidedOnce("wakeup", clock)
    assert (await question.who()).who is Decider.HERE
    await question.answered(TaskStatus.COMPLETED)  # there is nobody to tell, and no function to do it with


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", [None, RuntimeError("the store is closed"), {"who": "somebody new"}])
async def test_a_node_that_does_not_say_leaves_it_to_this_place(node, clock, trouble):
    node.answers = [trouble]
    question = DecidedOnce("shutdown", clock)
    assert (await question.who()).who is Decider.HERE
    await question.answered(TaskStatus.COMPLETED)
    assert node.told == []


@pytest.mark.asyncio
async def test_a_node_that_hangs_is_not_waited_for(node, clock, monkeypatch):
    monkeypatch.setattr(decided_once, "SECONDS_TO_ANSWER", 0.05)
    monkeypatch.setattr(ciris_server, "agent_who_decides", lambda *_: time.sleep(0.5), raising=False)
    assert (await DecidedOnce("shutdown", clock).who()).who is Decider.HERE


@pytest.mark.asyncio
async def test_it_is_one_question_however_often_it_is_asked_and_it_is_answered_once(node, clock):
    node.answers = [ELSEWHERE, HERE]
    question = DecidedOnce("wakeup", clock)
    assert (await question.who()).place == "the-phone"
    await question.answered(TaskStatus.COMPLETED)
    assert node.told == [], "it is the other place's to say"

    clock.now.return_value = START + timedelta(minutes=5)
    assert (await question.who()).who is Decider.HERE
    assert node.asked == [("wakeup", START_MS)] * 2
    await question.answered(TaskStatus.COMPLETED)
    await question.answered(TaskStatus.COMPLETED)
    assert node.told == [("wakeup", START_MS, "completed", None)]


# ---------------------------------------------------------------- waking up


@pytest.mark.asyncio
async def test_a_place_waits_while_another_wakes_the_agent_up_and_then_joins_it(node, waking):
    node.answers = [ELSEWHERE] * 40 + [AGREED]
    for round_number in range(40):
        result = await waking.process(round_number)
        assert not result.wakeup_complete and result.errors == 0
    assert waking.wakeup_tasks == [] and get_latest_shared_task("wakeup") is None
    assert not getattr(waking, "_stall_reported", False), "to wait for another place is no stall"

    result = await waking.process(40)
    assert result.wakeup_complete and result.errors == 0
    assert waking.wakeup_tasks == [] and node.told == []


@pytest.mark.asyncio
async def test_the_place_that_wakes_the_agent_up_tells_the_others(node, waking):
    result = await waking.process(0)
    assert not result.wakeup_complete and node.told == []
    assert len(waking.wakeup_tasks) == 6
    for step in waking.wakeup_tasks[1:]:
        persistence.update_task_status(step.task_id, TaskStatus.COMPLETED, step.agent_occurrence_id)

    assert (await waking.process(1)).wakeup_complete
    assert node.told == [("wakeup", START_MS, "completed", None)]
    assert len(node.asked) == 1


@pytest.mark.asyncio
async def test_a_wakeup_that_fails_leaves_it_to_another_place(node, waking):
    await waking.process(0)
    step = waking.wakeup_tasks[1]
    persistence.update_task_status(step.task_id, TaskStatus.FAILED, step.agent_occurrence_id)
    for round_number in (1, 2):
        assert (await waking.process(round_number)).errors == 1
    assert node.told == [("wakeup", START_MS, None, None)]


# ---------------------------------------------------------------- stopping


@pytest.mark.asyncio
async def test_what_the_agent_agreed_to_in_another_place_holds_here(node, stopping):
    node.answers = [ELSEWHERE, AGREED]
    result = await stopping.process(0)
    assert result.status == "in_progress" and not result.shutdown_ready
    assert stopping.shutdown_task is None and get_latest_shared_task("shutdown") is None

    result = await stopping.process(1)
    assert result.shutdown_ready and result.action == "shutdown_accepted"
    assert stopping.shutdown_complete and node.told == []


@pytest.mark.asyncio
async def test_what_the_agent_objected_to_in_another_place_is_on_this_steward_s_record_too(node, stopping):
    node.answers = [OBJECTED]
    result = await stopping.process(0)
    assert result.status == "rejected" and result.reason == OBJECTED["why"]
    assert stopping.shutdown_complete and not result.shutdown_ready
    (kind, entry), _ = stopping.audit_service.log_event.await_args
    assert kind == "shutdown_objection" and entry.reason == OBJECTED["why"]
    assert entry.metadata["place"] == "the-phone" and "task_id" not in entry.metadata


@pytest.mark.asyncio
async def test_a_place_does_not_wait_longer_for_another_than_for_its_own_agent(node, stopping, clock):
    node.answers = [ELSEWHERE]
    assert (await stopping.process(0)).status == "in_progress"
    clock.now.return_value = START + timedelta(seconds=SHUTDOWN_NEGOTIATION_TIMEOUT_SECONDS + 1)
    result = await stopping.process(1)
    assert result.shutdown_ready and result.action == "shutdown_negotiation_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ends, told",
    [
        (TaskStatus.COMPLETED, ("completed", None)),
        (TaskStatus.REJECTED, ("rejected", "No reason provided")),
        (TaskStatus.FAILED, (None, None)),
    ],
)
async def test_the_place_that_decides_tells_the_others(node, stopping, ends, told):
    assert (await stopping.process(0)).status == "in_progress"
    assert node.told == []
    persistence.update_task_status(stopping.shutdown_task.task_id, ends, "__shared__")
    await stopping.process(1)
    assert stopping.shutdown_complete
    assert node.told == [("shutdown", START_MS, *told)]


@pytest.mark.asyncio
async def test_an_emergency_waits_for_nobody(node, stopping):
    shutdown_module.get_shutdown_manager().is_force_shutdown.return_value = True
    shutdown_module.get_shutdown_manager().get_requester_wa_id.return_value = None
    node.answers = [ELSEWHERE]
    await stopping.process(0)
    assert stopping.shutdown_task is not None and node.asked == []
