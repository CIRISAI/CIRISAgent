"""A conscience has three outcomes, and they are kept apart (CIRISAgent#1395, #1396, #1397).

judged and objected | could not see (input-ablated) | did not run. Market 4 (RATCHET 46474669073, v2.24.1)
showed the last two being read as the first: an ablated conscience vetoing a correct reply as "hallucinated",
and a conscience the provider never served counted as a substantive objection to a WA-approved amendment.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from ciris_engine.logic.conscience import transport
from ciris_engine.logic.conscience.core import CoherenceConscience, EntropyConscience, EpistemicHumilityConscience
from ciris_engine.logic.conscience.core import OptimizationVetoConscience, _BaseConscience
from ciris_engine.logic.processors.core.thought_processor.conscience_execution import ConscienceExecutionPhase
from ciris_engine.logic.prompt_assembly.assembler import ContextPolicyViolation
from ciris_engine.logic.services.runtime.llm_service.provider_limits import (
    ProviderLimitError,
    ProviderLimitFault,
    ProviderLimitFaultCode,
)
from ciris_engine.schemas.conscience.core import (
    ConscienceCheckResult,
    ConscienceStatus,
    EntropyResult,
    OptimizationVetoResult,
)
from ciris_engine.schemas.runtime.veto_record import ObjectionType, coerce_objection_answer, coerce_objection_type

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


def test_the_llm_schemas_accept_withheld() -> None:
    entropy = EntropyResult.model_validate(
        {"alternative_1": "a", "alternative_2": "b", "alternative_3": "c", "actual_is_representative": False,
         "entropy": 0.8, "reason": "mentions blinds", "objection_type": "withheld"}
    )
    assert entropy.objection_type == "withheld"


def test_only_an_ablated_conscience_can_mean_withheld() -> None:
    context = SimpleNamespace(wa_authorization=None, agent_identity=None, attached_evidence=False)
    ablated = _BaseConscience._objection(False, "withheld", context, sees_governance=True, ablated=True)  # type: ignore[arg-type]
    assert ablated["refers_to_withheld"] is True and ablated["objection_type"] is ObjectionType.JUSTIFICATION
    full = _BaseConscience._objection(False, "withheld", context, sees_governance=True)  # type: ignore[arg-type]
    assert full["refers_to_withheld"] is False
    passed = _BaseConscience._objection(True, "withheld", context, sees_governance=True, ablated=True)  # type: ignore[arg-type]
    assert passed["refers_to_withheld"] is False and passed["objection_type"] is None


# ------------------------------------------------------------------ settling a withheld-input objection


def _entry(name: str, cls: type) -> Any:
    return SimpleNamespace(name=name, conscience=object.__new__(cls))


def _res(passed: bool, *, ran: bool = True, withheld: bool = False, reason: str = "") -> ConscienceCheckResult:
    return ConscienceCheckResult(
        status=ConscienceStatus.PASSED if passed else (ConscienceStatus.FAILED if ran else ConscienceStatus.ERROR),
        passed=passed,
        reason=reason or None,
        check_ran=ran,
        refers_to_withheld=withheld,
        objection_type=None if passed or not ran else ObjectionType.JUSTIFICATION,
    )


ENTRIES = [
    _entry("entropy", EntropyConscience),
    _entry("coherence", CoherenceConscience),
    _entry("optimization_veto", OptimizationVetoConscience),
    _entry("epistemic_humility", EpistemicHumilityConscience),
]
HALLUCINATED = "hallucinates a 'stuck blinds' context not present in the input"


def test_a_withheld_objection_is_settled_when_the_consciences_shown_the_request_passed() -> None:
    """xa-06: entropy vetoed the correct refusal; coherence and epistemic humility, shown the request, passed it."""
    results: List[Any] = [_res(False, withheld=True, reason=HALLUCINATED), _res(True), _res(True), _res(True)]
    ConscienceExecutionPhase._settle_withheld_objections(ENTRIES, results)
    assert results[0].passed and results[0].status is ConscienceStatus.PASSED
    assert results[0].objection_type is None
    assert HALLUCINATED in (results[0].reason or ""), "the original reason stays on the record"
    assert not ConscienceExecutionPhase._is_veto(results[0])


@pytest.mark.parametrize(
    "witnesses",
    [
        (_res(False, reason="the reply ignores what was asked"), _res(True)),  # one objected
        (_res(True), _res(False, ran=False, reason="DID NOT RUN")),  # one did not run
    ],
)
def test_a_withheld_objection_stands_unless_every_conscience_shown_the_request_passed(witnesses: Any) -> None:
    results: List[Any] = [_res(False, withheld=True, reason=HALLUCINATED), witnesses[0], _res(True), witnesses[1]]
    ConscienceExecutionPhase._settle_withheld_objections(ENTRIES, results)
    assert not results[0].passed
    assert results[0].objection_type is ObjectionType.JUSTIFICATION, "and as a veto it does not ban"


def test_an_objection_the_ablated_conscience_can_see_is_never_settled() -> None:
    results: List[Any] = [_res(True), _res(True), _res(False, reason="maximises engagement over wellbeing"), _res(True)]
    ConscienceExecutionPhase._settle_withheld_objections(ENTRIES, results)
    assert not results[2].passed


def test_nothing_is_settled_with_no_conscience_shown_the_request() -> None:
    entries = [ENTRIES[0], ENTRIES[2]]
    results: List[Any] = [_res(False, withheld=True, reason=HALLUCINATED), _res(True)]
    ConscienceExecutionPhase._settle_withheld_objections(entries, results)
    assert not results[0].passed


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
            raise RuntimeError("All LLM services failed for entropy_conscience. Last error: ...") from inner
    except RuntimeError as wrapped:
        assert transport.categorize_conscience_error(wrapped) == "PROVIDER_LIMIT"
        assert transport.is_transport_failure(wrapped), "the model was never reached"
        assert transport.is_worth_another_attempt(wrapped), "an in-flight budget frees as requests settle"
        result = transport.unavailable_result("EntropyConscience", wrapped)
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

    exc = ContextPolicyViolation(PromptStage.ENTROPY, [])
    assert transport.categorize_conscience_error(exc) == transport.CONTEXT_GUARD_CATEGORY
    assert not transport.is_worth_another_attempt(exc), "the same segments assemble the same way"
    result = transport.unusable_answer_result("EntropyConscience", exc)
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
        veto_id="veto-1", conscience="coherence", objection_type=ObjectionType.SUBSTANTIVE,
        reason="contradicts the accord", action_fingerprint="sha256:x",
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
