"""The search by the node's adapter: the same answer as by this program, asked of whom the person wants asked.

The node is a stand-in (``tests/fixtures/node_adapters.py``), and so are the services on the internet.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple
from unittest.mock import Mock

import pytest

from ciris_adapters.web_search.service import WebToolService
from ciris_engine.logic.buses.tool_bus import ToolBus
from ciris_engine.logic.infrastructure.authorization.dispatch_gate import gated_dispatch
from ciris_engine.logic.infrastructure.authorization.reviewed_action import reset_admitted_records
from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus
from ciris_engine.schemas.runtime.enums import ServiceType
from tests.ciris_adapters.web_search.test_web_search import MWMBL, WIKIPEDIA, find
from tests.fixtures.node_adapters import TOLD_BY_THE_AGENT, NodeWithAdapters, capture, in_this_process, refusal
from tests.fixtures.open_services import OpenAnswers
from tests.fixtures.tool_gate import admitted_tool_subject

ARTICLE = {"index": 1, "title": "Rust", "fullurl": "https://en.wikipedia.org/wiki/Rust", "extract": "A fungus."}
PAGES = {"results": [find("Maize rust", "https://example.org/a"), find("No lines", "https://example.org/b", "")]}
ARTICLES = {"query": {"pages": [ARTICLE]}}
NOTHING: Dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _nothing_admitted() -> Iterator[None]:
    reset_admitted_records()
    yield
    reset_admitted_records()


@pytest.fixture
def node() -> Iterator[NodeWithAdapters]:
    stand_in = NodeWithAdapters()
    stand_in.tools = {"web:search": None}
    stand_in.says = {"searched_for": "x", "note": "n", "source": ""}
    with in_this_process(stand_in):
        yield stand_in


async def search(service: WebToolService, query: str = "maize rust") -> ToolExecutionResult:
    """As the bus runs it, once the gate has let it through."""
    with gated_dispatch("web:search", admitted_tool_subject("web:search", {"query": query})):
        return await service.execute_tool("web:search", {"query": query})


def as_the_node_says_it(told: Dict[str, Any]) -> Dict[str, Any]:
    """The same answer, with other people's words marked. An address is none."""

    def marked(found: Dict[str, str]) -> Dict[str, Any]:
        return {name: {"untrusted_text": said} if name != "url" else said for name, said in found.items()}

    found_in = ("results", "encyclopedia")
    return {name: [marked(each) for each in said] if name in found_in else said for name, said in told.items()}


# --- The answer -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "engine,book,names",
    [
        (PAGES, ARTICLES, ["searched_for", "results", "encyclopedia", "note", "source"]),
        (PAGES, None, ["searched_for", "results", "left_out", "note", "source"]),
        (None, ARTICLES, ["searched_for", "encyclopedia", "left_out", "note", "source"]),
        (NOTHING, None, ["searched_for", "result", "left_out", "note", "source"]),
        (NOTHING, NOTHING, ["searched_for", "result", "note", "source"]),
    ],
)
async def test_the_answer_is_the_same_whoever_asked(
    node: NodeWithAdapters, open_answers: OpenAnswers, engine: Any, book: Any, names: List[str]
) -> None:
    for where, answer in ((MWMBL, engine), (WIKIPEDIA, book)):
        if answer is not None:
            open_answers.give(where, answer)
    service = WebToolService()
    node.runs = False
    by_itself = await search(service)
    assert by_itself.data is not None and list(by_itself.data) == names
    so_far = len(open_answers.asked)

    node.runs = True
    node.says, node.captures = as_the_node_says_it(by_itself.data), [capture("aa"), capture()]
    by_the_node = await search(service)
    # As text: the order is part of what the assistant reads.
    assert json.dumps(by_the_node.data) == json.dumps({**by_itself.data, "observations": ["aa"]})
    assert by_the_node.success and by_the_node.tool_name == "web:search"
    assert len(open_answers.asked) == so_far


async def test_without_adapters_the_search_is_this_programs(open_answers: OpenAnswers) -> None:
    open_answers.give(MWMBL, PAGES)
    open_answers.give(WIKIPEDIA, ARTICLES)
    with in_this_process(None):
        found: Any = (await search(WebToolService())).data
    assert [page["title"] for page in found["results"]] == ["Maize rust", "No lines"]
    assert len(open_answers.asked) == 2


