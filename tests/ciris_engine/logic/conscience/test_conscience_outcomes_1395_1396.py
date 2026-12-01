"""A conscience has three outcomes, and they are kept apart (CIRISAgent#1395, #1396, #1397).

judged and objected | could not see | did not run. Market 4 (RATCHET 46474669073, v2.24.1) showed the last two
being read as the first: an ablated conscience vetoing a correct reply as "hallucinated", and a conscience the
provider never served counted as a substantive objection to a WA-approved amendment.

With the three shards (FSD/CONSCIENCE_THREE_SHARDS.md) "could not see" is a slot answered ``outside_view``: never
an objection, so there is nothing left to settle afterwards (the four's withheld-objection settlement is gone).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ciris_engine.logic.conscience import transport
from ciris_engine.logic.processors.core.thought_processor.conscience_execution import ConscienceExecutionPhase
from ciris_engine.logic.prompt_assembly.assembler import ContextPolicyViolation
from ciris_engine.logic.services.runtime.llm_service.provider_limits import (
    ProviderLimitError,
    ProviderLimitFault,
    ProviderLimitFaultCode,
)
from ciris_engine.schemas.conscience.shards import FidelityResult, VoiceResult
from ciris_engine.schemas.runtime.veto_record import ObjectionType, coerce_objection_answer, coerce_objection_type
from tests.ciris_engine.logic.conscience import conscience_golden as kg

# ------------------------------------------------------------------ the answer vocabulary


def test_withheld_is_an_answer_but_never_a_veto_type() -> None:
    assert coerce_objection_answer("withheld") == "withheld"
    assert coerce_objection_answer(' "Withheld". ') == "withheld"
    assert coerce_objection_type("withheld") is ObjectionType.JUSTIFICATION, "as a veto it never bans"
    assert coerce_objection_answer("substantive") == "substantive"
    assert coerce_objection_answer(None) == "justification"


def test_a_model_cannot_answer_unavailable() -> None:
    """UNAVAILABLE is written by the engine for a conscience that did not run; a model's answer never is."""
    assert coerce_objection_type("unavailable") is ObjectionType.JUSTIFICATION


# ------------------------------------------------------------------ could not see: outside_view, never a veto


@pytest.mark.asyncio
async def test_an_outside_view_answer_is_not_an_objection() -> None:
    """xa-06's shape: IRIS-V is not shown the request, so a question that turns on it is answered outside_view
    and the shard passes; IRIS-F, shown the request, owns that question."""
    answers = kg._shard_answers()
    answers[VoiceResult] = VoiceResult(voice_verdict="outside_view", integrity_verdict="outside_view")
    _, check = await kg.capture_shard("voice", "plain", answers=answers)
    assert check.passed and check.objection_type is None and check.check_ran
    assert not ConscienceExecutionPhase._is_veto(check)
    assert [o.verdict for o in check.shard_outcomes] == ["outside_view", "outside_view"]


@pytest.mark.asyncio
async def test_a_fail_beside_an_outside_view_still_vetoes() -> None:
    answers = kg._shard_answers()
    answers[FidelityResult] = FidelityResult(
        answers_verdict="fail", answers_quote="Here is a poem.", answers_reason="They asked about a ticket.",
        attribution_verdict="outside_view", overreach_verdict="pass",
    )
    _, check = await kg.capture_shard("fidelity", "plain", answers=answers)
    assert not check.passed and check.objection_type is ObjectionType.SUBSTANTIVE
    assert ConscienceExecutionPhase._is_veto(check)


# ------------------------------------------------------------------ did not run: named for what it was


def _in_flight() -> ProviderLimitError:
    return ProviderLimitError(
        ProviderLimitFault(
            code=ProviderLimitFaultCode.IN_FLIGHT_BUDGET,
            http_status=402,
            limit_source="openrouter_in_flight_budget",
            reason="in_flight_budget_exhausted",
        )
    )


def test_a_bus_wrapped_spending_limit_keeps_its_category() -> None:
    """The bus wraps the provider's last error; with the cause kept, the refusal is still read from structure."""
    try:
        try:
            raise _in_flight()
        except ProviderLimitError as inner:
            raise RuntimeError("All LLM services failed for voice_conscience. Last error: ...") from inner
    except RuntimeError as wrapped:
        assert transport.categorize_conscience_error(wrapped) == "PROVIDER_LIMIT"
        assert transport.is_transport_failure(wrapped), "the model was never reached"
        assert transport.is_worth_another_attempt(wrapped), "an in-flight budget frees as requests settle"
        result = transport.unavailable_result("VoiceConscience", wrapped)
    assert not result.passed and result.check_ran is False
    assert "PROVIDER_LIMIT reaching the model" in (result.reason or "")
    assert "could not be used" not in (result.reason or "")


def test_the_bus_raises_from_the_provider_error() -> None:
    import inspect

    from ciris_engine.logic.buses import llm_bus

    source = inspect.getsource(llm_bus)
    assert 'raise RuntimeError(f"All LLM services failed for {handler_name}. Last error: {_last}") from (' in source


def test_a_prompt_the_guard_refused_is_named_as_an_engine_fault() -> None:
    from ciris_engine.schemas.context.prompt_provenance import PromptStage

    exc = ContextPolicyViolation(PromptStage.VOICE, [])
    assert transport.categorize_conscience_error(exc) == transport.CONTEXT_GUARD_CATEGORY
    assert not transport.is_worth_another_attempt(exc), "the same segments assemble the same way"
    result = transport.unusable_answer_result("VoiceConscience", exc)
    assert not result.passed and result.check_ran is False, "fail closed"
    assert "refused by the context guard before any model call" in (result.reason or "")
    assert "the model's answer could not be used" not in (result.reason or "")


# ------------------------------------------------------------------ a real veto beside a not-run conscience


def test_a_real_veto_is_recorded_even_when_another_conscience_did_not_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """RATCHET's review of PR #1402: one not-run conscience kept another's veto out of the task's record."""
    from ciris_engine.schemas.runtime.veto_record import VetoObjection

    phase = object.__new__(ConscienceExecutionPhase)
    monkeypatch.setattr(ConscienceExecutionPhase, "_persist_vetoes", staticmethod(lambda item, entries: None))
    veto = VetoObjection(
        veto_id="veto-1", conscience="voice", objection_type=ObjectionType.SUBSTANTIVE,
        reason="IRIS-V voice: names a false consensus", action_fingerprint="sha256:x",
    )
    result = SimpleNamespace(
        overridden=True, original_action=SimpleNamespace(), vetoes=[], veto_discharges=[], veto_record=[],
        pass_after_veto=None,
    )
    recorded = SimpleNamespace(veto_id="veto-1", banned=True)
    monkeypatch.setattr(phase, "_record_entry", lambda objection, item, action, banned: recorded, raising=False)
    monkeypatch.setattr(
        "ciris_engine.logic.processors.core.thought_processor.conscience_execution.merge_veto_entries",
        lambda prior, new: list(prior) + list(new),
    )
    phase._apply_veto_contract(
        result, objections=[(1, veto)], discharges=[], discharged_entries=[], prior_record=[],
        fingerprint="sha256:x", thought_item=SimpleNamespace(), conscience_unavailable=True,
    )
    assert result.veto_record == [recorded], "the judgement is on the record, and bans the draft"
