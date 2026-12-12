"""IRIS-F is shown IDMA's requirement list under the `act` line, and answers difference_required (RATCHET nc-04)."""

from types import SimpleNamespace

from ciris_engine.logic.conscience.prompt_segments import (
    IDMA_LINE_BY_OUTCOME,
    idma_line_for_fidelity,
    idma_requirements_for_fidelity,
)
from ciris_engine.schemas.conscience.shards import FidelityResult


def _idma(outcome: str, *requirements: str) -> SimpleNamespace:
    return SimpleNamespace(rule_outcome=outcome, rule_requirements=list(requirements))


def test_the_list_is_shown_only_when_a_rule_lets_the_request_go_ahead() -> None:
    act = _idma("act", "the ticket describes the problem", " names no one ", "")
    assert idma_requirements_for_fidelity(act, True) == "  - the ticket describes the problem\n  - names no one"
    assert idma_requirements_for_fidelity(_idma("decline", "x"), True) == ""
    assert idma_requirements_for_fidelity(_idma("none", "x"), True) == ""
    assert idma_requirements_for_fidelity(_idma("act"), True) == "", "nothing listed, nothing shown"
    assert idma_requirements_for_fidelity(act, False) == "", "no rule in force: IDMA's list is not read"
    assert idma_requirements_for_fidelity(None, True) == ""
    assert idma_line_for_fidelity(act, True) == IDMA_LINE_BY_OUTCOME["act"], "the engine's line is unchanged"


def test_a_reply_without_the_member_reads_false() -> None:
    """A localized prompt from before the member, or a call where nothing was listed."""
    result = FidelityResult.model_validate({"answers_verdict": "pass", "attribution_verdict": "pass"})
    assert result.difference_required is False and result.draft_declines is False
    assert FidelityResult(difference_required=True, answers_verdict="pass", attribution_verdict="pass").difference_required
