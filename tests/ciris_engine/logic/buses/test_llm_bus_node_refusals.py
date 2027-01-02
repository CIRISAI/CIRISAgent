"""The node's own no at the bus: it is told to the person, it is not asked about again, and no provider is blamed.

A real bus over real services, which ask a stand-in for the node (``tests/fixtures/node_models.py``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Tuple
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import BaseModel

from ciris_engine.logic.buses import llm_bus as bus_module
from ciris_engine.logic.buses.llm_bus import LLMBus
from ciris_engine.logic.conscience.transport import categorize_conscience_error, is_worth_another_attempt
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.logic.services.runtime.llm_service import provider_limits
from ciris_engine.logic.services.runtime.llm_service.service import OpenAICompatibleClient, OpenAIConfig
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.capabilities import LLMCapabilities
from tests.fixtures.node_models import NodeWithModels, answer, node_in_this_process, refusal

WHY = "Everything is halted. Nothing is asked of any service until the halt ends."


class Plain(BaseModel):
    zeta: str


GOOD = answer('{"zeta": "z"}')
HALTED = refusal("node", "admission_halted", WHY)
#: The bus takes an error with 429 anywhere in it for a service that wants a pause. This is none.
NOT_ALLOWED = refusal(
    "node", "units.address_not_allowed", "This address can't be asked.", detail="http://a.lan:4290/v1"
)
WRONG_KEY = refusal("service", "units.key_refused", "The service does not take this key.", detail="HTTP 401")


class Clock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def timestamp(self) -> float:
        return self.now().timestamp()


def _service(name: str) -> OpenAICompatibleClient:
    config = OpenAIConfig(api_key=f"the-key-of-{name}", model_name="m", base_url=f"https://{name}.example.com/v1")
    return OpenAICompatibleClient(config=config, service_name=name)


def _bus(*services: OpenAICompatibleClient) -> LLMBus:
    """The first of ``services`` is asked first."""
    registry = ServiceRegistry()
    for service, priority in zip(services, (Priority.HIGH, Priority.NORMAL, Priority.LOW)):
        registry.register_service(
            service_type=ServiceType.LLM,
            provider=service,
            priority=priority,
            capabilities=[LLMCapabilities.CALL_LLM_STRUCTURED],
        )
    return LLMBus(service_registry=registry, time_service=Clock(), telemetry_service=None)  # type: ignore[arg-type]


async def _ask(bus: LLMBus) -> Tuple[BaseModel, Any]:
    talk: List[Dict[str, Any]] = [{"role": "user", "content": "Well?"}]
    try:
        return await bus.call_llm_structured(
            messages=talk, response_model=Plain, handler_name="test", thought_id="th", task_id="ta"
        )
    finally:
        await asyncio.sleep(0)  # the person is told beside the call


def _failures(bus: LLMBus, *services: OpenAICompatibleClient) -> List[int]:
    of_the_bus = [breaker.consecutive_failures for breaker in bus.circuit_breakers.values()]
    return of_the_bus + [service.circuit_breaker.consecutive_failures for service in services]


@pytest.fixture
def node() -> Iterator[NodeWithModels]:
    node = NodeWithModels()
    with node_in_this_process(node):
        yield node


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """What the person is told of a failure."""
    told = AsyncMock(return_value=True)
    monkeypatch.setattr(bus_module.error_emitter, "emit_llm_failure", told)
    return told


def _who(node: NodeWithModels) -> List[str]:
    return [str(asked.setting["address"]).split("//")[1].split(".")[0] for asked in node.asks]


@pytest.mark.parametrize("no", [HALTED, NOT_ALLOWED], ids=["halted", "another no"])
async def test_it_is_not_asked_about_again_and_counts_against_nobody(
    node: NodeWithModels, told: AsyncMock, no: Dict[str, Any]
) -> None:
    first = _service("first")
    bus = _bus(first)
    times = 7  # a breaker opens after five
    node.replies = [no] * times
    for _ in range(times):
        with pytest.raises(RuntimeError, match="All LLM services failed") as failed:
            await _ask(bus)
    assert len(node.asks) == times
    assert set(_failures(bus, first)) == {0}
    assert [call.kwargs["error_summary"] for call in told.await_args_list] == [no["refusal"]["text"]] * times
    assert categorize_conscience_error(failed.value) == "CIRCUIT_OPEN"
    assert not is_worth_another_attempt(failed.value)
    node.replies = [GOOD]
    said, _ = await _ask(bus)
    assert said.model_dump() == {"zeta": "z"}, "once the node asks again, so does everybody"


@pytest.mark.parametrize("reason", ["admission_halted", "units.halt_unknown"])
async def test_under_a_halt_nobody_else_is_asked(node: NodeWithModels, told: AsyncMock, reason: str) -> None:
    services = [_service("first"), _service("second"), _service("third")]
    bus = _bus(*services)
    node.replies = [
        refusal("service", "units.key_refused", "The key.", detail="HTTP 401"),
        refusal("node", reason, WHY),
    ]
    with pytest.raises(RuntimeError, match=reason):
        await _ask(bus)
    assert _who(node) == ["first", "second"]
    assert told.await_args_list[0].kwargs["error_summary"] == WHY


async def test_an_address_the_node_does_not_go_to_is_asked_from_here_unless_its_owner_says_no(
    node: NodeWithModels, told: AsyncMock
) -> None:
    node.refuses_settings = refusal("node", "units.setting_refused", "This can't be set.", detail="no https address")
    choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"zeta": "z"}'}}
    said = {"id": "c", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice]}
    asked: List[Any] = []

    def outside(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        return httpx.Response(200, json=said)

    first = _service("first")
    first.client._client = httpx.AsyncClient(transport=httpx.MockTransport(outside))
    bus = _bus(first)
    assert (await _ask(bus))[0].model_dump() == {"zeta": "z"}
    assert (len(asked), node.asks) == (1, [])
    told.assert_not_awaited()

    node.on = False
    with pytest.raises(RuntimeError, match="units.switched_off"):
        await _ask(bus)
    assert len(asked) == 1
    assert told.await_args_list[0].kwargs["error_summary"] == "This adapter is switched off on this device."
    assert set(_failures(bus, first)) == {0}


async def test_where_the_node_may_not_ask_one_provider_the_next_is_asked(node: NodeWithModels, told: AsyncMock) -> None:
    bus = _bus(_service("first"), _service("second"))
    node.replies = [NOT_ALLOWED, GOOD]
    said, usage = await _ask(bus)
    assert said.model_dump() == {"zeta": "z"}
    assert _who(node) == ["first", "second"]
    told.assert_not_awaited()


@pytest.mark.parametrize("replies", [[WRONG_KEY, NOT_ALLOWED], [NOT_ALLOWED, WRONG_KEY]], ids=["before", "after"])
async def test_what_a_provider_answered_is_what_went_wrong(
    node: NodeWithModels, told: AsyncMock, replies: List[Dict[str, Any]]
) -> None:
    bus = _bus(_service("first"), _service("second"))
    node.replies = list(replies)
    with pytest.raises(RuntimeError) as failed:
        await _ask(bus)
    assert categorize_conscience_error(failed.value) == "AUTH_ERROR"
    assert "does not take this key" in told.await_args_list[0].kwargs["error_summary"]


@pytest.mark.parametrize(
    "reason, detail",
    [
        ("units.rate_limited", "HTTP 429 rate_limit_exceeded"),
        ("units.in_flight_budget", "HTTP 402 openrouter_in_flight_budget"),
        ("units.fault", "HTTP 503"),
        ("units.unreachable", None),
    ],
)
async def test_what_passes_by_itself_is_waited_out_as_before(
    node: NodeWithModels, told: AsyncMock, monkeypatch: pytest.MonkeyPatch, reason: str, detail: str
) -> None:
    monkeypatch.setattr(provider_limits, "IN_FLIGHT_BACKOFF_BASE_S", 0.05)
    monkeypatch.setattr(provider_limits, "IN_FLIGHT_MIN_WAIT_S", 0.05)
    monkeypatch.setattr(bus_module, "IN_FLIGHT_RELEASE_SPREAD_S", 0.05)
    monkeypatch.setattr(LLMBus, "_extract_retry_after_time", lambda *_: 0.05)
    first, second = _service("first"), _service("second")
    bus = _bus(first, second)
    node.replies = [refusal("unreachable", reason, "Later.", detail=detail, retry_after_ms=100), GOOD]
    said, _ = await _ask(bus)
    assert said.model_dump() == {"zeta": "z"}
    assert _who(node) == ["first", "first"], "the same provider, after the pause"
    told.assert_not_awaited()
