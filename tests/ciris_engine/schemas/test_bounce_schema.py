"""The bounce types that stay on the result, trace and API surface (``ciris_engine/schemas/dma/bounce.py``).

PDMA runs once and nothing re-runs it: the orchestrator's bounce was removed 2026-12-04 (Eric: "clean up all
leftovers, they are saved in git history"). The types stay because ``InitialDMAResults.bounce_summary`` and the
trace and API fields that carry it stay, always None. These are the tests of the old file that read only the schema.
"""

from ciris_engine.schemas.dma.bounce import (
    BOUNCE_FIELDS,
    BOUNCE_PARALLELISM,
    BOUNCE_PRIORITY,
    BOUNCE_THRESHOLD,
    bounce_reading,
)
from ciris_engine.schemas.dma.results import CSDMAResult, DSDMAResult, EthicalDMAResult


def _ethical(ethical: float = 0.85, plausibility: float = 0.9, domain: float = 0.9, weight: float = 0.85) -> EthicalDMAResult:
    return EthicalDMAResult(
        rationale="Stakeholders: user. ok ok",
        weight_alignment_score=weight,
        ethical_alignment_score=ethical,
        plausibility_score=plausibility,
        domain_alignment=domain,
    )


class TestBounceReading:
    def test_the_reading_is_the_lowest_of_pdmas_three_scores(self) -> None:
        assert bounce_reading("ethical_pdma", _ethical(0.85, 0.42, 0.9)) == ("plausibility_score", 0.42)
        assert bounce_reading("ethical_pdma", _ethical(0.85, 0.9, 0.31)) == ("domain_alignment", 0.31)
        assert bounce_reading("ethical_pdma", _ethical(0.2, 0.9, 0.9)) == ("ethical_alignment_score", 0.2)

    def test_tie_goes_to_ethics_first(self) -> None:
        assert bounce_reading("ethical_pdma", _ethical(0.4, 0.4, 0.4)) == ("ethical_alignment_score", 0.4)

    def test_weight_alignment_is_not_read(self) -> None:
        assert bounce_reading("ethical_pdma", _ethical(0.9, 0.9, 0.9, weight=0.05)) == ("ethical_alignment_score", 0.9)

    def test_csdma_and_dsdma_have_one_field_each(self) -> None:
        csdma = CSDMAResult(plausibility_score=0.42, flags=[], reasoning="rsn")
        dsdma = DSDMAResult(domain="general", domain_alignment=0.91, flags=[], reasoning="rsn")
        assert bounce_reading("csdma", csdma) == ("plausibility_score", 0.42)
        assert bounce_reading("dsdma", dsdma) == ("domain_alignment", 0.91)

    def test_no_result_or_an_unlisted_dma_has_no_reading(self) -> None:
        assert bounce_reading("ethical_pdma", None) is None
        assert bounce_reading("idma", object()) is None


class TestBounceConstants:
    def test_only_pdma_is_listed(self) -> None:
        assert BOUNCE_PRIORITY == ("ethical_pdma",)

    def test_thresholds_are_half(self) -> None:
        assert BOUNCE_THRESHOLD["ethical_pdma"] == 0.5
        assert BOUNCE_THRESHOLD["csdma"] == 0.5
        assert BOUNCE_THRESHOLD["dsdma"] == 0.5

    def test_fields_per_dma(self) -> None:
        assert BOUNCE_FIELDS["ethical_pdma"] == ("ethical_alignment_score", "plausibility_score", "domain_alignment")
        assert BOUNCE_FIELDS["csdma"] == ("plausibility_score",)
        assert BOUNCE_FIELDS["dsdma"] == ("domain_alignment",)

    def test_parallelism_is_three(self) -> None:
        assert BOUNCE_PARALLELISM == 3