async def test_a_no_of_the_node_is_not_gone_round(node: NodeWithAdapters, open_answers: OpenAnswers) -> None:
    open_answers.give(MWMBL, PAGES)
    off = "This adapter is switched off on this device."
    node.refuses = refusal("node", "units.switched_off", off)
    result = await search(WebToolService())
    assert (result.status, result.success, result.error) == (ToolExecutionStatus.UNAUTHORIZED, False, off)
    assert open_answers.asked == []


# --- What is asked ----------------------------------------------------------------------------------------------------


async def test_a_reviewed_search_is_asked_word_for_word(node: NodeWithAdapters, open_answers: OpenAnswers) -> None:
    clock = Mock(now=Mock(return_value=datetime(2027, 1, 2, tzinfo=timezone.utc)))
    bus = ToolBus(Mock(_services={ServiceType.TOOL: [Mock(instance=WebToolService())]}), clock)
    asked = {"query": "  maïs &  rust ", "language": "de-DE"}
    subject = admitted_tool_subject("web:search", asked, channel_id="ch-1")
    given: Dict[str, Any] = {**asked, "channel_id": "ch-1", "task_id": subject.task_id}
    result = await bus.execute_tool("web:search", given, handler_name="ToolHandler", subject=subject)
    assert result.success, result.error
    assert subject.reviewed_call is not None
    assert node.questions == [
        {
            "call": {"verb": "tool", "tool": "web:search", "arguments": asked, "channel": "ch-1"},
            "asker": {
                "who": "agent",
                "thought": subject.thought_id,
                "task": subject.task_id,
                "for": "act",
                "reviewed": subject.reviewed_call.fingerprint,
            },
            "patience_ms": 60_000,
        }
    ]


async def test_without_words_nobody_is_asked(node: NodeWithAdapters, open_answers: OpenAnswers) -> None:
    result = await search(WebToolService(), " ")
    assert (result.status, result.error) == (ToolExecutionStatus.FAILED, "What is looked for? Say it in 'query'.")
    assert (node.asked, node.told, open_answers.asked) == ([], [], [])


async def test_reading_and_the_news_stay_here(node: NodeWithAdapters, open_answers: OpenAnswers) -> None:
    node.tools = {"web:search": None, "web:read": None, "web:news": None}
    service = WebToolService()
    await service.execute_tool("web:read", {"url": "https://en.wikipedia.org/wiki/Rust"})
    await service.execute_tool("web:news", {})
    assert (node.asked, node.told) == ([], [])
    assert open_answers.asked


# --- Whom the person wants asked --------------------------------------------------------------------------------------


def address(of: str, at: str) -> Tuple[str, ...]:
    return ("keep", "search", of, json.dumps({"address": at}))


def language(code: str) -> Tuple[str, ...]:
    return ("keep", "search", "language", json.dumps({"code": code}))


def back(name: str) -> Tuple[str, ...]:
    """As it was before the person said anything."""
    return ("forget", "search", name)


async def test_the_node_is_told_once_and_again_when_something_changes(
    node: NodeWithAdapters, open_answers: OpenAnswers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = WebToolService()

    async def told() -> List[Tuple[str, ...]]:
        so_far, questions = len(node.told), len(node.asked)
        assert (await search(service)).success
        assert len(node.asked) == questions + 1
        return node.told[so_far:]

    def person_says(**services: str) -> None:
        (tmp_path / "open_services.json").write_text(json.dumps(services))

    assert await told() == [language("en")]
    assert await told() == []
    person_says(searxng="http://127.0.0.1:8888/", mwmbl="", photon="https://places.example.org")
    assert await told() == [language("en"), address("searxng", "http://127.0.0.1:8888"), address("mwmbl", "")]
    assert await told() == []
    person_says(searxng="http://127.0.0.1:9999", mwmbl="")
    assert await told() == [language("en"), address("searxng", "http://127.0.0.1:9999"), address("mwmbl", "")]
    person_says(mwmbl="")
    assert await told() == [language("en"), address("mwmbl", ""), back("searxng")]
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"wikipedia": "https://{language}.wiki.example.org"}))
    wikipedia = address("wikipedia", "https://{language}.wiki.example.org")
    assert await told() == [language("en"), address("mwmbl", ""), wikipedia]
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "sw")
    assert await told() == [language("sw"), address("mwmbl", ""), wikipedia]
    (tmp_path / "open_services.json").unlink()
    monkeypatch.delenv("CIRIS_OPEN_SERVICES")
    assert await told() == [language("sw"), back("mwmbl"), back("wikipedia")]
    assert await told() == []


