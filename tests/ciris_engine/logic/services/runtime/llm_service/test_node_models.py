"""The model call through the node: it asks the same, judges an answer alike, and ends as it does today.

The real service asks a stand-in for the node (``tests/fixtures/node_models.py``). What "as today" means is not written
down here. Today's own client says it: a service on a fake transport gives it the same replies, and the two are compared.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Optional, Tuple, Type, Union
from unittest.mock import AsyncMock, Mock

import httpx
import instructor
import pytest
from openai import AsyncOpenAI, AuthenticationError
from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.logic.buses.llm_bus import LLMBus
from ciris_engine.logic.buses.llm_call_context import close_raw_completion_holder, open_raw_completion_holder
from ciris_engine.logic.conscience.transport import categorize_conscience_error, is_worth_another_attempt
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.logic.registries.circuit_breaker import CircuitState
from ciris_engine.logic.services.runtime.llm_service import node_models
from ciris_engine.logic.services.runtime.llm_service import service as service_module
from ciris_engine.logic.services.runtime.llm_service.anthropic_http import (
    AnthropicHTTPClient,
    AnthropicHTTPInstructor,
    claude_reasoning_off,
)
from ciris_engine.logic.services.runtime.llm_service.node_models import NodeInstructor
from ciris_engine.logic.services.runtime.llm_service.provider_limits import ProviderLimitFaultCode, provider_limit_fault
from ciris_engine.logic.services.runtime.llm_service.service import (
    LLM_ERROR_REMEDIATIONS,
    PRIMARY_BASE_URL_ENV,
    PRIMARY_MODEL_ENV,
    LLMProvider,
    OpenAICompatibleClient,
    OpenAIConfig,
    _instructor_reask_policy,
    build_request_extra_body,
)
from ciris_engine.logic.utils.mock_llm_guard import MOCK_MODEL_NAME
from ciris_engine.logic.utils.node_units import NodeRefused, refused_by_the_node
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.node_units import NodeAsker, NodeRefusal
from ciris_engine.schemas.runtime.resources import ResourceUsage
from ciris_engine.schemas.services.capabilities import LLMCapabilities
from tests.fixtures.node_models import NodeWithModels, answer, node_in_this_process, refusal

RECORDED = json.loads((Path(__file__).parents[5] / "fixtures" / "node_model_asks.json").read_text("utf-8"))

KEY = "sk-the-owners-own-key-0001"
ANOTHER_KEY = "sk-the-owners-own-key-0002"
PLACE = "https://llm.example.com/v1"
ANOTHER_PLACE = "https://eu.llm.example.com/v1"
ASKER = NodeAsker(thought="th", task="ta", what_for="thinking")
TALK = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Well?"}]
GOOD = '{"zeta": "z", "alpha": 1}'
LACKS = '{"zeta": "z"}'
THE_ANSWER = json.loads(GOOD)


class Verdict(str, Enum):
    YES = "yes"
    NO = "no"


class Ground(BaseModel):
    """One ground."""

    what: str = Field(..., min_length=1, description="What it says")
    weight: float = Field(0.5, ge=0.0, le=1.0)


class Weighed(BaseModel):
    """A question, weighed. Übergröße zählt."""

    reasons: str = Field(..., description="Why, before the verdict")
    grounds: List[Ground] = Field(default_factory=list, max_length=3)
    verdict: Verdict
    also: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class Plain(BaseModel):
    zeta: str
    alpha: int


class Loose(BaseModel):
    """Has an object of any members."""

    more: dict[str, str]


#: The forms the recorded questions ask for, and an answer to each.
FORMS: Dict[str, Tuple[Type[BaseModel], str]] = {
    "Weighed": (Weighed, '{"reasons": "r", "verdict": "yes"}'),
    "Plain": (Plain, GOOD),
    "Loose": (Loose, '{"more": {}}'),
}

#: How a model is asked today: the modes for OpenAI's form, and Claude without its SDK and with it. The SDK asks for a
#: call of a function where the model can be made to call one.
CLAUDE = {
    "claude, https": "claude-opus-5-5",
    "claude, sdk": "claude-opus-5-5",
    "claude, sdk, tools": "claude-sonnet-4-6",
}
WAYS = ["json", "md_json", "tools", *CLAUDE]

Reply = Union[Exception, Tuple[int, Any], Tuple[int, Any, Dict[str, str]]]


class Outside:
    """A service as today's client reaches it. It gives its replies in turn and keeps what it was asked."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.asked: List[Dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body, *headers = reply
        return httpx.Response(status, json=body, headers=headers[0] if headers else {})


def _service(outside: Optional[Outside] = None, way: str = "json", **config: Any) -> OpenAICompatibleClient:
    """The real service. Where no ``outside`` is given, today's client must not be asked."""
    settings: Dict[str, Any] = {"api_key": KEY, "model_name": "some/model", "max_retries": 2}
    if way in CLAUDE:
        settings.update(provider=LLMProvider.ANTHROPIC, model_name=CLAUDE[way])
    else:
        settings.update(base_url=PLACE, instructor_mode=way)
    with pytest.MonkeyPatch.context() as patch:
        if way == "claude, https":
            patch.setitem(sys.modules, "anthropic", None)
        service = OpenAICompatibleClient(config=OpenAIConfig(**{**settings, **config}))
    service.base_delay = 0.0
    transport = httpx.MockTransport(outside or Outside())
    if isinstance(service.client, AnthropicHTTPClient):
        service.client._transport = transport
    else:
        service.client._client = httpx.AsyncClient(transport=transport)
    return service


async def _ask(service: OpenAICompatibleClient, thought: str = "th", task: str = "ta") -> Tuple[Any, ResourceUsage]:
    return await service.call_llm_structured(
        messages=TALK, response_model=Plain, max_tokens=100, temperature=0.0, thought_id=thought, task_id=task
    )


def _replied(way: str, text: str, finish: str) -> Reply:
    """A model's ``text``, as the service it is asked at puts it."""
    if way in CLAUDE:
        stopped = "max_tokens" if finish == "length" else "end_turn"
        block: Dict[str, Any] = {"type": "text", "text": text}
        if way == "claude, sdk, tools":
            block = {"type": "tool_use", "id": "c", "name": "Plain", "input": json.loads(text)}
        said = {"content": [block], "stop_reason": stopped, "stop_sequence": None}
        usage = {"input_tokens": 11, "output_tokens": 7}
        return 200, {"id": "m", "type": "message", "role": "assistant", "model": "served/model", **said, "usage": usage}
    message: Dict[str, Any] = {"role": "assistant", "content": text}
    if way == "tools":
        call = {"id": "c", "type": "function", "function": {"name": "Plain", "arguments": text}}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
    choice = {"index": 0, "finish_reason": finish, "message": message}
    usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    return 200, {
        "id": "c",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [choice],
        "usage": usage,
    }


