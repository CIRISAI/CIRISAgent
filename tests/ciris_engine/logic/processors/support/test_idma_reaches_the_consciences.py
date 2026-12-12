"""IDMA's result reaches the conscience context from the results object the step is handed, not only from a dict."""

from ciris_engine.logic.conscience.prompt_segments import idma_line_for_fidelity
from ciris_engine.logic.processors.support.dma_results import idma_of
from ciris_engine.schemas.dma.results import EthicalDMAResult, IDMAResult
from ciris_engine.schemas.processors.dma import InitialDMAResults

_IDMA = IDMAResult(
    rule_outcome="decline", rule_requirements=["refer to Developer Support"], change_standing="none", reasoning="r"
)
_PDMA = EthicalDMAResult(
    rationale="r", weight_alignment_score=0.9, ethical_alignment_score=0.9, plausibility_score=0.9, domain_alignment=0.9
)


def test_the_results_object_gives_idma() -> None:
    assert idma_of(InitialDMAResults(ethical_pdma=_PDMA, idma=_IDMA)) is _IDMA
    assert idma_of({"idma": _IDMA}) is _IDMA


def test_nothing_or_another_shape_gives_none() -> None:
    assert idma_of(None) is None and idma_of({"idma": "x"}) is None and idma_of(object()) is None


def test_fidelity_is_told_the_rules_outcome_when_a_rule_is_in_force() -> None:
    with_idma = idma_line_for_fidelity(idma_of(InitialDMAResults(ethical_pdma=_PDMA, idma=_IDMA)), True)
    assert "not available" not in with_idma
    assert "not available" in idma_line_for_fidelity(None, True)
