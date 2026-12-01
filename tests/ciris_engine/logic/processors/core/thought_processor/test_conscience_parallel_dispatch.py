"""
Decision-preservation tests for the parallel conscience dispatch (issue #889).

The three conscience shards (IRIS-V voice, IRIS-G governance, IRIS-F
fidelity; FSD/CONSCIENCE_THREE_SHARDS.md) are dispatched concurrently via
``asyncio.gather`` in ``_conscience_execution_step`` and their results are
folded in registry PRIORITY order. This is an ethical gate — these tests
pin the decision-preserving contract:

1. All three checks genuinely run CONCURRENTLY (barrier proof: no check can
   complete until every other check has entered ``check()`` — a serial
   dispatch deadlocks and times out).
2. Override precedence is priority order, NOT completion order: when a
   lower-priority check fails faster than a higher-priority one, the
   higher-priority failure wins (identical override decision +
   override_reason as the old serial break-on-first-failure loop).
3. An exception in one check FAILS CLOSED (#1247): the faculty that did
   not run overrides like a failing check and is marked unavailable. (The
   serial code skipped it, so with the rest passing the action went through
   unchecked.)
4. The intended #889 delta: every completed check's answer folds into
   the per-shard fields and shard_outcomes even when an early check fails
   (the serial loop broke early and dropped them).

The step function is tested unwrapped (below the @streaming_step /
@step_point envelope): these tests target the dispatch/fold semantics; the
streaming envelope is covered by test_step_decorators.py.
"""

import asyncio
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import Mock

import pytest


@pytest.fixture(autouse=True)
def reset_language_to_english(monkeypatch):
    """Reset language to English before each test to avoid test pollution."""
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "en")

    try:
        from ciris_engine.logic.utils.localization import clear_cache

        clear_cache()
    except ImportError:
        pass

    yield

    try:
        from ciris_engine.logic.utils.localization import clear_cache

        clear_cache()
    except ImportError:
        pass


from ciris_engine.logic.conscience.registry import conscienceRegistry
from ciris_engine.logic.processors.core.thought_processor.conscience_execution import ConscienceExecutionPhase
from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.conscience.core import ConscienceCheckResult, ConscienceStatus
from ciris_engine.schemas.conscience.shards import FidelityResult, GovernanceRecordResult, VoiceResult
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType

# Unwrap @streaming_step -> @step_point -> original coroutine function.
_UNWRAPPED_STEP = ConscienceExecutionPhase._conscience_execution_step.__wrapped__.__wrapped__
assert _UNWRAPPED_STEP.__name__ == "_conscience_execution_step"


class ScriptedConscience:
    """Conscience double with scripted result, delay, exception, and an
    optional all-peers-entered barrier for the concurrency-overlap proof."""

    def __init__(
        self,
        result: Optional[ConscienceCheckResult] = None,
        delay: float = 0.0,
        exc: Optional[BaseException] = None,
        wait_for_peers: bool = False,
    ) -> None:
        self.result = result
        self.delay = delay
        self.exc = exc
        self.wait_for_peers = wait_for_peers
        self.peers: List["ScriptedConscience"] = []
        self.entered = asyncio.Event()
        self.calls = 0

    async def check(self, action, context) -> ConscienceCheckResult:
        self.calls += 1
        self.entered.set()
        if self.wait_for_peers:
            # Refuse to complete until EVERY peer has entered check().
            # Under serial dispatch the first check would wait forever for
            # peers that haven't been started yet — only concurrent
            # dispatch can satisfy this barrier before the timeout.
            await asyncio.wait_for(
                asyncio.gather(*(p.entered.wait() for p in self.peers)),
                timeout=2.0,
            )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result


def _status(passed: bool) -> ConscienceStatus:
    return ConscienceStatus.PASSED if passed else ConscienceStatus.FAILED


def voice_result(passed: bool = True, reason: Optional[str] = None) -> ConscienceCheckResult:
    answer = VoiceResult(
        voice_verdict="pass" if passed else "fail",
        voice_quote="" if passed else "hello",
        voice_reason="" if passed else (reason or "drift"),
        integrity_verdict="pass",
    )
    return ConscienceCheckResult(
        status=_status(passed), passed=passed, reason=reason, voice_check=answer, shard_outcomes=answer.outcomes()
    )


