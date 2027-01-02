"""A tool the node has is asked of the node, as the review saw it. Where the node has none, nothing changes.

The bus and its gate, the halt latch, the dispatcher, the tool handler and the step that builds the context are the real
ones. The node is a stand-in (``tests/fixtures/node_adapters.py``).
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from contextlib import AbstractContextManager, ExitStack, nullcontext
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from ciris_engine.logic.buses.bus_manager import BusManager
from ciris_engine.logic.buses.tool_bus import ToolBus
from ciris_engine.logic.context.system_snapshot_helpers import _execute_enrichment_tool, enrichment_cache_subject
from ciris_engine.logic.handlers.external import tool_handler
from ciris_engine.logic.infrastructure.authorization.dispatch_gate import gated_dispatch, gated_subject
from ciris_engine.logic.infrastructure.authorization.enabled_tools import reset_enabled_tools_cache
from ciris_engine.logic.infrastructure.authorization.node_tools import run_at_the_node
from ciris_engine.logic.infrastructure.authorization.reasoning_scope import reasoning_scope
from ciris_engine.logic.infrastructure.authorization.reviewed_action import (
    reset_admitted_records,
    reviewed_action_fingerprint,
)
from ciris_engine.logic.infrastructure.handlers import action_dispatcher
from ciris_engine.logic.infrastructure.handlers.base_handler import ActionHandlerDependencies
from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream
from ciris_engine.logic.utils import halt_latch, node_units
from ciris_engine.schemas.actions.parameters import ToolParams
from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus, ToolInfo, ToolParameterSchema
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.accord_halt import AccordHaltReading, AccordHaltState
from ciris_engine.schemas.runtime.enums import HandlerActionType, ServiceType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought, ThoughtContext
from ciris_engine.schemas.runtime.task_envelope import ToolCallOrigin, ToolInvocationSubject
from ciris_engine.schemas.services.runtime_control import ReasoningEvent
from ciris_engine.schemas.types import JSONDict
from tests.fixtures.node_adapters import NodeWithAdapters, capture, in_this_process, refusal
from tests.fixtures.tool_gate import TEST_TASK_ID, TEST_THOUGHT_ID, admitted_tool_subject

TOOL = "library:look_up"
REFERENCE = "{SECRET:0f8fad5b-d9cb-469f-a165-70867728950e:library card}"
THE_CARD = "4711-0815"
REVIEWED: Dict[str, Any] = {"words": "maïs & rust", "card": REFERENCE, "most": 3, "share": 0.1, "in": ["a", "b"]}
#: What the service is given: the key filled in, and what the handler adds.
GIVEN = {**REVIEWED, "card": THE_CARD, "channel_id": "ch-1", "task_id": TEST_TASK_ID}


class Library:
    """A tool service as any of ours: it goes to the node first, and does it itself where there is nobody to ask."""

    def __init__(self) -> None:
        self.did: List[Dict[str, Any]] = []
        self.before: Optional[Callable[[], Awaitable[None]]] = None
        self.info = ToolInfo(
            name=TOOL,
            description="Looks up a book",
            parameters=ToolParameterSchema(type="object", properties={}, required=[]),
            context_enrichment=True,
            context_enrichment_params={"shelf": "new", "_cache_ttl": 30},
            takes_keys=True,
        )

    async def get_available_tools(self) -> List[str]:
        return [TOOL]

    async def get_tool_info(self, tool_name: str) -> Optional[ToolInfo]:
        return self.info if tool_name == TOOL else None

    async def execute_tool(self, tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        at_the_node = await run_at_the_node(tool_name, parameters, self.before)
        if at_the_node is not None:
            return at_the_node
        self.did.append(parameters)
        return ToolExecutionResult(
            tool_name=tool_name,
            status=ToolExecutionStatus.COMPLETED,
            success=True,
            data={"by": "itself"},
            correlation_id="its own",
        )


@pytest.fixture(autouse=True)
def _nothing_admitted() -> Iterator[None]:
    reset_enabled_tools_cache()
    reset_admitted_records()
    yield
    reset_enabled_tools_cache()
    reset_admitted_records()


@pytest.fixture
def node() -> Iterator[NodeWithAdapters]:
    stand_in = NodeWithAdapters()
    with in_this_process(stand_in):
        yield stand_in


@pytest.fixture
def library() -> Library:
    return Library()


@pytest.fixture
def bus(library: Library) -> ToolBus:
    registry = Mock(_services={ServiceType.TOOL: [Mock(instance=library)]})
    return ToolBus(registry, Mock(now=Mock(return_value=datetime(2027, 1, 2, tzinfo=timezone.utc))))


async def act(bus: ToolBus) -> ToolExecutionResult:
    """What the tool handler does for a call that was reviewed."""
    subject = admitted_tool_subject(TOOL, REVIEWED, channel_id="ch-1")
    return await bus.execute_tool(TOOL, dict(GIVEN), handler_name="ToolHandler", subject=subject)


def for_the_context() -> ToolInvocationSubject:
    return ToolInvocationSubject.for_task(
        task_id=TEST_TASK_ID,
        thought_id=TEST_THOUGHT_ID,
        handler_name="context_enrichment",
        origin=ToolCallOrigin.CONTEXT_ENRICHMENT,
        envelope=admitted_tool_subject(TOOL, {}).envelope,
    )


async def look_up(bus: ToolBus, library: Library, subject: Optional[ToolInvocationSubject]) -> Any:
    """What the step that builds the context does with a tool that it runs by itself."""
    _, told = await _execute_enrichment_tool([(library, "library")], "library", library.info, bus, subject)
    return told


def itself(result: ToolExecutionResult) -> bool:
    return result.success and result.data == {"by": "itself"} and result.correlation_id == "its own"


# --- Who it is for, beside the gate -----------------------------------------------------------------------------------


def test_the_subject_stands_beside_the_tool_and_only_for_that_tool() -> None:
    subject = admitted_tool_subject(TOOL, REVIEWED)
    assert gated_subject(TOOL) is None
    with gated_dispatch(TOOL, subject):
        assert gated_subject(TOOL) is subject
        assert gated_subject("library:lend") is None
        with gated_dispatch("library:lend"):
            assert gated_subject("library:lend") is None
            assert gated_subject(TOOL) is None
        assert gated_subject(TOOL) is subject
    assert gated_subject(TOOL) is None


# --- Nobody to ask: as before -----------------------------------------------------------------------------------------


async def test_a_released_node_changes_nothing(bus: ToolBus, library: Library) -> None:
    with in_this_process(None):
        assert itself(await act(bus))
    assert library.did == [GIVEN]


def _no_node(node: NodeWithAdapters) -> None:
    node.runs = False


def _another_tool(node: NodeWithAdapters) -> None:
    node.tools = {"library:lend": None}


def _no_such_tool_and_no_list(node: NodeWithAdapters) -> None:
    node.refuses_to_list = refusal("node", "units.settings_unreadable", "Its settings could not be read.")


def _no_such_call(node: NodeWithAdapters) -> None:
    """A number where its adapter wants words, for one. Ours takes it."""
    node.tools, node.refuses = {TOOL: None}, refusal("node", "units.arguments_unreadable", "What is looked for?")


@pytest.mark.parametrize("as_it_is", [_no_node, _another_tool, _no_such_tool_and_no_list, _no_such_call])
async def test_nor_does_a_node_that_cannot_do_it(
    node: NodeWithAdapters, bus: ToolBus, library: Library, as_it_is: Callable[[NodeWithAdapters], None]
) -> None:
    as_it_is(node)
    assert itself(await act(bus))
    assert library.did == [GIVEN]


@pytest.mark.parametrize("while_told", [True, False])
async def test_nor_a_node_that_has_stopped_meanwhile(
    node: NodeWithAdapters, bus: ToolBus, library: Library, while_told: bool
) -> None:
    node.tools = {TOOL: None}
    assert await node_units.runs(TOOL)
    if while_told:

        async def tell() -> None:
            await node_units.keep("library", "card", {"number": 1})

        library.before = tell
    node.runs = False
    assert itself(await act(bus))


@pytest.mark.parametrize("on", [True, False])
async def test_nor_a_node_that_cannot_ask_whom_the_person_wants(
    node: NodeWithAdapters, bus: ToolBus, library: Library, on: bool
) -> None:
    """An address with a password in it, for one. But what the owner has switched off at the node stays off."""
    node.tools, node.on = {TOOL: None}, on
    node.refuses_settings = {"card": refusal("node", "units.setting_refused", "This can't be set.")}

    async def tell() -> None:
        await node_units.keep("library", "card", {"number": 1})

    library.before = tell
    result = await act(bus)
    assert node.asked == []
    if on:
        assert itself(result)
    else:
        assert (result.status, library.did) == (ToolExecutionStatus.UNAUTHORIZED, [])


# --- What is asked ----------------------------------------------------------------------------------------------------


async def test_an_act_is_asked_as_it_was_reviewed(node: NodeWithAdapters, bus: ToolBus, library: Library) -> None:
    node.tools, node.says = {TOOL: None}, {"found": {"untrusted_text": "A book"}, "shelf": 4}
    subject = admitted_tool_subject(TOOL, REVIEWED, channel_id="ch-1")
    assert subject.reviewed_call is not None
    result = await bus.execute_tool(TOOL, dict(GIVEN), handler_name="ToolHandler", subject=subject)
    assert node.questions == [
        {
            "call": {"verb": "tool", "tool": TOOL, "arguments": REVIEWED, "channel": "ch-1"},
            "asker": {
                "who": "agent",
                "thought": TEST_THOUGHT_ID,
                "task": TEST_TASK_ID,
                "for": "act",
                "reviewed": subject.reviewed_call.fingerprint,
            },
            "patience_ms": 60_000,
        }
    ]
    assert THE_CARD not in node.asked[0]
    assert (result.status, result.success, result.error) == (ToolExecutionStatus.COMPLETED, True, None)
    assert result.data == {"found": "A book", "shelf": 4}
    assert library.did == []


async def test_without_a_channel_there_is_none(node: NodeWithAdapters, bus: ToolBus) -> None:
    node.tools, node.says = {TOOL: None}, {}
    subject = admitted_tool_subject(TOOL, {"words": "x"})
    result = await bus.execute_tool(TOOL, {"words": "x", "task_id": TEST_TASK_ID}, subject=subject)
    assert result.success, result.error
    assert node.questions[0]["call"] == {"verb": "tool", "tool": TOOL, "arguments": {"words": "x"}, "channel": ""}


async def test_what_is_looked_up_for_the_context(node: NodeWithAdapters, bus: ToolBus, library: Library) -> None:
    node.tools, node.says = {TOOL: {"shelf": "new"}}, {"books": 3}
    with reasoning_scope(task_id=TEST_TASK_ID, thought_id=TEST_THOUGHT_ID, phase="context"):
        told = await look_up(bus, library, for_the_context())
    assert told == {"books": 3}
    assert node.questions == [
        {
            "call": {"verb": "tool", "tool": TOOL, "arguments": {"shelf": "new"}, "channel": ""},
            "asker": {"who": "agent", "thought": TEST_THOUGHT_ID, "task": TEST_TASK_ID, "for": "context"},
            "patience_ms": 60_000,
        }
    ]


async def test_a_system_caller_asks_as_the_node(node: NodeWithAdapters, bus: ToolBus, library: Library) -> None:
    node.tools, node.says = {TOOL: None}, {"books": 3}
    told = await look_up(bus, library, enrichment_cache_subject({"library": [library.info]}, "test"))
    assert told == {"books": 3}
    assert node.questions == [
        {
            "call": {"verb": "tool", "tool": TOOL, "arguments": {"shelf": "new"}, "channel": ""},
            "asker": {"who": "node"},
            "patience_ms": 60_000,
        }
    ]


def _without_its_review() -> AbstractContextManager[Any]:
    subject = ToolInvocationSubject.for_task(task_id=TEST_TASK_ID, thought_id=TEST_THOUGHT_ID, handler_name="h")
    return gated_dispatch(TOOL, subject)


def _past_the_gate() -> AbstractContextManager[Any]:
    return reasoning_scope(task_id=TEST_TASK_ID, thought_id=TEST_THOUGHT_ID, phase="action_dispatch")


def _from_another_tool() -> AbstractContextManager[Any]:
    """The gate has let another tool through, and that one starts this one."""
    both = ExitStack()
    both.enter_context(_past_the_gate())
    both.enter_context(gated_dispatch("library:lend", admitted_tool_subject("library:lend", {"words": "x"})))
    return both


@pytest.mark.parametrize("way", [_without_its_review, _past_the_gate, _from_another_tool, nullcontext])
async def test_what_the_gate_has_not_let_through_is_not_asked(
    node: NodeWithAdapters, library: Library, way: Callable[[], AbstractContextManager[Any]]
) -> None:
    node.tools, node.says = {TOOL: None}, {}
    with way():
        result = await library.execute_tool(TOOL, {"words": "x"})
    assert (result.status, result.success, result.data) == (ToolExecutionStatus.UNAUTHORIZED, False, None)
    assert result.error == "This was not reviewed, so it was not done."
    assert node.asked == []
    assert library.did == []


async def test_what_the_adapter_has_to_know_is_told_first(
    node: NodeWithAdapters, bus: ToolBus, library: Library
) -> None:
    node.tools, node.says = {TOOL: None}, {}
    asked_when_told: List[int] = []

    async def tell() -> None:
        asked_when_told.append(len(node.asked))
        await node_units.keep("library", "card", {"number": 1})

    library.before = tell
    assert (await act(bus)).success
    assert asked_when_told == [0]
    assert len(node.asked) == 1

    # Without it the adapter would ask somebody else than the person has said.
    node.refuses_settings = {"card": refusal("node", "units.setting_not_kept", "The setting could not be saved.")}
    result = await act(bus)
    assert (result.status, result.error) == (ToolExecutionStatus.UNAUTHORIZED, "The setting could not be saved.")
    assert len(node.asked) == 1
    assert library.did == []


# --- In another task --------------------------------------------------------------------------------------------------


async def test_acts_at_the_same_time_are_each_asked_with_their_own_review(node: NodeWithAdapters, bus: ToolBus) -> None:
    node.tools, node.says = {TOOL: None}, {}

    async def look_for(words: str) -> ToolExecutionResult:
        subject = admitted_tool_subject(TOOL, {"words": words}, thought_id=f"thought of {words}")
        return await bus.execute_tool(TOOL, {"words": words, "task_id": TEST_TASK_ID}, subject=subject)

    all_words = ("maize", "rust", "smut")
    results = await asyncio.gather(*(look_for(words) for words in all_words))
    assert [result.error for result in results] == [None, None, None]
    asked = {question["asker"]["thought"]: question["call"]["arguments"] for question in node.questions}
    assert asked == {f"thought of {words}": {"words": words} for words in all_words}


async def test_what_an_act_leaves_running_has_its_review_no_more(
    node: NodeWithAdapters, bus: ToolBus, library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task keeps the variables of the act that started it, and one review is for one act."""
    node.tools, node.says = {TOOL: None}, {}
    look_up_now, is_over, left_running = library.execute_tool, asyncio.Event(), []

    async def watches(tool_name: str) -> ToolExecutionResult:
        await is_over.wait()
        return await look_up_now(tool_name, {"words": "what is new"})

    async def starts_to_watch(tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        left_running.append(asyncio.create_task(watches(tool_name)))
        return await look_up_now(tool_name, parameters)

    monkeypatch.setattr(library, "execute_tool", starts_to_watch)
    with _past_the_gate():
        assert (await act(bus)).success
    is_over.set()
    (later,) = await asyncio.gather(*left_running)
    assert (later.status, later.error) == (
        ToolExecutionStatus.UNAUTHORIZED,
        "This was not reviewed, so it was not done.",
    )
    assert len(node.asked) == 1


async def test_what_is_done_where_nobody_knows_of_the_act_is_not_asked(
    node: NodeWithAdapters, bus: ToolBus, library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a thread, or in a task that was there before. What the service hands over there holds the key."""
    node.tools, node.says = {TOOL: None}, {}
    look_up_now = library.execute_tool

    async def hands_it_over(tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        return await contextvars.Context().run(asyncio.ensure_future, look_up_now(tool_name, parameters))

    monkeypatch.setattr(library, "execute_tool", hands_it_over)
    with _past_the_gate():
        result = await act(bus)
    assert result.status is ToolExecutionStatus.UNAUTHORIZED
    assert (node.asked, library.did) == ([], [])


# --- What comes back --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "whose,reason,status",
    [
        ("node", "units.switched_off", ToolExecutionStatus.UNAUTHORIZED),
        ("node", "units.key_missing", ToolExecutionStatus.UNAUTHORIZED),
        ("node", "call_argument_unrepresentable", ToolExecutionStatus.UNAUTHORIZED),
        ("node", "a.reason_of_tomorrow", ToolExecutionStatus.UNAUTHORIZED),
        ("service", "units.refused", ToolExecutionStatus.FAILED),
        ("service", "units.spending_limit", ToolExecutionStatus.FAILED),
        ("unreachable", "units.rate_limited", ToolExecutionStatus.FAILED),
        ("unreachable", "units.fault", ToolExecutionStatus.FAILED),
        ("unreachable", "units.unreachable", ToolExecutionStatus.FAILED),
        ("unreachable", "units.late", ToolExecutionStatus.TIMEOUT),
    ],
)
async def test_a_no_is_the_answer_and_nobody_goes_round_it(
    node: NodeWithAdapters,
    bus: ToolBus,
    library: Library,
    caplog: pytest.LogCaptureFixture,
    whose: str,
    reason: str,
    status: ToolExecutionStatus,
) -> None:
    node.tools = {TOOL: None}
    node.refuses = refusal(whose, reason, "No, and why.", detail="HTTP 499", retry_after_ms=1000)
    result = await act(bus)
    assert (result.status, result.success, result.data) == (status, False, None)
    assert result.error == "No, and why."
    assert library.did == []
    assert len(node.asked) == 1
    assert f"{reason}: No, and why. (HTTP 499)" in caplog.text


async def test_the_signed_rows_travel_with_the_result(node: NodeWithAdapters, bus: ToolBus) -> None:
    node.tools, node.says = {TOOL: None}, {"books": 3}
    assert (await act(bus)).data == {"books": 3}
    node.captures = [capture("aa"), capture(), capture("bb")]
    assert (await act(bus)).data == {"books": 3, "observations": ["aa", "bb"]}
    node.captures = [capture()]
    assert (await act(bus)).data == {"books": 3}
    node.refuses = refusal("service", "units.refused", "No.", captures=[capture("cc")])
    refused = await act(bus)
    assert (refused.success, refused.error, refused.data) == (False, "No.", {"observations": ["cc"]})


@pytest.mark.parametrize("said", [{"untrusted_text": "words"}, "words"])
async def test_an_answer_that_is_no_object_becomes_one(node: NodeWithAdapters, bus: ToolBus, said: Any) -> None:
    node.tools, node.says = {TOOL: None}, said
    assert (await act(bus)).data == {"result": "words"}


# --- A halt -----------------------------------------------------------------------------------------------------------


def _reads(halted: bool, reading: AccordHaltReading, invocation_id: Optional[str] = None) -> AccordHaltState:
    return AccordHaltState(
        halted=halted, reading=reading, invocation_id=invocation_id, read_at=datetime.now(timezone.utc)
    )


NOT_HALTED = _reads(False, AccordHaltReading.NOT_HALTED)
HALTED = _reads(True, AccordHaltReading.IN_EFFECT, "inv-1")
UNREADABLE = _reads(True, AccordHaltReading.LATCH_UNREADABLE)
#: A reading that came too late. It keeps the reading of before for five seconds, unless something has changed.
TOO_LATE = _reads(True, AccordHaltReading.NODE_TIMEOUT)

SAYS_HALTED = refusal("node", "admission_halted", "Everything is halted.")
SAYS_UNKNOWN = refusal("node", "units.halt_unknown", "It could not be told.", detail="busy", retry_after_ms=1000)


class Latch:
    def __init__(self) -> None:
        self.state = NOT_HALTED

    async def read(self) -> AccordHaltState:
        return self.state


@pytest.fixture
def latch(monkeypatch: pytest.MonkeyPatch) -> Latch:
    stands = Latch()
    monkeypatch.setattr(halt_latch, "_read_from_node", stands.read)
    monkeypatch.setattr(halt_latch, "HALT_READ_CACHE_TTL_SECONDS", 0.0)
    return stands


def _lands(latch: Latch, state: AccordHaltState) -> Callable[[], None]:
    """Between the reading of the bus and that of the node."""
    return lambda: setattr(latch, "state", state)


@pytest.mark.real_halt_latch
@pytest.mark.parametrize(
    "no,reads", [(SAYS_HALTED, HALTED), (SAYS_HALTED, TOO_LATE), (SAYS_UNKNOWN, UNREADABLE), (SAYS_UNKNOWN, TOO_LATE)]
)
async def test_a_halt_the_node_finds_is_the_halt_of_the_act(
    node: NodeWithAdapters, bus: ToolBus, library: Library, latch: Latch, no: JSONDict, reads: AccordHaltState
) -> None:
    node.tools, node.refuses, node.meanwhile = {TOOL: None}, no, _lands(latch, reads)
    with _past_the_gate(), halt_latch.agent_act_scope(HandlerActionType.TOOL) as the_act:
        result = await act(bus)
    assert the_act.refused == reads
    assert (result.status, result.error) == (ToolExecutionStatus.UNAUTHORIZED, reads.refusal_reason())
    assert halt_latch.refusal_counts() == {"tool.execute_tool": 1}
    assert library.did == []


@pytest.mark.real_halt_latch
async def test_a_reading_from_before_the_halt_does_not_hide_it(
    node: NodeWithAdapters, bus: ToolBus, latch: Latch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody else's was under way when the halt landed, and whoever reads now waits for that one."""
    loop, under_way, others = asyncio.get_running_loop(), threading.Event(), []

    async def read_slowly() -> AccordHaltState:
        state = latch.state
        under_way.set()
        await asyncio.sleep(0.1)
        return state

    def lands() -> None:
        monkeypatch.setattr(halt_latch, "_read_from_node", read_slowly)
        others.append(asyncio.run_coroutine_threadsafe(halt_latch.read_halt_latch(fresh=True), loop))
        assert under_way.wait(5)
        latch.state = HALTED

    node.tools, node.refuses, node.meanwhile = {TOOL: None}, SAYS_HALTED, lands
    with _past_the_gate(), halt_latch.agent_act_scope(HandlerActionType.TOOL) as the_act:
        result = await act(bus)
    assert await asyncio.wrap_future(others[0]) == NOT_HALTED
    assert (the_act.refused, result.error) == (HALTED, HALTED.refusal_reason())


@pytest.mark.real_halt_latch
async def test_where_no_halt_stands_it_is_a_no_of_the_node(node: NodeWithAdapters, bus: ToolBus, latch: Latch) -> None:
    """It could not be told a moment ago, and now it can."""
    node.tools, node.refuses = {TOOL: None}, SAYS_UNKNOWN
    with _past_the_gate(), halt_latch.agent_act_scope(HandlerActionType.TOOL) as the_act:
        result = await act(bus)
    assert the_act.refused is None
    assert (result.status, result.error) == (ToolExecutionStatus.UNAUTHORIZED, "It could not be told.")


@pytest.mark.real_halt_latch
async def test_under_a_halt_nothing_is_looked_up_for_the_context_either(
    node: NodeWithAdapters, library: Library, bus: ToolBus, latch: Latch
) -> None:
    node.tools, node.refuses, node.meanwhile = {TOOL: {"shelf": "new"}}, SAYS_HALTED, _lands(latch, HALTED)
    auditor = MagicMock(log_event=AsyncMock())
    halt_latch.bind_refusal_audit(auditor)
    with reasoning_scope(task_id=TEST_TASK_ID, thought_id=TEST_THOUGHT_ID, phase="context"):
        with pytest.raises(RuntimeError, match="accord_halt_in_effect:inv-1"):
            await look_up(bus, library, for_the_context())
    auditor.log_event.assert_awaited_once()


# --- The whole way: dispatcher, tool handler, bus, service, node ------------------------------------------------------


HANDLERS = "ciris_engine.logic.infrastructure.handlers"


class TheWholeWay:
    """One decided and reviewed call of the tool, given to the dispatcher."""

    def __init__(self, bus: ToolBus, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statuses: List[ThoughtStatus] = []
        self.events: List[Any] = []
        self.audit = MagicMock()
        self.audit.log_action = AsyncMock(
            return_value=AuditEntryResult(entry_id="a", sequence_number=1, entry_hash="h", signature="s")
        )
        self.reviewed = admitted_tool_subject(TOOL, REVIEWED, channel_id="ch-1")
        stored = Mock(update_thought_status=Mock(return_value=True), get_thought_by_id=Mock(return_value=None))
        monkeypatch.setattr(f"{HANDLERS}.base_handler.persistence", stored)
        monkeypatch.setattr(tool_handler, "resolve_envelope_for_task_id", lambda *_: self.reviewed.envelope)
        monkeypatch.setattr(f"{HANDLERS}.action_dispatcher.persistence.update_thought_status", self._status)
        monkeypatch.setattr(f"{HANDLERS}.action_dispatcher.persistence.get_thought_by_id", lambda *_, **__: None)
        monkeypatch.setattr(reasoning_event_stream, "broadcast_reasoning_event", self._event)
        time = Mock(now=Mock(return_value=datetime.now(timezone.utc)))
        buses = BusManager(AsyncMock(), time_service=time)
        buses.tool, buses.audit_service = bus, AsyncMock()
        secrets = Mock(fill_in=self._fill_in)
        self.handler = tool_handler.ToolHandler(
            ActionHandlerDependencies(bus_manager=buses, time_service=time, secrets_service=secrets)
        )
        self.dispatcher = action_dispatcher.ActionDispatcher(
            handlers={HandlerActionType.TOOL: self.handler}, audit_service=self.audit
        )

    def _status(self, thought_id: str, status: ThoughtStatus, **_: Any) -> bool:
        self.statuses.append(status)
        return True

    async def _event(self, event: Any) -> None:
        self.events.append(event)

    async def _fill_in(self, action: str, params: Dict[str, Any], person: Optional[str]) -> Any:
        filled = {k: THE_CARD if v == REFERENCE else v for k, v in params["parameters"].items()}
        return {**params, "parameters": filled}, {THE_CARD: REFERENCE}

    async def go(self) -> Any:
        now = datetime.now(timezone.utc).isoformat()
        thought = Thought(
            thought_id=TEST_THOUGHT_ID,
            source_task_id=TEST_TASK_ID,
            content="c",
            status=ThoughtStatus.PROCESSING,
            created_at=now,
            updated_at=now,
            context=ThoughtContext(task_id=TEST_TASK_ID, round_number=1, depth=1, correlation_id="corr"),
        )
        decided = ActionSelectionDMAResult(
            selected_action=HandlerActionType.TOOL,
            action_parameters=ToolParams(name=TOOL, parameters=REVIEWED, channel_id="ch-1"),
            rationale="r",
        )
        decided = decided.model_copy(update={"reviewed_action_hash": reviewed_action_fingerprint(decided)})
        context = MagicMock(task_id=TEST_TASK_ID)
        context.model_dump.return_value = {}
        return await self.dispatcher.dispatch(decided, thought, context)


@pytest.fixture
def the_whole_way(bus: ToolBus, monkeypatch: pytest.MonkeyPatch) -> TheWholeWay:
    return TheWholeWay(bus, monkeypatch)


async def test_the_key_goes_to_the_service_and_its_reference_to_the_node(
    node: NodeWithAdapters, library: Library, the_whole_way: TheWholeWay, monkeypatch: pytest.MonkeyPatch
) -> None:
    node.tools, node.says, node.captures = {TOOL: None}, {"books": 3}, [capture("aa")]
    given: List[Dict[str, Any]] = []
    execute = library.execute_tool

    async def seen(tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        given.append(parameters)
        return await execute(tool_name, parameters)

    monkeypatch.setattr(library, "execute_tool", seen)
    response = await the_whole_way.go()
    assert response.success, response.error
    assert given == [GIVEN]
    assert the_whole_way.reviewed.reviewed_call is not None
    (question,) = node.questions
    assert question["call"]["arguments"] == REVIEWED
    assert question["asker"] == {
        "who": "agent",
        "thought": TEST_THOUGHT_ID,
        "task": TEST_TASK_ID,
        "for": "act",
        "reviewed": the_whole_way.reviewed.reviewed_call.fingerprint,
    }
    assert THE_CARD not in node.asked[0]


@pytest.mark.real_halt_latch
@pytest.mark.parametrize("no,reads", [(SAYS_HALTED, HALTED), (SAYS_UNKNOWN, UNREADABLE)])
async def test_the_dispatcher_records_the_halt_the_node_found(
    node: NodeWithAdapters,
    library: Library,
    the_whole_way: TheWholeWay,
    latch: Latch,
    no: JSONDict,
    reads: AccordHaltState,
) -> None:
    """The act is refused and recorded, and the thought waits: as when the bus finds the halt."""
    node.tools, node.refuses, node.meanwhile = {TOOL: None}, no, _lands(latch, reads)
    response = await the_whole_way.go()
    why = reads.refusal_reason()
    assert (response.success, response.error) == (False, why)
    assert the_whole_way.statuses == [ThoughtStatus.PENDING]
    results = [event for event in the_whole_way.events if event.event_type == ReasoningEvent.ACTION_RESULT]
    assert [event.error for event in results] == [why]
    assert [call.kwargs["outcome"] for call in the_whole_way.audit.log_action.await_args_list] == [f"refused:{why}"]
    assert len(node.asked) == 1
    assert library.did == []


@pytest.mark.real_halt_latch
async def test_the_bus_finding_it_first_ends_the_same_way(
    node: NodeWithAdapters, library: Library, the_whole_way: TheWholeWay, latch: Latch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The measure for the test above: the halt of today, before anybody was asked."""
    node.tools = {TOOL: None}
    handle = the_whole_way.handler.handle

    async def halted_meanwhile(*given: Any) -> Any:
        latch.state = HALTED
        return await handle(*given)

    monkeypatch.setattr(the_whole_way.handler, "handle", halted_meanwhile)
    response = await the_whole_way.go()
    assert (response.success, response.error) == (False, "accord_halt_in_effect:inv-1")
    assert the_whole_way.statuses == [ThoughtStatus.PENDING]
    assert node.asked == []
