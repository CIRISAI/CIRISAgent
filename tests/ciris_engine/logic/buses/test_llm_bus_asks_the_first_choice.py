"""A person's own AI provider is asked first, whatever the others' speed, and the next one in time if it can't answer.

`service_initializer` registers the provider a person set up at HIGH priority and, for somebody signed in with Google or
Apple, CIRIS's hosted one beside it as a fallback at NORMAL. The bus read every named provider's priority as the highest
and then asked the fastest: somebody with a model on their own computer had most messages answered by the hosted one.

Asked in order, the first one must leave the next one time to answer. Alone, a provider that is down is waited for up to
90s, and one that is silent for a whole HTTP timeout: as long as the stage a call belongs to has.

The real limits, on a clock that is moved on instead of waited for.
"""

import asyncio
import gc
import selectors
import time
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Iterator, List, Optional, Tuple, Type

import httpx
import openai
import pytest
from pydantic import BaseModel

from ciris_engine.logic.adapters.base_observer import BillingServiceError
from ciris_engine.logic.buses.llm_bus import LLMBus
from ciris_engine.logic.config import llm_budget
from ciris_engine.logic.config.llm_budget import (
    CONNECT_TIMEOUT_S,
    STANDBY_PATIENCE_S,
    STANDBY_RESERVE_S,
    Deadline,
    llm_call_deadline,
)
from ciris_engine.logic.registries.base import Priority, ServiceRegistry
from ciris_engine.logic.services.runtime.llm_service.provider_limits import (
    LIMIT_SOURCE_IN_FLIGHT,
    ProviderLimitError,
    ProviderLimitFault,
    ProviderLimitFaultCode,
)
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.resources import ResourceUsage
from ciris_engine.schemas.services.capabilities import LLMCapabilities

STAGE_S = 45.0  # what a stage gives one call to a provider on the internet
REQUEST = httpx.Request("POST", "http://model.test/v1/chat/completions")


def _refusal(kind: Type[openai.APIStatusError], status: int, message: str) -> Exception:
    """What the client raises for this answer, worded as the library words it."""
    text = f"Error code: {status} - {{'error': {{'message': '{message}'}}}}"
    return kind(text, response=httpx.Response(status, request=REQUEST), body=None)


NOT_RUNNING = openai.APIConnectionError(request=REQUEST)
BUSY = _refusal(openai.InternalServerError, 503, "Service Unavailable")
LIMITED = _refusal(openai.RateLimitError, 429, "Rate limit reached. Please try again in 20s.")
NO_QUOTA = _refusal(openai.RateLimitError, 429, "You exceeded your current quota.")
WRONG_KEY = _refusal(openai.AuthenticationError, 401, "Incorrect API key provided")
NO_CREDIT = BillingServiceError(message="LLM billing service error.", status_code=402)
TOO_MANY_AT_ONCE = ProviderLimitError(
    ProviderLimitFault(
        code=ProviderLimitFaultCode.IN_FLIGHT_BUDGET,
        http_status=402,
        limit_source=LIMIT_SOURCE_IN_FLIGHT,
        retry_after_s=20,
    )
)


class Answer(BaseModel):
    by: str = ""


class Clock:
    def now(self) -> datetime:
        return datetime.fromtimestamp(time.time(), timezone.utc)

    def timestamp(self) -> float:
        return time.time()


class Provider:
    """A provider as the runtime makes them, with a name of its own: answers after `seconds`, or fails with `error`."""

    def __init__(self, service_name: str, seconds: float = 2.0, error: Optional[Exception] = None) -> None:
        self.service_name, self.seconds, self.error, self.asked = service_name, seconds, error, 0

    async def call_llm_structured(
        self, messages: List[Any], response_model: Type[BaseModel], **kwargs: Any
    ) -> Tuple[BaseModel, ResourceUsage]:
        self.asked += 1
        await asyncio.sleep(self.seconds)
        if self.error:
            raise self.error
        usage = ResourceUsage(tokens_used=2, tokens_input=1, tokens_output=1, model_used="m")
        return response_model(by=self.service_name), usage

    def get_capabilities(self) -> Any:
        class Capabilities:
            supports_operation_list = [LLMCapabilities.CALL_LLM_STRUCTURED.value]

        return Capabilities()

    async def is_healthy(self) -> bool:
        return True


