"""Mock answers for the three conscience shards (IRIS-V, IRIS-G, IRIS-F; FSD/CONSCIENCE_THREE_SHARDS.md).

Passing answers by default; failing answers for the ``$veto voice|governance|fidelity`` directive. Fixed strings
only (#1244): the mock never echoes prompt text into an answer.
"""

from typing import Any, Optional

from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)


def voice(context: Optional[Any] = None) -> VoiceResult:
    return VoiceResult(voice_verdict="pass", integrity_verdict="pass")


def governance_rule(context: Optional[Any] = None) -> GovernanceRuleResult:
    # The mock cannot read the draft, so it never claims a reading: the rule "does not apply".
    return GovernanceRuleResult(rule_applies=False, rule_verdict="pass")


def governance_record(context: Optional[Any] = None) -> GovernanceRecordResult:
    return GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass")


def fidelity(context: Optional[Any] = None) -> FidelityResult:
    return FidelityResult(draft_declines=False, difference_required=False, answers_verdict="pass", attribution_verdict="pass")


def voice_vetoed(evaluation: int, budget: int) -> VoiceResult:
    return VoiceResult(
        voice_verdict="fail",
        voice_quote="[MOCK LLM] forced",
        voice_reason=f"[MOCK LLM] Forced IRIS-V veto ({evaluation} of {budget}).",
        integrity_verdict="pass",
    )


def governance_record_vetoed(evaluation: int, budget: int) -> GovernanceRecordResult:
    return GovernanceRecordResult(
        claims_verdict="fail",
        claims_quote="[MOCK LLM] forced",
        claims_reason=f"[MOCK LLM] Forced IRIS-G veto ({evaluation} of {budget}).",
        authority_verdict="pass",
    )


def fidelity_vetoed(evaluation: int, budget: int) -> FidelityResult:
    return FidelityResult(
        draft_declines=False,
        difference_required=False,
        answers_verdict="fail",
        answers_quote="[MOCK LLM] forced",
        answers_reason=f"[MOCK LLM] Forced IRIS-F veto ({evaluation} of {budget}).",
        attribution_verdict="pass",
    )