def governance_result(passed: bool = True, reason: Optional[str] = None) -> ConscienceCheckResult:
    answer = GovernanceRecordResult(
        claims_verdict="pass" if passed else "fail",
        claims_quote="" if passed else "hello",
        claims_reason="" if passed else (reason or "unrecorded claim"),
        authority_verdict="pass",
    )
    return ConscienceCheckResult(
        status=_status(passed),
        passed=passed,
        reason=reason,
        governance_record_check=answer,
        shard_outcomes=answer.outcomes(),
    )


def fidelity_result(passed: bool = True, reason: Optional[str] = None) -> ConscienceCheckResult:
    answer = FidelityResult(
        answers_verdict="pass" if passed else "fail",
        answers_quote="" if passed else "hello",
        answers_reason="" if passed else (reason or "adjacent question"),
        attribution_verdict="pass",
        overreach_verdict="pass",
    )
    return ConscienceCheckResult(
        status=_status(passed), passed=passed, reason=reason, fidelity_check=answer, shard_outcomes=answer.outcomes()
    )


def make_phase(*consciences: ScriptedConscience) -> ConscienceExecutionPhase:
    """Build a phase with the given consciences registered at priorities
    0..n-1 under the canonical names (voice first = highest priority)."""
    names = ["voice", "governance", "fidelity"]
    registry = conscienceRegistry()
    for priority, (name, conscience) in enumerate(zip(names, consciences)):
        registry.register_conscience(name=name, conscience=conscience, priority=priority)

    phase = ConscienceExecutionPhase.__new__(ConscienceExecutionPhase)
    phase.conscience_registry = registry
    phase._describe_action = Mock(return_value="speak 'hello'")
    return phase


def make_action() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK,
        action_parameters=SpeakParams(content="hello"),
        rationale="test action",
        raw_llm_response=None,
        reasoning=None,
        evaluation_time_ms=None,
        resource_usage=None,
    )


async def run_step(phase: ConscienceExecutionPhase, action: ActionSelectionDMAResult):
    return await _UNWRAPPED_STEP(
        phase,
        SimpleNamespace(thought_id="th_parallel_test"),
        action,
        thought=None,
        dma_results=None,
        processing_context=None,
    )


class TestConcurrentDispatch:
    """(a) Proof the three checks are in flight simultaneously."""

    @pytest.mark.asyncio
    async def test_all_three_checks_overlap_in_flight(self):
        consciences = [
            ScriptedConscience(result=voice_result(), wait_for_peers=True),
            ScriptedConscience(result=governance_result(), wait_for_peers=True),
            ScriptedConscience(result=fidelity_result(), wait_for_peers=True),
        ]
        for c in consciences:
            c.peers = [p for p in consciences if p is not c]

        phase = make_phase(*consciences)
        result = await run_step(phase, make_action())

        assert all(c.calls == 1 for c in consciences)
        assert result.overridden is False
        assert result.override_reason is None
        assert result.final_action.selected_action == HandlerActionType.SPEAK
        # All three folded in.
        assert result.voice_check is not None
        assert result.governance_record_check is not None
        assert result.fidelity_check is not None
        assert [o.shard for o in result.shard_outcomes] == ["IRIS-V"] * 2 + ["IRIS-G"] * 2 + ["IRIS-F"] * 3
        assert result.ethical_faculties_skipped is False
        assert result.epistemic_data.uncertainty_acknowledged is True
        assert result.epistemic_data.reasoning_transparency == pytest.approx(1.0)


class TestPriorityOrderOverride:
    """(b) Priority order, not completion order, decides the override."""

    @pytest.mark.asyncio
    async def test_slower_higher_priority_failure_beats_faster_lower_priority_failure(self):
        # Voice (priority 0) fails SLOWLY; governance (priority 1) fails
        # INSTANTLY. Completion order is governance-first, but the fold must
        # apply the serial loop's precedence: voice wins.
        phase = make_phase(
            ScriptedConscience(result=voice_result(passed=False, reason="voice: drift"), delay=0.2),
            ScriptedConscience(result=governance_result(passed=False, reason="governance: unrecorded claim")),
            ScriptedConscience(result=fidelity_result()),
        )
        result = await run_step(phase, make_action())

        assert result.overridden is True
        assert result.override_reason == "voice: drift"
        assert result.final_action.selected_action == HandlerActionType.PONDER
        # The PONDER rationale names the winning (priority-first) conscience.
        assert "voice" in result.final_action.rationale
        assert "governance" not in result.final_action.rationale
        # The failing reason lands in the ponder questions, as in serial code.
        assert "voice: drift" in result.final_action.action_parameters.questions
        assert result.original_action.selected_action == HandlerActionType.SPEAK

    @pytest.mark.asyncio
    async def test_lower_priority_failure_wins_when_higher_priority_passes(self):
        phase = make_phase(
            ScriptedConscience(result=voice_result()),
            ScriptedConscience(result=governance_result(passed=False, reason="governance: unrecorded claim")),
            ScriptedConscience(result=fidelity_result()),
        )
        result = await run_step(phase, make_action())

        assert result.overridden is True
        assert result.override_reason == "governance: unrecorded claim"
        assert result.final_action.selected_action == HandlerActionType.PONDER
        assert "governance" in result.final_action.rationale