async def _outcome(service: OpenAICompatibleClient) -> Dict[str, Any]:
    """What the code above is given, as far as it decides by it, and what the service has learnt."""
    try:
        said, usage = await _ask(service)
        outcome: Dict[str, Any] = {"answer": said.model_dump(), "tokens": (usage.tokens_input, usage.tokens_output)}
    except Exception as error:
        bus, words = LLMBus.__new__(LLMBus), str(error).lower()
        full = bus._extract_full_error_from_cause_chain(error)
        limit = provider_limit_fault(error)
        outcome = {
            "raised": type(error),
            "category": categorize_conscience_error(error),
            "another attempt": is_worth_another_attempt(error),
            "a pause": bus._is_rate_limit_error(words, full),
            "a server error": bus._is_server_error(words, full),
            "a connection error": bus._is_connection_error(error),
            "the bus waits": bus._extract_retry_after_time(full),
            "limit": limit and (limit.code, limit.retry_after_s),
            "a person is told of": service.last_fault_code,
        }
    breaker = service.circuit_breaker
    return {**outcome, "failures": breaker.consecutive_failures, "breaker": breaker.state}


@pytest.fixture
def node() -> Iterator[NodeWithModels]:
    node = NodeWithModels()
    with node_in_this_process(node):
        yield node