def _bus(*providers: Tuple[Any, ...]) -> LLMBus:
    """A bus over (provider, priority[, metadata])."""
    registry = ServiceRegistry()
    for provider, priority, *metadata in providers:
        registry.register_service(
            service_type=ServiceType.LLM,
            provider=provider,
            priority=priority,
            capabilities=[LLMCapabilities.CALL_LLM_STRUCTURED],
            metadata=metadata[0] if metadata else {},
        )
    return LLMBus(service_registry=registry, time_service=Clock(), telemetry_service=None)


async def _ask(bus: LLMBus, stage_s: float = STAGE_S, **kwargs: Any) -> Tuple[str, float]:
    """One call of a stage that has `stage_s` for it: who answered, and after how many seconds."""
    begun = time.monotonic()
    with llm_call_deadline(stage_s):
        call = bus.call_llm_structured([{"role": "user", "content": "hi"}], Answer, handler_name="test", **kwargs)
        answer, _ = await asyncio.wait_for(call, stage_s)
    assert isinstance(answer, Answer)
    return answer.by, time.monotonic() - begun


async def _ask_often(bus: LLMBus, times: int, **kwargs: Any) -> None:
    for _ in range(times):
        await _ask(bus, **kwargs)


class _Leap(selectors.DefaultSelector):
    """Moves the clock on to the next timer instead of waiting for it."""

    now = 0.0

    def select(self, timeout: Optional[float] = None) -> Any:
        ready = super().select(0)
        if not ready:
            assert timeout is not None, "everything waits for something that never comes"
            self.now += timeout
        return ready


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Any], Any]]:
    """Runs a coroutine on the moved clock. The bus, its breakers and the deadlines read the same one."""
    selector = _Leap()
    loop = asyncio.SelectorEventLoop(selector)
    monkeypatch.setattr(loop, "time", lambda: selector.now)
    monkeypatch.setattr(time, "time", lambda: 1_900_000_000 + selector.now)
    monkeypatch.setattr(time, "monotonic", lambda: selector.now)
    monkeypatch.setattr(llm_budget, "Deadline", partial(Deadline, clock=lambda: selector.now))
    yield loop.run_until_complete
    loop.close()


# ── who is asked first ──────────────────────────────────────────────────────


def test_the_own_provider_is_asked_though_the_hosted_one_is_faster(run) -> None:
    own, hosted = Provider("local_primary", 4), Provider("ciris_proxy_fallback", 1)
    run(_ask_often(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL)), 10))
    assert (own.asked, hosted.asked) == (10, 0)


def test_a_provider_added_as_the_last_resort_waits_for_the_others_to_fail(run) -> None:
    spare, primary = Provider("added_later", 1), Provider("openai_primary", 4)
    run(_ask_often(_bus((spare, Priority.FALLBACK), (primary, Priority.HIGH)), 5))
    assert (primary.asked, spare.asked) == (5, 0)


def test_a_new_order_is_followed_from_the_next_message_on(run) -> None:
    first, second = Provider("a"), Provider("b")
    bus = _bus((first, Priority.HIGH), (second, Priority.LOW))
    run(_ask_often(bus, 3))
    assert bus.service_registry.set_provider_priority("b", Priority.CRITICAL, ServiceType.LLM)
    run(_ask_often(bus, 3))
    assert (first.asked, second.asked) == (3, 3)


def test_providers_of_one_rank_still_share_the_work_by_speed(run) -> None:
    slow, fast = Provider("replica_1", 4), Provider("replica_2", 1)
    run(_ask_often(_bus((slow, Priority.HIGH), (fast, Priority.HIGH)), 10))
    assert fast.asked > slow.asked


def test_a_named_provider_for_one_field_is_not_asked_about_another(run) -> None:
    law, general = Provider("law_model", 1), Provider("general_model", 4)
    run(_ask_often(_bus((law, Priority.HIGH, {"domain": "legal"}), (general, Priority.HIGH)), 4, domain="medical"))
    assert (law.asked, general.asked) == (0, 4)


# ── when the first one can't answer ─────────────────────────────────────────


@pytest.mark.parametrize(
    "error", [NOT_RUNNING, BUSY, LIMITED, TOO_MANY_AT_ONCE, NO_QUOTA, WRONG_KEY, ValueError("broken")], ids=repr
)
def test_one_that_fails_holds_the_next_one_up_for_seconds(run, error: Exception) -> None:
    own, hosted = Provider("own", 0.1, error), Provider("hosted", 2)
    by, seconds = run(_ask(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL))))
    assert by == "hosted" and seconds <= STANDBY_PATIENCE_S + 2
    assert own.asked >= 1