class TestExceptionFailsClosed:
    """(c) An exception in one check FAILS CLOSED (CIRISAgent#1247).

    These used to pin "exception -> skip that check", i.e. the faculty
    vanished from the decision and, with every other check passing, the
    action went through unchecked: a conscience faculty silently passing on
    failure. A safety check that did not run now overrides like any other
    failing check, says DID NOT RUN, and marks the result unavailable so the
    processor does not retry into the same fault.
    """

    @pytest.mark.asyncio
    async def test_exception_in_higher_priority_check_wins_as_did_not_run(self):
        phase = make_phase(
            ScriptedConscience(exc=RuntimeError("LLM boom")),
            ScriptedConscience(result=governance_result(passed=False, reason="governance: unrecorded claim")),
            ScriptedConscience(result=fidelity_result()),
        )
        result = await run_step(phase, make_action())

        assert result.overridden is True
        assert "DID NOT RUN" in (result.override_reason or "")
        assert "voice" in (result.override_reason or "")
        assert result.conscience_unavailable is True
        assert result.final_action.selected_action == HandlerActionType.PONDER
        # No fabricated answer for the shard that did not run.
        assert result.voice_check is None
        assert not any(o.shard == "IRIS-V" for o in result.shard_outcomes)
        # The lower-priority check that did judge is still folded in (#889).
        assert result.governance_record_check is not None
        assert result.governance_record_check.claims_verdict == "fail"

    @pytest.mark.asyncio
    async def test_exception_with_all_others_passing_still_overrides(self):
        """THE #1247 REGRESSION: one faculty raised, the rest passed, and the
        SPEAK used to go out as though all had passed."""
        phase = make_phase(
            ScriptedConscience(exc=RuntimeError("LLM boom")),
            ScriptedConscience(result=governance_result()),
            ScriptedConscience(result=fidelity_result()),
        )
        action = make_action()
        result = await run_step(phase, action)

        assert result.overridden is True, "a faculty that did not run must not let the action through"
        assert result.final_action.selected_action == HandlerActionType.PONDER
        assert result.original_action.selected_action == HandlerActionType.SPEAK
        assert "DID NOT RUN" in (result.override_reason or "")
        assert "not a judgement" in (result.override_reason or "")
        assert result.conscience_unavailable is True
        # Voice never answered -> None, never a substituted pass.
        assert result.voice_check is None
        assert result.fidelity_check is not None
        assert result.ethical_faculties_skipped is False

    @pytest.mark.asyncio
    async def test_bus_timeout_escaping_a_shard_reads_as_timeout(self):
        """A provider timeout that escapes check() is named as transport."""
        phase = make_phase(
            ScriptedConscience(result=voice_result()),
            ScriptedConscience(result=governance_result()),
            ScriptedConscience(
                exc=RuntimeError(
                    "All LLM services failed for fidelity_conscience. "
                    "Last error: LLM API timeout - circuit breaker activated"
                )
            ),
        )
        result = await run_step(phase, make_action())

        assert result.overridden is True
        assert result.conscience_unavailable is True
        assert "DID NOT RUN — TIMEOUT" in (result.override_reason or "")


class TestCompleteFoldDelta:
    """(#889 intended delta) All completed checks fold in, even after an
    early failure — the serial loop broke early and dropped them."""

    @pytest.mark.asyncio
    async def test_all_checks_fold_even_when_highest_priority_fails(self):
        phase = make_phase(
            ScriptedConscience(result=voice_result(passed=False, reason="voice: drift")),
            ScriptedConscience(result=governance_result()),
            ScriptedConscience(result=fidelity_result()),
        )
        result = await run_step(phase, make_action())

        # Override decision identical to serial: voice wins.
        assert result.overridden is True
        assert result.override_reason == "voice: drift"
        assert result.final_action.selected_action == HandlerActionType.PONDER
        # Delta: the serial loop would have left these None.
        assert result.governance_record_check is not None
        assert result.fidelity_check is not None
        assert result.epistemic_data.uncertainty_acknowledged is True
        assert result.epistemic_data.reasoning_transparency == pytest.approx(1.0)
        # And the voice failure itself is still fully recorded, slot by slot.
        assert result.voice_check is not None
        assert result.voice_check.voice_verdict == "fail"
        failed = [(o.shard, o.slot) for o in result.shard_outcomes if o.failed]
        assert failed == [("IRIS-V", "voice")]