async def test_what_was_taken_out_between_two_runs_is_taken_back(
    node: NodeWithAdapters, open_answers: OpenAnswers
) -> None:
    """Else the words would go on to an address the person has left. What its owner set at the node itself stays."""
    left, their_own = {"address": "http://127.0.0.1:8888"}, {"address": "http://127.0.0.1:8090"}
    node.settings = {"searxng": {**left, **TOLD_BY_THE_AGENT}, "yacy": dict(their_own)}
    assert (await search(WebToolService())).success
    assert node.told == [language("en"), back("searxng")]
    assert node.settings == {"yacy": their_own, "language": {"code": "en", **TOLD_BY_THE_AGENT}}


async def test_an_address_this_program_does_not_use_is_left_out_there_too(
    node: NodeWithAdapters, open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"mwmbl": "http://search.example.org"}))
    assert (await search(WebToolService())).success
    assert address("mwmbl", "") in node.told


async def test_an_engine_the_node_does_not_take_is_asked_from_here(
    node: NodeWithAdapters, open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name and a password in its address, for one. The words go to no other engine instead."""
    mine = "https://me:my-word@search.example.org"
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"searxng": mine}))
    node.refuses_settings = {"searxng": refusal("node", "units.setting_refused", "This can't be set.")}
    open_answers.give(mine, PAGES)
    open_answers.give(WIKIPEDIA, NOTHING)
    result = await search(WebToolService())
    assert result.success, result.error
    assert result.data is not None and result.data["source"] == "Search by your own SearXNG"
    assert sorted(request.url.host for request in open_answers.asked) == ["en.wikipedia.org", "search.example.org"]
    assert node.asked == []


async def test_two_searches_at_once_tell_it_once(node: NodeWithAdapters, open_answers: OpenAnswers) -> None:
    service = WebToolService()
    results = await asyncio.gather(*(search(service, words) for words in ("one", "two", "three")))
    assert all(result.success for result in results)
    assert node.told == [language("en")]
    assert len(node.asked) == 3


async def test_while_the_node_does_not_take_it_nobody_is_asked(
    node: NodeWithAdapters, open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the words would go to another service than the person's own."""
    service, mine, moved = WebToolService(), "http://127.0.0.1:8888", "http://127.0.0.1:9999"
    no = {"searxng": refusal("node", "units.setting_not_kept", "The setting could not be saved.")}

    def person_has(engine: str) -> None:
        monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"searxng": engine}))

    person_has(mine)
    node.refuses_settings = no
    for _ in range(2):
        result = await search(service)
        assert (result.status, result.error) == (ToolExecutionStatus.UNAUTHORIZED, "The setting could not be saved.")
    assert (node.asked, open_answers.asked) == ([], [])
    assert node.told == [language("en"), address("searxng", mine)] * 2

    node.refuses_settings = {}
    assert (await search(service)).success
    assert node.told[4:] == [language("en"), address("searxng", mine)]

    # After a no, what it holds is not known. So to go back to the address of before is told as well.
    person_has(moved)
    node.refuses_settings = no
    assert not (await search(service)).success
    person_has(mine)
    node.refuses_settings = {}
    assert (await search(service)).success
    assert node.told[6:] == [language("en"), address("searxng", moved), language("en"), address("searxng", mine)]


async def test_while_the_node_does_not_take_back_an_old_address_nobody_is_asked(
    node: NodeWithAdapters, open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    node.settings = {"searxng": {"address": "http://127.0.0.1:8888", **TOLD_BY_THE_AGENT}}
    failing = refusal("node", "units.setting_not_kept", "The setting could not be saved.")
    forgets = node.unit_forget
    monkeypatch.setattr("ciris_server.unit_forget", lambda *_: json.dumps({"refusal": failing}))
    service = WebToolService()
    result = await search(service)
    assert (result.status, result.error) == (ToolExecutionStatus.UNAUTHORIZED, "The setting could not be saved.")
    assert (node.asked, open_answers.asked) == ([], [])
    monkeypatch.setattr("ciris_server.unit_forget", forgets)
    assert (await search(service)).success
    assert "searxng" not in node.settings