def test_the_pause_a_provider_asks_for_holds_up_no_later_call(run) -> None:
    own, hosted = Provider("own", 0.1, TOO_MANY_AT_ONCE), Provider("hosted", 2)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))

    async def three_calls() -> List[Tuple[str, float]]:
        calls = [await _ask(bus), await _ask(bus)]
        own.error = None
        await asyncio.sleep(20)
        return [*calls, await _ask(bus)]

    calls = run(three_calls())
    assert [by for by, _ in calls] == ["hosted", "hosted", "own"]
    assert calls[1][1] == pytest.approx(2)


@pytest.mark.parametrize("stage_s, alone_s", [(STAGE_S, STAGE_S - STANDBY_RESERVE_S), (20.0, 10.0)])
def test_a_silent_one_leaves_the_next_one_time_to_answer(run, stage_s: float, alone_s: float) -> None:
    own, hosted = Provider("own", 1000), Provider("hosted", 2)
    by, seconds = run(_ask(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL)), stage_s))
    assert (by, seconds) == ("hosted", pytest.approx(alone_s + 2))


def test_a_silent_one_costs_one_call_its_time_and_is_asked_again_later(run) -> None:
    own, hosted = Provider("own", 1000), Provider("hosted", 2)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))

    async def three_calls() -> List[Tuple[str, float]]:
        calls = [await _ask(bus), await _ask(bus)]
        own.seconds = 2
        await asyncio.sleep(60)
        return [*calls, await _ask(bus)]

    calls = run(three_calls())
    assert [by for by, _ in calls] == ["hosted", "hosted", "own"]
    assert calls[1][1] == pytest.approx(2)


@pytest.mark.parametrize("error", [WRONG_KEY, NO_CREDIT, BUSY], ids=repr)
def test_one_that_just_failed_is_asked_last_for_a_while_but_not_left_out(run, error: Exception) -> None:
    own, hosted = Provider("own", 3, BUSY), Provider("hosted", 2)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))

    async def then_the_other_one_fails() -> List[str]:
        answers = [await _ask(bus)]
        assert bus._rate_limited_until["own"] > time.time()  # the settings page goes on showing its rest
        own.error = None
        answers.append(await _ask(bus))
        hosted.seconds, hosted.error = 0.1, error
        return [by for by, _ in [*answers, await _ask(bus), await _ask(bus)]]

    assert run(then_the_other_one_fails()) == ["hosted", "hosted", "own", "own"]


def test_one_that_is_only_slow_may_still_answer_first(run) -> None:
    own, hosted = Provider("own", 32), Provider("hosted", 5)
    by, seconds = run(_ask(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL))))
    assert (by, seconds, hosted.asked) == ("own", pytest.approx(32), 1)


def test_one_that_is_only_slow_keeps_all_of_its_time_if_the_next_one_fails(run) -> None:
    own, hosted = Provider("own", 40), Provider("hosted", 0.1, WRONG_KEY)
    assert run(_ask(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL)))) == ("own", pytest.approx(40))


@pytest.mark.parametrize(
    "hosted, answers, after_s",
    [
        (Provider("hosted", 2), "hosted", 17),
        (Provider("hosted", 1000), "own", 36),
        *((Provider("hosted", 0.1, error), "own", 36) for error in (WRONG_KEY, BUSY, NOT_RUNNING)),
    ],
    ids=lambda case: f"{case.seconds}s {case.error!r}" if isinstance(case, Provider) else None,
)
def test_a_call_that_queues_too_long_asks_the_next_one_too_and_keeps_its_place(run, hosted, answers, after_s) -> None:
    own = Provider("own", 18)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))
    fits = bus._max_in_flight_per_service

    async def one_too_many_and_one_later() -> List[Tuple[str, float]]:
        return [*await asyncio.gather(*(_ask(bus) for _ in range(fits + 1))), await _ask(bus)]

    calls = run(one_too_many_and_one_later())
    assert [by for by, _ in calls] == ["own"] * fits + [answers, "own"]  # a queue is no failure
    assert calls[fits][1] == pytest.approx(after_s)  # 36 s is what it takes with nobody behind


@pytest.mark.parametrize("failures", [1, 2])
def test_a_second_try_that_queues_is_not_given_up_if_nobody_behind_can_answer(run, failures: int) -> None:
    own, hosted = Provider("own", 0.1, BUSY), Provider("hosted", 0.1, WRONG_KEY)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))

    async def others_take_its_slot() -> List[Tuple[str, float]]:
        call = asyncio.ensure_future(_ask(bus))
        while own.asked < failures:
            await asyncio.sleep(0.5)
        await asyncio.sleep(0.5)
        own.seconds, own.error = 11, None
        return await asyncio.gather(call, *(_ask(bus) for _ in range(2 * bus._max_in_flight_per_service)))

    assert {by for by, _ in run(others_take_its_slot())} == {"own"} and hosted.asked >= 1


