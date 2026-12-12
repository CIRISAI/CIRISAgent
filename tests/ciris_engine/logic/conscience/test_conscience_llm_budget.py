"""The conscience facility owns its own LLM budget.

From the 2026-09-04 five-platform RCA: four conscience calls hung in parallel for ~5 minutes. Below the
conscience a single call can run 3 provider attempts x (1 + 2 reasks) x 60s; above it there was nothing
(round_timeout_seconds is applied nowhere). The facility now has a budget sized to one honest call, retried.

The same RCA's other finding (a gate verb echoed as the action's name) belonged to the retired shards' verb
fields; the three shards' slot verdicts and their synonyms are pinned in test_conscience_shards.py. The
end-to-end cases run through IRIS-V (VoiceConscience), the single-call shard.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ciris_engine.logic.conscience import core as conscience_core
from ciris_engine.logic.conscience.core import ConscienceConfig, _BaseConscience
from ciris_engine.logic.conscience.shards import VoiceConscience
from ciris_engine.logic.conscience.transport import is_transport_failure
from ciris_engine.schemas.conscience.shards import VoiceResult
from tests.ciris_engine.logic.conscience import conscience_golden as kg


def _voice() -> VoiceResult:
    return VoiceResult(voice_verdict="pass", integrity_verdict="pass")


# --- 1. the facility budget ------------------------------------------------


class _Shard(_BaseConscience):
    """Minimal concrete shard to exercise the helper in isolation."""

    async def check(self, action: Any, context: Any) -> Any:  # pragma: no cover - not used
        raise NotImplementedError


def _shard(timeout: float = 0.05, retries: int = 1) -> _Shard:
    cfg = ConscienceConfig(llm_call_timeout_seconds=timeout, llm_call_retries=retries)
    ts = MagicMock()
    ts.now.return_value = datetime.now(timezone.utc)
    return _Shard(MagicMock(), cfg, sink=MagicMock(), time_service=ts)


def _sink(side_effect: Any) -> MagicMock:
    sink = MagicMock()
    sink.llm.call_llm_structured = AsyncMock(side_effect=side_effect)
    return sink


async def _hang(**_: Any) -> Any:
    await asyncio.sleep(10)


@pytest.mark.asyncio
async def test_a_hung_call_is_cancelled_and_retried_once_with_a_fresh_call() -> None:
    answered = (_voice(), None)
    calls = {"n": 0}

    async def first_hangs_then_answers(**_: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(10)
        return answered

    result = await _shard()._call_llm_with_budget(
        _sink(first_hangs_then_answers), handler_name="voice_conscience"
    )
    assert result is answered
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_budget_exhausted_by_timeouts_surfaces_as_transport() -> None:
    """Exhausted -> TimeoutError, categorised TIMEOUT, so the caller's transport
    branch returns unavailable_result: fail-closed, check_ran=False, no further
    retry -- the #1049 contract, reached only after the facility tried."""
    sink = _sink(_hang)
    with pytest.raises(TimeoutError) as ei:
        await _shard()._call_llm_with_budget(sink, handler_name="voice_conscience")
    assert sink.llm.call_llm_structured.await_count == 2
    assert is_transport_failure(ei.value), "a facility timeout must read as TIMEOUT to the transport categoriser"


@pytest.mark.asyncio
async def test_a_schema_failure_gets_one_fresh_attempt_then_is_reraised() -> None:
    boom = RuntimeError(
        "LLM response validation failed for VoiceResult - integrity_verdict Field required"
    )
    sink = _sink([boom, boom])
    with patch.object(conscience_core, "categorize_conscience_error", return_value="VALIDATION_ERROR"):
        with pytest.raises(RuntimeError):
            await _shard()._call_llm_with_budget(sink, handler_name="voice_conscience")
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
async def test_a_schema_failure_then_success_returns_the_answer() -> None:
    answered = (_voice(), None)
    sink = _sink([RuntimeError("validation failed"), answered])
    with patch.object(conscience_core, "categorize_conscience_error", return_value="VALIDATION_ERROR"):
        assert await _shard()._call_llm_with_budget(sink, handler_name="x") is answered