@pytest.fixture(autouse=True)
def plain_surroundings(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    for name in ("MOCK_LLM", "CIRIS_LLM_SEED", "OPENROUTER_PROVIDER_ORDER", "OPENROUTER_IGNORE_PROVIDERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("ciris_engine.logic.buses.llm_bus.random.uniform", lambda *_: 0.0)
    caplog.set_level(logging.DEBUG, logger="ciris_engine")
    yield
    assert not [r for r in caplog.get_records("call") if "sk-the-owners" in r.getMessage()], "a key is in a log"


# --- What the node is asked ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode, case", RECORDED["chat"])
async def test_the_node_is_asked_what_makes_it_send_what_we_sent(node: NodeWithModels, mode: str, case: str) -> None:
    talk, form = case.split(", ")
    model, said = FORMS[form]
    node.replies = [answer(f"```json\n{said}\n```" if mode == "md_json" else said)]
    today = instructor.from_openai(AsyncOpenAI(api_key=KEY, base_url=PLACE), mode=instructor.Mode[mode.upper()])
    parsed, _ = await NodeInstructor(today, "openai", 60).create_with_completion(
        asker=ASKER,
        model="some/model",
        messages=RECORDED["talks"][talk],
        response_model=model,
        max_retries=_instructor_reask_policy(),
        max_tokens=8192,
        temperature=0.0,
        extra_body={},
    )
    assert parsed.model_dump() == model.model_validate_json(said).model_dump()
    assert [a.arguments for a in node.asks] == [RECORDED["asks"][case]]
    assert node.asks[0].setting["object_by"] == {"json": "json", "md_json": "words", "tools": "function"}[mode]


@pytest.mark.parametrize("by_sdk", [False, True])
@pytest.mark.parametrize("name, case", RECORDED["claude"])
async def test_claude_is_asked_for_in_the_same_words(node: NodeWithModels, name: str, case: str, by_sdk: bool) -> None:
    talk, form = case.split(", ")
    model, said = FORMS[form]
    node.replies = [answer(said)]
    today: Any = AnthropicHTTPInstructor(AnthropicHTTPClient(KEY))
    if by_sdk:
        sdk = pytest.importorskip("anthropic")
        today = instructor.from_anthropic(sdk.AsyncAnthropic(api_key=KEY), mode=instructor.Mode.JSON)
    parsed, _ = await NodeInstructor(today, "anthropic", 60).create_with_completion(
        asker=ASKER,
        model=name,
        messages=RECORDED["talks"][talk],
        response_model=model,
        max_retries=_instructor_reask_policy(),
        max_tokens=8192,
        temperature=0.0,
        extra_body=claude_reasoning_off(name),
    )
    assert parsed.model_dump() == model.model_validate_json(said).model_dump()
    assert [a.arguments for a in node.asks] == [RECORDED["asks"][case]]
    assert node.asks[0].setting == {
        "address": "https://api.anthropic.com/v1",
        "model": name,
        "speaks": "anthropic",
        "object_by": "json",
        "more": {},
        "wants_key": True,
        "silence_s": 60,
        "names_work": False,
    }


#: Has OpenRouter's name in its address and is not OpenRouter. The node knows nothing of it.
NOT_OPENROUTER = "https://openrouter.ai.example.com/v1"


@pytest.mark.parametrize("address, model", RECORDED["places"])
async def test_what_the_node_says_by_itself_is_not_said_twice(node: NodeWithModels, address: str, model: str) -> None:
    node.replies = [answer(GOOD)]
    await _ask(_service(base_url=address, model_name=model))
    assert node.asks[0].setting == {
        "address": address,
        "model": model,
        "speaks": "openai",
        "object_by": "json",
        "more": {"provider": {"data_collection": "deny"}} if address == NOT_OPENROUTER else {},
        "wants_key": True,
        "silence_s": 60,
        "names_work": "ciris" in address,
    }


async def test_what_the_library_adds_for_a_model_by_itself_goes_along(node: NodeWithModels) -> None:
    """This model takes a temperature only beside ``reasoning_effort``, which the library knows and the node does not."""
    at: Dict[str, Any] = {"base_url": "https://api.openai.com/v1", "model_name": "gpt-6-luna"}
    outside = Outside(_replied("json", GOOD, "stop"))
    node.runs = False
    await _ask(_service(outside, **at))
    node.runs, node.replies = True, [answer(GOOD)]
    await _ask(_service(**at))
    the_node_says = {"messages", "model", "max_tokens", "temperature", "response_format"}
    assert node.asks[0].setting["more"] == {k: v for k, v in outside.asked[0].items() if k not in the_node_says}


async def test_the_mock_model_is_asked_through_the_node_and_told_the_task(
    node: NodeWithModels, mock_llm_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It finds a task's directives by it, and each run of the QA runner asks it: what it bypasses is never tried."""
    from ciris_adapters.mock_llm.service import MockLLMService

    at = "http://127.0.0.1:8091/v1"
    monkeypatch.setenv("MOCK_LLM_URL", at)
    node.replies = [answer(GOOD)]
    await _ask(MockLLMService())
    asked = node.asks[0]
    assert (asked.setting["address"], asked.setting["names_work"], asked.key) == (at, True, "mock")
    assert asked.asker["task"] == "ta"


@pytest.mark.parametrize("keeps_nothing", [True, False])
@pytest.mark.parametrize("order", ["", "groq, deepinfra"])
async def test_whom_openrouter_may_hand_a_question_to_is_the_owners_choice(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch, order: str, keeps_nothing: bool
) -> None:
    monkeypatch.setenv("OPENROUTER_PROVIDER_ORDER", order)
    node.replies = [answer(GOOD)]
    place = "https://openrouter.ai/api/v1"
    await _ask(_service(base_url=place, require_zero_data_retention=keeps_nothing))

    def laid_over(under: Dict[str, Any], more: Any) -> Any:
        """RFC 7386, as the node lays ``more`` over what it says by itself."""
        if not isinstance(more, dict):
            return more
        both = {**under, **{name: laid_over(under.get(name) or {}, value) for name, value in more.items()}}
        return {name: value for name, value in both.items() if value is not None}

    sent = laid_over({"provider": {"data_collection": "deny"}}, node.asks[0].setting["more"])
    today = build_request_extra_body(place, "some/model", require_zero_data_retention=keeps_nothing)
    assert sent.get("provider") == today.get("provider")


async def test_a_call_of_the_bus_reaches_the_node_whole(node: NodeWithModels, caplog: pytest.LogCaptureFixture) -> None:
    node.replies = [answer(GOOD, served_by="Groq", sent={"temperature": 0.0, "seed": 3}, rows=["cafe01", "cafe02"])]
    service = _service(timeout_seconds=45)
    holder = open_raw_completion_holder()
    try:
        said, usage = await _ask(service)
    finally:
        close_raw_completion_holder()
    assert said.model_dump() == THE_ANSWER
    asked = node.asks[0]
    assert asked.asker == {"who": "agent", "thought": "th", "task": "ta", "for": "thinking"}
    # As long as today for a service that sends nothing at all, and twice that for one that sends something.
    assert (asked.setting["silence_s"], asked.patience_ms, asked.key) == (45, 90_000, KEY)
    assert (usage.tokens_input, usage.tokens_output, usage.model_used) == (11, 7, "some/model")
    assert usage.sampling is not None
    sent = usage.sampling
    assert (sent.temperature, sent.seed, sent.max_tokens) == (0.0, 3, 100)
    assert (sent.served_by, sent.served_model) == ("Groq", "served/model")
    assert holder == {"text": GOOD}
    assert "cafe01, cafe02" in caplog.text


async def test_the_seed_is_handed_on(node: NodeWithModels, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_LLM_SEED", "7")
    node.replies = [answer(GOOD)]
    await _ask(_service())
    assert node.asks[0].arguments["seed"] == 7


async def test_an_answer_of_the_mock_model_stops_the_export_of_traces(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked = Mock()
    monkeypatch.setattr(service_module, "mark_mock_llm_active", marked)
    node.replies = [answer(GOOD, served_as=MOCK_MODEL_NAME)]
    await _ask(_service())
    marked.assert_called_once()


# --- How an answer is judged -----------------------------------------------------------------------------------------

ANSWERS: Dict[str, List[Tuple[str, str]]] = {
    "at once": [(GOOD, "stop")],
    "with words around it": [(f"Here it is:\n```json\n{GOOD}\n```\nDone.", "stop")] * 3,
    "asked again": [(LACKS, "stop"), (GOOD, "stop")],
    "a number in quotes": [('{"zeta": "z", "alpha": "1"}', "stop"), (GOOD, "stop")],
    "never fits": [(LACKS, "stop")] * 3,
    "no object": [("I would rather not.", "stop"), (GOOD, "stop")],
    "empty": [("", "stop"), (GOOD, "stop")],
    "empty and cut off": [("", "length")] * 3,
    "cut off": [('{"zeta": "z', "length")] * 3,
    "cut off behind the object": [(GOOD, "length")] * 3,
    "without its opening": [('"zeta": "z", "alpha": 1}', "stop")] * 3,
}
#: Claude is made to call a function, and a call always has an object.
NO_CALL = ("with words around it", "no object", "empty", "empty and cut off", "cut off", "without its opening")


@pytest.mark.parametrize(
    "way, said",
    [
        pytest.param(way, said, id=f"{way}: {case}")
        for way in WAYS
        for case, said in ANSWERS.items()
        if way != "claude, sdk, tools" or case not in NO_CALL
    ],
)
async def test_an_answer_is_judged_as_today(node: NodeWithModels, way: str, said: List[Tuple[str, str]]) -> None:
    outside = Outside(*(_replied(way, text, finish) for text, finish in said))
    node.runs = False
    today = await _outcome(_service(outside, way))
    node.runs = True
    cut = "max_tokens" if way in CLAUDE else "length"
    node.replies = [answer(text, finish=cut if finish == "length" else finish) for text, finish in said]
    by_the_node = await _outcome(_service(way=way))

    if way.startswith("claude, sdk"):  # today's client finds no tokens in what the SDK gives it
        for outcome in (today, by_the_node):
            outcome.pop("tokens", None)
    assert by_the_node == today
    # And a model is asked again with the same words.
    first = len(outside.asked[0]["messages"])
    turns = [[node_models._in_words(turn) for turn in asked["messages"][first:]] for asked in outside.asked]
    added = [asked.arguments["messages"][len(TALK) :] for asked in node.asks]
    assert added == [[turn.model_dump() for turn in more] for more in turns]


async def test_the_time_of_day_has_no_say_in_what_an_answer_is_taken_for(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The library prints the whole answer into its error, and a 429 anywhere in an error reads as a pause."""
    monkeypatch.setattr(time, "time", lambda: 1798884290.0)
    node.replies = [answer(LACKS)] * 3
    assert (await _outcome(_service()))["failures"] == 1


@pytest.mark.parametrize(
    "way, before, after",
    [
        ("json", "Correct your JSON ONLY RESPONSE, based on the following errors:", ""),
        ("tools", "Validation Error found:", "Recall the function correctly, fix the errors"),
        ("claude, https", "1 validation error for Plain", ""),
    ],
)
async def test_a_model_is_asked_again_with_its_answer_and_what_was_wrong(
    node: NodeWithModels, way: str, before: str, after: str
) -> None:
    node.replies = [answer(LACKS, tokens=(10, 5)), answer(GOOD, tokens=(20, 7))]
    said, usage = await _ask(_service(way=way))
    first, second = (asked.arguments["messages"] for asked in node.asks)
    assert said.model_dump() == THE_ANSWER
    assert first == TALK == second[:2]
    its_answer, what_was_wrong = second[2:]
    assert its_answer == {"role": "assistant", "content": LACKS}
    assert what_was_wrong["role"] == "user" and "alpha\n  Field required" in what_was_wrong["content"]
    assert what_was_wrong["content"].startswith(before) and what_was_wrong["content"].endswith(after)
    assert (usage.tokens_input, usage.tokens_output) == (30, 12)


async def test_the_messages_stay_as_they_were_given(node: NodeWithModels, monkeypatch: pytest.MonkeyPatch) -> None:
    """The library of the phones writes its instructions into the messages it is handed."""
    patch = instructor.patch

    def patch_of_the_phones(**how: Any) -> Any:
        create = patch(**how)

        async def ask(**asked: Any) -> Any:
            asked["messages"][0]["content"] += " As JSON."
            return await create(**asked)

        return ask

    monkeypatch.setattr(node_models.instructor, "patch", patch_of_the_phones)
    node.replies = [answer(GOOD)]
    given = [dict(message) for message in TALK]
    await _service().instruct_client.chat.completions.create_with_completion(
        asker=ASKER, model="m", messages=given, response_model=Plain, max_tokens=9, temperature=0.0
    )
    assert given == TALK == node.asks[0].arguments["messages"]


# --- How a no ends ---------------------------------------------------------------------------------------------------


def _error(message: str, code: Optional[str] = None, **more: Any) -> Dict[str, Any]:
    return {"error": {"message": message, "code": code, **more}}


def _limit(status: int, source: str, reason: Optional[str] = None) -> Dict[str, Any]:
    return {"error": {"code": status, "message": "No.", "metadata": {"limit_source": source, "reason": reason}}}


LATER, NEVER = "unreachable", "service"
SPENT = "The account or the key has nothing left to spend."
REFUSED = "The service refused the request. Check the address and the model."

#: What a service replies, and what the node makes of that reply (CIRISServer, src/units/model/refused.rs).
NOES: Dict[str, Tuple[Reply, Dict[str, Any]]] = {
    "a pause": (
        (429, _error("Rate limit reached. Please try again in 6s.", "rate_limit_exceeded"), {"retry-after": "6"}),
        refusal(LATER, "units.rate_limited", "A pause.", detail="HTTP 429 rate_limit_exceeded", retry_after_ms=6000),
    ),
    "a pause without a time": (
        (429, _error("Slow down.")),
        refusal(LATER, "units.rate_limited", "A pause.", detail="HTTP 429"),
    ),
    "the budget of what is under way": (
        (402, _limit(402, "openrouter_in_flight_budget", "in_flight_budget_exhausted"), {"retry-after": "4"}),
        refusal(
            LATER,
            "units.in_flight_budget",
            "It frees itself.",
            detail="HTTP 402 openrouter_in_flight_budget",
            retry_after_ms=4000,
        ),
    ),
    "no credits": (
        (402, _limit(402, "openrouter_credits")),
        refusal(NEVER, "units.spending_limit", SPENT, detail="HTTP 402 openrouter_credits"),
    ),
    "the limit of a key": (
        (403, _limit(403, "openrouter_key_limit")),
        refusal(NEVER, "units.spending_limit", SPENT, detail="HTTP 403 openrouter_key_limit"),
    ),
    "payment required": (
        (402, _error("Insufficient credits")),
        refusal(NEVER, "units.spending_limit", SPENT, detail="HTTP 402"),
    ),
    "an empty account": (
        (429, _error("You exceeded your current quota", "insufficient_quota")),
        refusal(NEVER, "units.spending_limit", SPENT, detail="HTTP 429 insufficient_quota"),
    ),
    "a wrong key": (
        (401, _error("Incorrect API key provided", "invalid_api_key")),
        refusal(NEVER, "units.key_refused", "The key.", detail="HTTP 401 invalid_api_key"),
    ),
    "forbidden": ((403, _error("No.")), refusal(NEVER, "units.key_refused", "The key.", detail="HTTP 403")),
    "an unknown model": (
        (404, _error("The model `m` does not exist", "model_not_found")),
        refusal(NEVER, "units.no_such_model", "No model of that name.", detail="HTTP 404 model_not_found"),
    ),
    "an unknown model, as Together says it": (
        (400, _error("Unable to access model m.", "model_not_available")),
        refusal(NEVER, "units.no_such_model", "No model of that name.", detail="HTTP 400 model_not_available"),
    ),
    "nobody who keeps to the owner's rules": (
        (404, _error("No endpoints found matching your data policy (Paid model training).")),
        refusal(
            NEVER,
            "units.policy_blocked",
            "Nobody who serves this model keeps to your data policy or your rules there. Change them, or choose "
            "another model.",
            detail="HTTP 404",
        ),
    ),
    "a wrong address": (
        (404, {"detail": "Not Found"}),
        refusal(NEVER, "units.refused", REFUSED, detail="HTTP 404"),
    ),
    "too long": (
        (400, _error("This model's maximum context length is 8192 tokens", "context_length_exceeded")),
        refusal(NEVER, "units.too_long", "Too long.", detail="HTTP 400 context_length_exceeded"),
    ),
    "too long an answer asked for": (
        (400, _error("`max_tokens` must be less than or equal to `8192`", type="invalid_request_error")),
        refusal(NEVER, "units.too_long", "Too long.", detail="HTTP 400 invalid_request_error"),
    ),
    "filtered": (
        (400, _error("The response was filtered", "content_filter")),
        refusal(NEVER, "units.filtered", "The service will not answer this.", detail="HTTP 400 content_filter"),
    ),
    "a parameter": (
        (400, _error("Unsupported parameter", type="invalid_request_error")),
        refusal(NEVER, "units.refused", REFUSED, detail="HTTP 400 invalid_request_error"),
    ),
    "unprocessable": ((422, _error("No.")), refusal(NEVER, "units.refused", REFUSED, detail="HTTP 422")),
    **{
        f"a fault, {status}": (
            (status, _error("Oh.")),
            refusal(LATER, "units.fault", "The service has a fault.", detail=f"HTTP {status}"),
        )
        for status in (500, 502, 503, 504, 529)
    },
    "late": (httpx.ReadTimeout("late"), refusal(LATER, "units.late", "The service did not answer in time.")),
    "unreachable": (
        httpx.ConnectError("refused"),
        refusal(LATER, "units.unreachable", "The service could not be reached."),
    ),
}


#: Where today's client cannot say what is to be done about it, and the node can.
FOUND_OUT: Dict[str, Dict[str, Any]] = {
    "forbidden": {"a person is told of": "invalid_api_key"},
    "an unknown model, as Together says it": {"a person is told of": "model_not_found"},
}


@pytest.mark.parametrize("case", NOES)
async def test_a_no_of_a_service_is_decided_on_as_today(node: NodeWithModels, case: str) -> None:
    reply, no = NOES[case]
    outside = Outside(reply, reply)
    node.runs = False
    today = await _outcome(_service(outside))
    node.runs, node.replies = True, [no, no]
    assert await _outcome(_service()) == {**today, **FOUND_OUT.get(case, {})}
    # A question that can be asked better is asked again, with what would help.
    assert len(node.asks) == len(outside.asked)
    asked = node.asks[-1].arguments["messages"][-1]["content"]
    assert outside.asked[-1]["messages"][-1]["content"].endswith(asked)
    assert asked in (
        "Well?",
        LLM_ERROR_REMEDIATIONS["CONTEXT_LENGTH_EXCEEDED"],
        LLM_ERROR_REMEDIATIONS["CONTENT_FILTER"],
    )


def _claudes(kind: str, message: str) -> Dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": message}}


#: The same for Claude. Last stands what today's client does not find out, whether with the SDK or without, and then what
#: it does not find out with the SDK alone.
CLAUDES_NOES: Dict[str, Tuple[Reply, Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = {
    "a pause": (
        (429, _claudes("rate_limit_error", "This request would exceed your rate limit"), {"retry-after": "6"}),
        refusal(LATER, "units.rate_limited", "A pause.", detail="HTTP 429 rate_limit_error", retry_after_ms=6000),
        {"the bus waits": 6.5},
        {},
    ),
    "no credits": (
        (400, _claudes("invalid_request_error", "Your credit balance is too low to access the Anthropic API.")),
        refusal(NEVER, "units.spending_limit", SPENT, detail="HTTP 400 invalid_request_error"),
        {},
        {},
    ),
    "a wrong key": (
        (401, _claudes("authentication_error", "invalid x-api-key")),
        refusal(NEVER, "units.key_refused", "The key.", detail="HTTP 401 authentication_error"),
        {},
        {"raised": AuthenticationError, "category": "AUTH_ERROR", "another attempt": False},
    ),
    "an unknown model": (
        (404, _claudes("not_found_error", "model: claude-x")),
        refusal(NEVER, "units.no_such_model", "No model of that name.", detail="HTTP 404 not_found_error"),
        {},
        {},
    ),
    "too long": (
        (400, _claudes("invalid_request_error", "prompt is too long: 210000 tokens > 200000 maximum")),
        refusal(NEVER, "units.too_long", "Too long.", detail="HTTP 400 invalid_request_error"),
        {"category": "CONTEXT_LENGTH_EXCEEDED", "another attempt": False},
        {},
    ),
    "a parameter": (
        (400, _claudes("invalid_request_error", "messages: at least one message is required")),
        refusal(NEVER, "units.refused", REFUSED, detail="HTTP 400 invalid_request_error"),
        {},
        {},
    ),
    "a fault": (
        (529, _claudes("overloaded_error", "Overloaded")),
        refusal(LATER, "units.fault", "The service has a fault.", detail="HTTP 529 overloaded_error"),
        {},
        {},
    ),
    "late": (*NOES["late"], {"a connection error": True}, {}),
    "unreachable": (*NOES["unreachable"], {"a connection error": True}, {}),
}


@pytest.mark.parametrize("way", CLAUDE)
@pytest.mark.parametrize("reply, no, found_out, by_sdk", CLAUDES_NOES.values(), ids=CLAUDES_NOES)
async def test_a_no_to_a_question_for_claude_is_decided_on_as_today_or_better(
    node: NodeWithModels, way: str, reply: Reply, no: Dict[str, Any], found_out: Dict[str, Any], by_sdk: Dict[str, Any]
) -> None:
    node.runs = False
    today = await _outcome(_service(Outside(reply, reply), way))
    node.runs, node.replies = True, [no, no]
    better = {**found_out, **(by_sdk if "sdk" in way else {})}
    assert await _outcome(_service(way=way)) == {**today, **better}
    assert [name for name, value in better.items() if today[name] == value] == [], "today's client finds that out too"


@pytest.mark.parametrize(
    "no, category",
    [
        (refusal(NEVER, "units.too_long", "Too long.", detail="HTTP 413"), "CONTEXT_LENGTH_EXCEEDED"),
        (refusal(LATER, "units.late", "The service did not answer in time.", detail="HTTP 408"), "TIMEOUT"),
    ],
    ids=["413", "408"],
)
async def test_what_today_s_client_has_no_name_for_the_node_names(
    node: NodeWithModels, no: Dict[str, Any], category: str
) -> None:
    node.replies = [no]
    assert (await _outcome(_service()))["category"] == category


async def test_one_request_that_costs_too_much_says_nothing_about_the_next(node: NodeWithModels) -> None:
    """The node has to put OpenRouter's word for it into ``detail``. Without it, this is an empty account."""
    detail = "HTTP 402 openrouter_credits weight_exceeds_budget"
    node.replies = [refusal(NEVER, "units.spending_limit", "Too much at once.", detail=detail)]
    service = _service()
    outcome = await _outcome(service)
    assert outcome["limit"] == (ProviderLimitFaultCode.REQUEST_TOO_LARGE, None)
    assert outcome["failures"] == 0


async def test_an_old_token_of_the_proxy_is_renewed(node: NodeWithModels) -> None:
    node.replies = [NOES["a wrong key"][1], answer(GOOD)]
    service = _service(base_url="https://llm01.ciris-services-1.ai/v1", model_name="default")
    service._signal_token_refresh_needed = renew = Mock()  # type: ignore[method-assign]
    outcome = await _outcome(service)
    assert outcome["breaker"] is CircuitState.OPEN
    renew.assert_called_once()
    service.update_api_key(ANOTHER_KEY)
    await _ask(service)
    assert [(asked.key, asked.asker["task"]) for asked in node.asks] == [(KEY, "ta"), (ANOTHER_KEY, "ta")]
    assert len(node.models) == 1, "the new key goes where the old one was"


NODES_OWN = [
    "admission_halted",
    "units.halt_unknown",
    "units.switched_off",
    "units.no_task",
    "units.settings_unreadable",
    "units.keys_unreadable",
    "units.address_not_allowed",
    "action_not_reviewed",
    "call_argument_unrepresentable",
]


@pytest.mark.parametrize("reason", NODES_OWN)
async def test_a_no_of_the_node_is_no_fault_of_the_service(node: NodeWithModels, reason: str) -> None:
    node.replies = [refusal("node", reason, "This is why.")] * 6
    service = _service(base_urls=[PLACE, ANOTHER_PLACE])
    for _ in range(6):  # a breaker opens after five
        with pytest.raises(NodeRefused) as no:
            await _ask(service)
    assert no.value.refusal.text == "This is why."
    assert len(node.asks) == 6, "once each: nobody else is asked, and nobody twice"
    assert {asked.setting["address"] for asked in node.asks} == {PLACE}
    assert service.circuit_breaker.consecutive_failures == 0
    assert (service.last_error, service.last_fault_code) == ("This is why.", reason)
    wrapped = RuntimeError("All LLM services failed for Plain. Last error: no")
    wrapped.__cause__ = no.value
    assert categorize_conscience_error(wrapped) == "CIRCUIT_OPEN", "no request was sent"
    assert not is_worth_another_attempt(wrapped)


@pytest.mark.parametrize("way", ["json", "md_json", "tools", *CLAUDE])
async def test_a_halt_between_two_asks_of_one_question_ends_it(node: NodeWithModels, way: str) -> None:
    """It is the library that asks the second time, and it wraps what goes wrong then."""
    node.replies = [answer(LACKS), refusal("node", "admission_halted", "Everything is halted.")]
    service = _service(way=way)
    with pytest.raises(NodeRefused, match="admission_halted"):
        await _ask(service)
    assert (len(node.asks), service.circuit_breaker.consecutive_failures) == (2, 0)


def test_only_what_the_node_itself_refused_is_its_own_no() -> None:
    def failed(whose: Literal["node", "service"]) -> RuntimeError:
        error = RuntimeError("All LLM services failed")
        error.__cause__ = NodeRefused(NodeRefusal(whose=whose, reason="a reason", text="This is why."))
        return error

    assert refused_by_the_node(failed("node")) is not None
    assert refused_by_the_node(failed("service")) is refused_by_the_node(None) is None


async def test_a_node_that_cannot_list_its_adapters_is_asked_all_the_same(node: NodeWithModels) -> None:
    """It has adapters, so nobody goes round it. What is wrong it says when it is asked."""
    node.refuses_to_list = refusal("node", "units.settings_unreadable", "The settings could not be read.")
    node.replies = [answer(GOOD)]
    said, _ = await _ask(_service())
    assert (said.model_dump(), len(node.asks)) == (THE_ANSWER, 1)


@pytest.mark.parametrize("reason", ["units.no_model", "units.key_missing", "units.key_for_another_place"])
async def test_a_model_the_node_does_not_hold_is_told_to_it_once_more(node: NodeWithModels, reason: str) -> None:
    no = refusal("node", reason, "I have none.")
    node.replies = [answer(GOOD), no, answer(GOOD)]
    service = _service()
    await _ask(service)
    node.models.clear()
    node.models[node.asks[0].name] = ({"what another process": "told it"}, None)
    await _ask(service)
    assert node.models[node.asks[-1].name] == (node.asks[0].setting, KEY)
    node.replies = [no, no]
    with pytest.raises(NodeRefused, match=reason):
        await _ask(service)


# --- Where the node is not asked -------------------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["no functions", "no node in this process", "no adapter for models"])
async def test_where_the_node_cannot_ask_a_model_today_s_client_does(why: str) -> None:
    node = NodeWithModels()
    node.runs = why != "no node in this process"
    node.tools = ["web:search"]
    outside = Outside(_replied("json", GOOD, "stop"))
    with node_in_this_process(None if why == "no functions" else node):
        said, usage = await _ask(_service(outside))
    assert (said.model_dump(), usage.tokens_used) == (THE_ANSWER, 18)
    assert node.written == node.asks == []
    assert outside.asked[0]["temperature"] == 0.0 and "asker" not in outside.asked[0]


async def test_a_node_that_comes_later_is_asked_from_then_on_and_one_that_goes_is_not(node: NodeWithModels) -> None:
    outside = Outside(*[_replied("json", GOOD, "stop")] * 3)
    service = _service(outside)
    node.runs = False
    await _ask(service)
    assert (len(outside.asked), len(node.asks)) == (1, 0)
    node.runs, node.replies = True, [answer(GOOD)]
    await _ask(service)
    assert (len(outside.asked), len(node.asks)) == (1, 1)
    node.runs = False
    await _ask(service)
    assert (len(outside.asked), len(node.asks)) == (2, 1)

    def last_word(_: Any) -> Dict[str, Any]:
        node.runs = False
        return answer(LACKS)

    node.runs, node.replies = True, [last_word]
    said, _ = await _ask(service)
    assert said.model_dump() == THE_ANSWER, "gone before it could be asked again, so the question starts anew"
    assert (len(outside.asked), len(node.asks)) == (3, 2)


@pytest.mark.parametrize(
    "what",
    [
        {"messages": [{"role": "user", "content": "Well?", "name": "somebody"}]},
        {"messages": [{"role": "user", "content": "Well?", "cache_control": {"type": "ephemeral"}}]},
        {"messages": [{"role": "tool", "content": "Well?"}]},
        {"extra_body": {"metadata": {"interaction_id": "ta", "user": "somebody"}}},
        {"top_p": 0.5},
        *(
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": picture}]}]}
            for picture in (
                {"url": "https://pictures.example.com/1.png"},
                {"url": "data:image/png;base64,iVBORw0KGgo=", "detail": "high"},
            )
        ),
    ],
    ids=[
        "a name",
        "another member of a message",
        "another role",
        "metadata of another kind",
        "another member",
        "a picture elsewhere",
        "its detail",
    ],
)
async def test_what_the_node_has_no_form_for_stays_with_today_s_client(
    node: NodeWithModels, what: Dict[str, Any]
) -> None:
    outside = Outside(_replied("json", GOOD, "stop"))
    asked = {"model": "m", "messages": TALK, "response_model": Plain, "max_tokens": 9, "temperature": 0.0, **what}
    client = _service(outside, base_url="http://127.0.0.1:8091/v1").instruct_client
    said, _ = await client.chat.completions.create_with_completion(asker=ASKER, **asked)
    assert said.model_dump() == THE_ANSWER
    assert (len(outside.asked), node.asks) == (1, [])


#: What the node cannot do is no "no" of its. The reason is told once, and the first is the one a person can act on.
CANNOT = {
    "an address it does not go to": "no https address",
    "a question it does not read": "It can't be read.",
    "its adapter is gone": "No such tool.",
}


@pytest.mark.parametrize("case", CANNOT)
async def test_what_the_node_cannot_do_is_asked_from_here(
    node: NodeWithModels, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    no = refusal("node", "units.setting_refused", "This can't be set.", detail="no https address")
    if case == "an address it does not go to":
        node.refuses_settings = no
    else:
        reason = "units.no_such_tool" if case == "its adapter is gone" else "units.arguments_unreadable"
        node.replies = [refusal("node", reason, CANNOT[case])] * 2
    outside = Outside(*[_replied("json", GOOD, "stop")] * 2)
    service = _service(outside, base_url="http://models.example.com:8080/v1")
    for _ in range(2):
        assert (await _ask(service))[0].model_dump() == THE_ANSWER
    assert len(outside.asked) == 2
    told = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "LLM_NODE" in r.getMessage()]
    assert len(told) == 1 and CANNOT[case] in told[0]


@pytest.mark.parametrize("why", ["an address it does not go to", "a form it does not have", "another way to ask"])
async def test_but_not_where_its_owner_has_switched_it_off(node: NodeWithModels, why: str) -> None:
    """That was meant for the services outside, whoever asks them."""
    node.on = False
    service = _service()
    messages: List[Dict[str, Any]] = [dict(turn) for turn in TALK]
    if why == "an address it does not go to":
        node.refuses_settings = refusal("node", "units.setting_refused", "This can't be set.")
    elif why == "a form it does not have":
        messages[1]["name"] = "somebody"
    else:
        service.instruct_client.speaks = None
    with pytest.raises(NodeRefused, match="units.switched_off"):
        await service.instruct_client.chat.completions.create_with_completion(
            asker=ASKER, model="m", messages=messages, response_model=Plain, max_tokens=9, temperature=0.0
        )


async def test_google_s_own_sdk_asks_as_it_did(node: NodeWithModels) -> None:
    pytest.importorskip("google.genai")
    config = OpenAIConfig(api_key="a-key-of-google", model_name="gemini-2.5-flash", provider=LLMProvider.GOOGLE)
    client = OpenAICompatibleClient(config=config).instruct_client
    its_own = Mock(create_with_completion=AsyncMock(return_value=("what it said", "and how")))
    client.today = Mock(chat=Mock(completions=its_own))
    asked = {"model": "gemini-2.5-flash", "messages": TALK, "response_model": Plain}
    assert await client.chat.completions.create_with_completion(asker=ASKER, **asked) == ("what it said", "and how")
    its_own.create_with_completion.assert_awaited_once_with(**asked)
    assert (node.written, node.asks) == ([], [])


# --- Under which name, and with which key ----------------------------------------------------------------------------


async def test_a_model_is_told_once_and_again_with_a_new_key(node: NodeWithModels) -> None:
    node.replies = [answer(GOOD)] * 4
    service = _service()
    for key in (KEY, ANOTHER_KEY):
        service.update_api_key(key)
        for _ in range(2):
            await _ask(service)
    name = node.asks[0].name
    assert [asked.name for asked in node.asks] == [name] * 4
    assert [asked.key for asked in node.asks] == [KEY, KEY, ANOTHER_KEY, ANOTHER_KEY]
    assert node.written == [name, name]


async def test_an_old_key_told_by_one_who_gave_up_does_not_undo_a_new_one(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """To stop waiting does not stop the node. What it was being told still arrives, after the key was changed back."""
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    being_told, go_on, arrived = threading.Event(), threading.Event(), threading.Event()

    def unit_keep(unit: str, name: str, setting: str, secret: Optional[str] = None) -> str:
        if secret != ANOTHER_KEY:
            return node.unit_keep(unit, name, setting, secret)
        being_told.set()
        go_on.wait(30)
        kept = node.unit_keep(unit, name, setting, secret)
        arrived.set()
        return kept

    monkeypatch.setattr(ciris_server, "unit_keep", unit_keep)
    node.replies = [answer(GOOD)] * 3
    service = _service()
    await _ask(service)
    service.update_api_key(ANOTHER_KEY)
    gives_up = asyncio.create_task(_ask(service))
    await asyncio.to_thread(being_told.wait, 30)
    gives_up.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gives_up
    service.update_api_key(KEY)
    await _ask(service)
    go_on.set()
    await asyncio.to_thread(arrived.wait, 30)
    await _ask(service)
    assert [asked.key for asked in node.asks] == [KEY] * 3


async def test_what_a_person_changes_in_the_settings_reaches_the_node(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings are written into the environment, and a signal says so."""

    def set_to(provider: str, address: str, model: str, key: str) -> None:
        monkeypatch.setenv("CIRIS_LLM_PROVIDER", provider)
        monkeypatch.setenv("OPENAI_API_BASE", address)
        monkeypatch.setenv("CIRIS_LLM_MODEL_NAME", model)
        monkeypatch.setenv("CIRIS_LLM_API_KEY", key)

    node.replies = [answer(GOOD)] * 3
    set_to("mistral", PLACE, "some/model", KEY)
    service = _service()
    service.follow_env_settings(PRIMARY_BASE_URL_ENV, PRIMARY_MODEL_ENV)
    await _ask(service)
    set_to("deepinfra", ANOTHER_PLACE, "another/model", ANOTHER_KEY)
    await service.handle_token_refreshed("token_refreshed", "openai_api_key")
    await _ask(service)
    set_to("anthropic", "", "claude-opus-5-5", KEY)
    await service.handle_token_refreshed("token_refreshed", "openai_api_key")
    await _ask(service)
    asked_of = [(a.setting["speaks"], a.setting["address"], a.setting["model"], a.key) for a in node.asks]
    assert asked_of == [
        ("openai", PLACE, "some/model", KEY),
        ("openai", ANOTHER_PLACE, "another/model", ANOTHER_KEY),
        ("anthropic", "https://api.anthropic.com/v1", "claude-opus-5-5", KEY),
    ]


async def test_the_second_address_is_another_name_with_the_same_key(node: NodeWithModels) -> None:
    node.replies = [NOES["late"][1], answer(GOOD)]
    said, _ = await _ask(_service(base_urls=[PLACE, ANOTHER_PLACE]))
    assert said.model_dump() == THE_ANSWER
    assert [(asked.setting["address"], asked.key) for asked in node.asks] == [(PLACE, KEY), (ANOTHER_PLACE, KEY)]
    assert [asked.name.startswith(host) for asked, host in zip(node.asks, ("llm-", "eu-llm-"))] == [True, True]


async def test_two_who_share_a_model_share_its_name_only_if_all_of_it_is_the_same(node: NodeWithModels) -> None:
    node.replies = [answer(GOOD)] * 8
    replicas = [_service(), _service()]
    others = [_service(api_key=ANOTHER_KEY), _service(way="tools")]
    for service in [*replicas, *others] * 2:
        await _ask(service)
    names = [asked.name for asked in node.asks]
    assert names[0] == names[1] and len(set(names)) == 3
    assert names[:4] == names[4:], "nobody takes the name of another, call after call"
    assert sorted(node.written) == sorted(set(names)), "each is written once"
    assert [asked.key for asked in node.asks[:4]] == [KEY, KEY, ANOTHER_KEY, KEY]
    assert [asked.setting["object_by"] for asked in node.asks[:4]] == ["json", "json", "json", "function"]


# --- What is not asked any more --------------------------------------------------------------------------------------


def _agent_with(monkeypatch: pytest.MonkeyPatch, *services: OpenAICompatibleClient) -> ServiceRegistry:
    registry = ServiceRegistry()
    for service in services:
        registry.register_service(
            service_type=ServiceType.LLM,
            provider=service,
            priority=Priority.NORMAL,
            capabilities=[LLMCapabilities.CALL_LLM_STRUCTURED],
        )
    monkeypatch.setattr(node_models, "get_global_registry", lambda: registry)
    return registry


async def _remove(registry: ServiceRegistry, service: OpenAICompatibleClient) -> None:
    """As the route does for which a person presses the bin beside a provider."""
    registry._services[ServiceType.LLM] = [p for p in registry._services[ServiceType.LLM] if p.instance is not service]
    await node_models.take_back_unused(registry)


async def test_what_was_taken_out_between_two_runs_is_forgotten_by_the_node(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its key as well. What its owner has set there stays, and so does what another provider will ask with."""
    node.models = {
        "of-an-earlier-run": ({"address": "https://old.example.com/v1", "model": "some/model"}, KEY),
        "another-model-there": ({"address": PLACE, "model": "old/model"}, KEY),
        "asked-later": ({"address": ANOTHER_PLACE, "model": "some/model"}, KEY),
    }
    node.owners = {"their-own": {"address": "https://old.example.com/v1", "model": "some/model"}}
    first, second = _service(), _service(base_url=f"{ANOTHER_PLACE}/")
    _agent_with(monkeypatch, first, second)
    node.replies = [answer(GOOD)] * 2
    await _ask(first)
    assert sorted(node.forgotten) == ["another-model-there", "of-an-earlier-run"]
    assert "asked-later" in node.models
    await _ask(first)
    assert len(node.forgotten) == 2
    assert list(node.owners) == ["their-own"]


async def test_an_address_that_was_changed_is_forgotten_and_one_kept_for_need_is_not(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(base_urls=[PLACE, ANOTHER_PLACE])
    _agent_with(monkeypatch, service)
    node.replies = [NOES["late"][1], *[answer(GOOD)] * 3]
    await _ask(service)
    assert ([asked.setting["address"] for asked in node.asks], node.forgotten) == ([PLACE, ANOTHER_PLACE], [])
    service.update_base_url("https://new.example.com/v1")
    await _ask(service)
    assert sorted(node.forgotten) == sorted(asked.name for asked in node.asks[:2])
    service.update_base_url(PLACE)
    await _ask(service)
    assert (node.asks[-1].setting["address"], node.asks[-1].key) == (PLACE, KEY), "back again, so told again"


async def test_a_provider_that_is_removed_takes_its_key_along_and_no_other(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two keys for one model are two names there."""
    first, second, third = _service(), _service(api_key=ANOTHER_KEY), _service(api_key=ANOTHER_KEY)
    registry = _agent_with(monkeypatch, first, second, third)
    node.replies = [answer(GOOD)] * 4
    for service in (first, second, third):
        await _ask(service)
    of_the_first, of_the_others = node.asks[0].name, node.asks[1].name
    assert sorted(node.models) == sorted({of_the_first, of_the_others})
    await _remove(registry, second)
    assert node.forgotten == [], "the third asks with the same key"
    await _remove(registry, first)
    assert (node.forgotten, list(node.models)) == ([of_the_first], [of_the_others])
    await _ask(third)
    await _remove(registry, third)
    assert node.models == {}


async def test_who_stands_beside_the_providers_takes_nothing_back(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It does not know of them. And what was taken from it by mistake it tells once more."""
    beside, provider = _service(), _service(base_url=ANOTHER_PLACE)
    _agent_with(monkeypatch, provider)
    node.replies = [answer(GOOD)] * 4
    await _ask(provider)
    await _ask(beside)
    assert node.forgotten == []
    provider.update_base_url("https://new.example.com/v1")
    await _ask(provider)
    assert len(node.forgotten) == 2
    await _ask(beside)
    assert (node.asks[-1].setting["address"], node.asks[-1].key) == (PLACE, KEY)


@pytest.mark.parametrize("gone", [True, False])
async def test_a_node_that_cannot_forget_holds_nobody_up(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gone: bool
) -> None:
    service = _service()
    _agent_with(monkeypatch, service)
    node.models = {"of-an-earlier-run": ({"address": "https://old.example.com/v1", "model": "m"}, KEY)}
    if gone:
        node.unit_forget = Mock(side_effect=RuntimeError("no node is running"))  # type: ignore[method-assign]
        monkeypatch.setattr("ciris_server.unit_forget", node.unit_forget)
    else:
        node.refuses_to_list = refusal("node", "units.settings_unreadable", "The settings could not be read.")
    node.replies = [answer(GOOD)]
    assert (await _ask(service))[0].model_dump() == THE_ANSWER
    assert "may still hold models that nobody here asks any more" in caplog.text


# --- At the same time ------------------------------------------------------------------------------------------------


async def test_two_thoughts_at_once_are_not_mixed_up(node: NodeWithModels) -> None:
    both_are_asking = threading.Barrier(2, timeout=30)

    def reply(asked: Any) -> Dict[str, Any]:
        both_are_asking.wait()
        who = f"{asked.asker['thought']} of {asked.asker['task']}"
        return answer(json.dumps({"zeta": who} if asked.arguments["messages"] == TALK else {"zeta": who, "alpha": 1}))

    node.replies = [reply] * 4
    service = _service()
    first, second = await asyncio.gather(_ask(service, "th-1", "ta-1"), _ask(service, "th-2", "ta-2"))
    assert (first[0].zeta, second[0].zeta) == ("th-1 of ta-1", "th-2 of ta-2")
    for asked in node.asks[2:]:
        assert asked.arguments["messages"][2]["content"] == json.dumps(
            {"zeta": f"{asked.asker['thought']} of {asked.asker['task']}"}
        ), "each is asked again with its own answer"
    assert len(node.written) == 1


async def test_a_question_nobody_waits_for_any_more_holds_up_nobody(
    node: NodeWithModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It goes on at the node. Its thread is none of those the store is read in, and the program ends without it."""
    asked_in: List[threading.Thread] = []
    went_wrong: List[Any] = []
    monkeypatch.setattr(threading, "excepthook", went_wrong.append)
    answered = threading.Event()

    def slow(_: Any) -> Dict[str, Any]:
        asked_in.append(threading.current_thread())
        answered.wait(30)
        return answer(GOOD)

    node.replies = [slow, answer(GOOD)]
    service = _service()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_ask(service), 0.5)
        said, _ = await _ask(service)
        assert said.model_dump() == THE_ANSWER, "the next question does not wait for it"
        (thread,) = asked_in
        assert thread.daemon and thread.is_alive()
    finally:
        answered.set()
    await asyncio.to_thread(thread.join, 30)
    assert not thread.is_alive() and went_wrong == []
