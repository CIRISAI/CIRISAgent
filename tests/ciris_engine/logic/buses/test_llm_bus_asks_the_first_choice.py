"""A person's own AI provider is asked first, whatever the others' speed.

`service_initializer` registers the provider a person set up at HIGH priority and, for somebody signed in with Google or
Apple, CIRIS's hosted one beside it as a fallback at NORMAL. The bus read every named provider's priority as the highest
and then asked the fastest: somebody with a model on their own computer had most messages answered by the hosted one.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, List, Tuple, Type

import pytest
from pydantic import BaseModel

from ciris_engine.logic.buses.llm_bus import LLMBus
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.resources import ResourceUsage
from ciris_engine.schemas.services.capabilities import LLMCapabilities


class Answer(BaseModel):
    content: str = "ok"


class Clock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def timestamp(self) -> float:
        return self.now().timestamp()


class Provider:
    """A provider as the runtime makes them: with a name of its own."""

    def __init__(self, service_name: str, seconds: float = 0.0) -> None:
        self.service_name = service_name
        self.seconds = seconds
        self.fails = False
        self.asked = 0

    async def call_llm_structured(
        self, messages: List[Any], response_model: Type[BaseModel], **kwargs: Any
    ) -> Tuple[BaseModel, ResourceUsage]:
        self.asked += 1
        await asyncio.sleep(self.seconds)
        if self.fails:
            raise ValueError("this provider is broken")
        return response_model(), ResourceUsage(tokens_used=2, tokens_input=1, tokens_output=1, model_used="m")

    def get_capabilities(self) -> Any:
        class Capabilities:
            supports_operation_list = [LLMCapabilities.CALL_LLM_STRUCTURED.value]

        return Capabilities()

    async def is_healthy(self) -> bool:
        return True


def _bus(*providers: Tuple[Provider, Priority, dict]) -> LLMBus:
    registry = ServiceRegistry()
    for provider, priority, metadata in providers:
        registry.register_service(
            service_type=ServiceType.LLM,
            provider=provider,
            priority=priority,
            capabilities=[LLMCapabilities.CALL_LLM_STRUCTURED],
            metadata=metadata,
        )
    return LLMBus(service_registry=registry, time_service=Clock(), telemetry_service=None)


async def _ask(bus: LLMBus, times: int, **kwargs: Any) -> None:
    for _ in range(times):
        await bus.call_llm_structured(
            messages=[{"role": "user", "content": "hi"}], response_model=Answer, handler_name="test", **kwargs
        )


@pytest.mark.asyncio
async def test_the_own_provider_is_asked_though_the_hosted_one_is_faster() -> None:
    own, hosted = Provider("local_primary", seconds=0.03), Provider("ciris_proxy_fallback")
    await _ask(_bus((own, Priority.HIGH, {}), (hosted, Priority.NORMAL, {})), 10)
    assert (own.asked, hosted.asked) == (10, 0)


@pytest.mark.asyncio
async def test_the_hosted_one_answers_when_the_own_provider_fails() -> None:
    own, hosted = Provider("local_primary"), Provider("ciris_proxy_fallback")
    own.fails = True
    await _ask(_bus((own, Priority.HIGH, {}), (hosted, Priority.NORMAL, {})), 1)
    assert own.asked >= 1 and hosted.asked == 1


@pytest.mark.asyncio
async def test_a_provider_added_as_the_last_resort_waits_for_the_others_to_fail() -> None:
    spare, primary = Provider("added_later"), Provider("openai_primary", seconds=0.03)
    await _ask(_bus((spare, Priority.FALLBACK, {}), (primary, Priority.HIGH, {})), 5)
    assert (primary.asked, spare.asked) == (5, 0)


@pytest.mark.asyncio
async def test_a_new_order_is_followed_from_the_next_message_on() -> None:
    first, second = Provider("a"), Provider("b")
    bus = _bus((first, Priority.HIGH, {}), (second, Priority.LOW, {}))
    await _ask(bus, 3)
    assert bus.service_registry.set_provider_priority("b", Priority.CRITICAL, ServiceType.LLM)
    await _ask(bus, 3)
    assert (first.asked, second.asked) == (3, 3)


@pytest.mark.asyncio
async def test_providers_of_one_rank_still_share_the_work_by_speed() -> None:
    slow, fast = Provider("replica_1", seconds=0.03), Provider("replica_2")
    await _ask(_bus((slow, Priority.HIGH, {}), (fast, Priority.HIGH, {})), 10)
    assert fast.asked > slow.asked


@pytest.mark.asyncio
async def test_a_named_provider_for_one_field_is_not_asked_about_another() -> None:
    law, general = Provider("law_model"), Provider("general_model", seconds=0.03)
    await _ask(_bus((law, Priority.HIGH, {"domain": "legal"}), (general, Priority.HIGH, {})), 4, domain="medical")
    assert (law.asked, general.asked) == (0, 4)