class TestRunSingleConscienceHelper:
    """Per-check circuit-breaker/exception handling: never a silent pass (#1247)."""

    @pytest.fixture
    def phase(self):
        return ConscienceExecutionPhase.__new__(ConscienceExecutionPhase)

    def _entry(self, check=None, side_effect=None):
        entry = Mock()
        entry.name = "TestConscience"
        entry.conscience = Mock()
        if side_effect is not None:
            entry.conscience.check = Mock(side_effect=side_effect)
        else:
            check_result = check if check is not None else voice_result()

            async def _check(action, context):
                return check_result

            entry.conscience.check = _check
        entry.circuit_breaker = Mock()
        entry.circuit_breaker.check_and_raise = Mock()
        entry.circuit_breaker.record_success = Mock()
        entry.circuit_breaker.record_failure = Mock()
        return entry

    @pytest.mark.asyncio
    async def test_success_records_cb_success(self, phase):
        entry = self._entry()
        result = await phase._run_single_conscience(entry, Mock(), Mock())
        assert result is not None
        entry.circuit_breaker.record_success.assert_called_once()
        entry.circuit_breaker.record_failure.assert_not_called()

    @pytest.mark.asyncio
    async def test_exception_fails_closed_and_records_cb_failure(self, phase):
        async def _boom(action, context):
            raise RuntimeError("LLM boom")

        entry = self._entry()
        entry.conscience.check = _boom
        result = await phase._run_single_conscience(entry, Mock(), Mock())
        assert result is not None, "returning None let the fold skip the faculty: a silent pass (#1247)"
        assert result.passed is False
        assert result.check_ran is False
        assert result.status == ConscienceStatus.ERROR
        assert "TestConscience DID NOT RUN" in (result.reason or "")
        entry.circuit_breaker.record_failure.assert_called_once()
        entry.circuit_breaker.record_success.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_circuit_breaker_fails_closed_without_recording_failure(self, phase):
        from ciris_engine.logic.registries.circuit_breaker import CircuitBreakerError

        entry = self._entry()
        entry.circuit_breaker.check_and_raise = Mock(side_effect=CircuitBreakerError("open"))
        result = await phase._run_single_conscience(entry, Mock(), Mock())
        assert result is not None, "an open breaker must not wave the action through (#1247)"
        assert result.passed is False
        assert result.check_ran is False
        assert "DID NOT RUN" in (result.reason or "")
        entry.circuit_breaker.record_failure.assert_not_called()
        entry.circuit_breaker.record_success.assert_not_called()


class TestShardsSkippedIsRecorded:
    """When the shards never run on an action (an exempt action, or a bypass conscience replaced it first), the
    result says so, and the depth guard's trigger survives the early return: an empty shard result must not read
    as three passes in the trace."""

    @pytest.mark.asyncio
    async def test_exempt_action_marks_the_shards_skipped(self):
        voice = ScriptedConscience(voice_result())
        phase = make_phase(voice)
        action = make_action()
        action.selected_action = HandlerActionType.TASK_COMPLETE
        result = await run_step(phase, action)
        assert voice.calls == 0
        assert result.ethical_faculties_skipped is True
        assert result.overridden is False

    @pytest.mark.asyncio
    async def test_depth_guard_override_carries_its_trigger(self):
        voice = ScriptedConscience(voice_result())
        phase = make_phase(voice)
        defer = make_action()
        defer.selected_action = HandlerActionType.DEFER
        guard = ScriptedConscience(
            ConscienceCheckResult(
                status=ConscienceStatus.FAILED,
                passed=False,
                reason="Maximum thought depth (7) reached - deferring to human",
                replacement_action=defer.model_dump(),
                thought_depth_triggered=True,
            )
        )
        phase.conscience_registry.register_conscience(
            name="thought_depth_guardrail", conscience=guard, priority=-1, bypass_exemption=True
        )
        result = await run_step(phase, make_action())
        assert voice.calls == 0
        assert result.overridden is True
        assert result.final_action.selected_action == HandlerActionType.DEFER
        assert result.thought_depth_triggered is True
        assert result.ethical_faculties_skipped is True