#: What the conscience actually receives when the provider times out: the
#: LLM service raises TimeoutError("LLM API timeout - circuit breaker
#: activated") on the first occurrence (#1186), and the bus -- one attempt
#: per provider -- wraps it (llm_bus.py, "All LLM services failed for ...").
#: This is the exact shape #1247 counted 44 times.
_BUS_TIMEOUT = (
    "All LLM services failed for voice_conscience. "
    "Last error: LLM API timeout - circuit breaker activated"
)


@pytest.mark.asyncio
async def test_a_provider_reported_timeout_gets_a_fresh_attempt() -> None:
    """CIRISAgent#1247, the dominant root cause.

    Nothing below the conscience retries a timeout since #1186, so this loop is
    the only retry layer. It used to re-raise any transport failure at once
    ("the provider already retried") -- true before #1186, false after -- so a
    provider-reported timeout got ONE attempt against a budget profile that
    promises four. One slow draw = a faculty that did not run.
    """
    answered = (_voice(), None)
    sink = _sink([RuntimeError(_BUS_TIMEOUT), answered])
    result = await _shard(retries=3)._call_llm_with_budget(sink, handler_name="voice_conscience")
    assert result is answered
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
async def test_provider_timeouts_exhaust_the_budget_then_read_as_transport() -> None:
    sink = _sink([RuntimeError(_BUS_TIMEOUT)] * 4)
    with pytest.raises(RuntimeError) as ei:
        await _shard(retries=3)._call_llm_with_budget(sink, handler_name="voice_conscience")
    assert sink.llm.call_llm_structured.await_count == 4, "attempts are bounded by llm_call_retries + 1"
    assert is_transport_failure(ei.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "All LLM services failed for x. Last error: Connection error.",
        "All LLM services failed for x. Last error: Error code: 503 - Service Unavailable",
    ],
)
async def test_transient_transport_is_retried(message: str) -> None:
    answered = (_voice(), None)
    sink = _sink([RuntimeError(message), answered])
    with patch.object(
        conscience_core,
        "categorize_conscience_error",
        return_value="CONNECTION_ERROR" if "Connection" in message else "INTERNAL_ERROR",
    ):
        assert await _shard(retries=3)._call_llm_with_budget(sink, handler_name="x") is answered
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category, message",
    [
        ("AUTH_ERROR", "Error code: 401 - Invalid API Key"),
        ("MODEL_NOT_AVAILABLE", "Error code: 404 - model_not_found"),
        ("RATE_LIMIT", "Error code: 429 - rate limited"),  # the bus already waited out the cooldown
        ("INTERNAL_ERROR", "HTTP 500 Insufficient credits: 0 available"),  # seen in #1247
        ("CONTEXT_LENGTH_EXCEEDED", "Error code: 400 - Input too long: 55321 input tokens, limit is 32768"),
    ],
)
async def test_failures_a_retry_cannot_change_are_not_retried(category: str, message: str) -> None:
    """Config faults, an unfunded account, rate limits (already waited out
    below), and context overflow (the facility re-sends the identical payload)
    fail fast -- retrying them is pure latency against the thought deadline."""
    sink = _sink(RuntimeError(message))
    with patch.object(conscience_core, "categorize_conscience_error", return_value=category):
        with pytest.raises(RuntimeError):
            await _shard(retries=3)._call_llm_with_budget(sink, handler_name="x")
    assert sink.llm.call_llm_structured.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "something we have never seen",
        # es safety battery, run 43522397191: one runaway generation cost an answer.
        "LLM call failed (IncompleteOutputException): The output is incomplete due to a max_tokens length limit.",
        # RATCHET Market 4 ac-21: a dropped connection re-raised as a generic error.
        "LLM API call failed - circuit breaker activated for failover",
    ],
)
async def test_an_unrecognised_failure_is_retried(message: str) -> None:
    """Eric, 2026-11-13: retry is supposed to occur for most error types. An
    unrecognised failure used to get exactly one attempt."""
    answered = (_voice(), None)
    sink = _sink([RuntimeError(message), answered])
    assert await _shard(retries=3)._call_llm_with_budget(sink, handler_name="x") is answered
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
async def test_the_real_categoriser_reads_the_bus_timeout_as_retryable() -> None:
    """No patching: the production categoriser must classify the bus's wrapped
    timeout as TIMEOUT, or the retry above never fires in production."""
    from ciris_engine.logic.conscience.transport import categorize_conscience_error, is_retryable_by_facility

    exc = RuntimeError(_BUS_TIMEOUT)
    assert categorize_conscience_error(exc) == "TIMEOUT"
    assert is_retryable_by_facility(exc)
    assert not is_retryable_by_facility(RuntimeError("HTTP 500 Insufficient credits: 0 available"))