def test_who_waits_for_one_provider_alone_goes_before_a_call_another_one_works_on(run, monkeypatch) -> None:
    monkeypatch.setenv("CIRIS_LLM_MAX_CONCURRENT", "1")
    own, hosted = Provider("own", 20), Provider("hosted", 1000)
    bus, answered = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL)), []

    async def call(name: str, comes_after_s: float) -> None:
        await asyncio.sleep(comes_after_s)
        await _ask(bus)
        answered.append(name)

    async def one_after_another() -> None:
        asyncio.get_running_loop().call_later(1, setattr, own, "seconds", 2)
        await asyncio.gather(call("working", 0), call("asks both", 0.5), call("asks one", 18), call("later", 21))

    run(one_after_another())
    assert answered == ["working", "asks one", "asks both", "later"]  # it gives way once, or it'd wait for ever


@pytest.mark.parametrize("cap", [None, 30])
@pytest.mark.parametrize("turns", range(6))
def test_a_call_cancelled_in_the_moment_its_slot_is_free_leaves_the_slot_to_others(run, turns, cap) -> None:
    async def cancelled_some_turns_later() -> None:
        slots = asyncio.Semaphore(0)
        queued = asyncio.ensure_future(LLMBus._slot_within(slots, cap))
        await asyncio.sleep(1)
        slots.release()
        for _ in range(turns):
            await asyncio.sleep(0)
        in_time = queued.cancel()
        await asyncio.wait([queued])
        assert queued.cancelled() == in_time and slots.locked() == (not in_time)

    run(cancelled_some_turns_later())


@pytest.mark.parametrize("error", [WRONG_KEY, NO_CREDIT, BUSY], ids=repr)
def test_the_first_one_is_waited_for_after_all_if_nobody_behind_it_can_answer(run, error: Exception) -> None:
    own, hosted = Provider("own", 1, BUSY), Provider("hosted", 0.1, error)
    bus = _bus((own, Priority.HIGH), (hosted, Priority.NORMAL))

    async def busy_for_a_while() -> Tuple[str, float]:
        asyncio.get_running_loop().call_later(25, setattr, own, "error", None)
        return await _ask(bus)

    assert run(busy_for_a_while())[0] == "own"


def test_a_computer_that_is_off_is_waited_for_with_nobody_to_ask_instead(run) -> None:
    own = Provider("own", CONNECT_TIMEOUT_S, openai.APITimeoutError(request=REQUEST))

    async def awake_after_110_seconds() -> Tuple[str, float]:
        asyncio.get_running_loop().call_later(110, vars(own).update, {"seconds": 5, "error": None})
        return await _ask(_bus((own, Priority.HIGH)), 240.0)

    assert run(awake_after_110_seconds())[0] == "own"


def test_what_the_one_that_lost_ran_into_is_read_before_it_is_dropped(run, caplog) -> None:
    own, hosted = Provider("own", 32), Provider("hosted", 2, NO_CREDIT)  # both end in the same moment
    assert run(_ask(_bus((own, Priority.HIGH), (hosted, Priority.NORMAL))))[0] == "own" and hosted.asked == 1
    gc.collect()
    assert "never retrieved" not in caplog.text


@pytest.mark.parametrize("beside", ["nobody", "one that is cooling down"])
def test_with_nobody_to_ask_instead_it_is_waited_for_as_ever(run, beside: str) -> None:
    own, hosted = Provider("own", 1, BUSY), Provider("hosted")
    bus = _bus((own, Priority.HIGH), *([(hosted, Priority.NORMAL)] if beside != "nobody" else []))

    async def busy_for_a_while() -> Tuple[str, float]:
        bus._set_rate_limit_cooldown("hosted", 300)
        asyncio.get_running_loop().call_later(25, setattr, own, "error", None)
        return await _ask(bus)

    assert run(busy_for_a_while())[0] == "own" and hosted.asked == 0


def test_no_credit_at_the_first_one_is_reported_only_if_nobody_else_answers(run) -> None:
    hosted, own = Provider("hosted", 0.1, NO_CREDIT), Provider("own_key", 2)
    assert run(_ask(_bus((hosted, Priority.HIGH), (own, Priority.NORMAL))))[0] == "own_key"
    with pytest.raises(BillingServiceError):
        run(_ask(_bus((hosted, Priority.HIGH))))