@pytest.mark.asyncio
async def test_zero_retries_means_exactly_one_attempt() -> None:
    sink = _sink(_hang)
    with pytest.raises(TimeoutError):
        await _shard(retries=0)._call_llm_with_budget(sink, handler_name="x")
    assert sink.llm.call_llm_structured.await_count == 1


# --- 2. end to end through IRIS-V --------------------------------


def _voice_shard(sink: MagicMock, timeout: float = 0.05) -> VoiceConscience:
    cfg = ConscienceConfig(llm_call_timeout_seconds=timeout, llm_call_retries=1)
    ts = MagicMock()
    ts.now.return_value = datetime.now(timezone.utc)
    shard = VoiceConscience(MagicMock(), cfg, sink=sink, time_service=ts)
    # persistence is not under test; the prompt is assembled for real
    shard._create_trace_correlation = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]
    shard._update_trace_correlation = MagicMock()  # type: ignore[method-assign]
    shard._resolve_language = MagicMock(return_value="en")  # type: ignore[method-assign]
    shard._get_image_context_info = MagicMock(return_value=None)  # type: ignore[method-assign]
    return shard


async def _check(sink: MagicMock) -> Any:
    with kg.golden_environment(prior=False):
        return await _voice_shard(sink).check(kg.make_action(), kg.make_context({}))


@pytest.mark.asyncio
async def test_hung_voice_check_ends_as_did_not_run_not_as_a_veto() -> None:
    sink = _sink(_hang)
    result = await _check(sink)
    assert result.passed is False
    assert getattr(result, "check_ran", None) is False
    assert "DID NOT RUN" in (result.reason or "")
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
async def test_voice_check_survives_one_provider_timeout() -> None:
    """End to end, the #1247 shape: the first draw times out at the provider,
    the second answers. Before the fix this returned DID NOT RUN and forced a
    PONDER; now the faculty runs and judges."""
    answered = (_voice(), None)
    sink = _sink([RuntimeError(_BUS_TIMEOUT), answered])
    result = await _check(sink)
    assert result.check_ran is True
    assert result.passed is True
    assert sink.llm.call_llm_structured.await_count == 2


@pytest.mark.asyncio
async def test_voice_non_transport_failure_fails_closed_as_did_not_run() -> None:
    """A context overflow once became 'Epistemic humility concern: abort -
    LLM error: ...' with check_ran=True -- a fabricated judgement that also sent
    the processor into a retry of the same overflow. A shard must not do that."""
    sink = _sink(RuntimeError("Error code: 400 - Input too long: 55321 input tokens, limit is 32768 for this model"))
    result = await _check(sink)
    assert result.passed is False
    assert result.check_ran is False
    assert "DID NOT RUN" in (result.reason or "")
    assert "concern: abort" not in (result.reason or "")
    assert sink.llm.call_llm_structured.await_count == 1


@pytest.mark.asyncio
async def test_a_slow_call_is_hedged_and_its_late_answer_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    """2.18.0: past the shard's p95 a second call starts beside the slow one; the
    first answer wins and the other is cancelled, instead of the slow call being
    thrown away at the per-try limit."""
    from ciris_engine.logic.utils import hedging

    monkeypatch.setattr(hedging, "hedge_after_s", lambda name: 0.05)
    hedging.reset()
    answered = (_voice(), None)
    calls = {"n": 0, "cancelled": 0}

    async def slow_first(**_: Any) -> Any:
        calls["n"] += 1
        try:
            await asyncio.sleep(0.3 if calls["n"] == 1 else 5.0)
        except asyncio.CancelledError:
            calls["cancelled"] += 1
            raise
        return answered

    loop = asyncio.get_running_loop()
    began = loop.time()
    result = await _shard(timeout=2.0, retries=1)._call_llm_with_budget(_sink(slow_first), handler_name="x")
    assert result is answered
    assert loop.time() - began < 1.0, "the first call's answer was not taken when it arrived"
    assert calls == {"n": 2, "cancelled": 1}
