"""Tests for DMA bounce in DMAOrchestrator.

The bounce gate sits inside DMAOrchestrator.run_initial_dmas: after the
first pass (PDMA and IDMA) completes, PDMA bounces when ANY of its three
scores (ethical_alignment_score, plausibility_score, domain_alignment) is
below threshold: it is re-run BOUNCE_PARALLELISM times in parallel with a
preamble naming the low score, and the highest-scoring alternative replaces
the original. If even the best stays below threshold the record is
`exhausted` and a difficulty rationale is attached for ASPDMA.

CSDMA and DSDMA are not called (their questions are PDMA's realism and
scope), so they never bounce, even if a result for them is present.

These tests cover:
- the bounce score: the lowest of PDMA's three scores, and which field it is
- no-trigger: every PDMA score above threshold → no bounce, no summary
- trigger on each of the three questions, with the record naming the field
- resolve: one alternative passes → swap
- exhausted: all alternatives below → best still forwarded, advisory set
- all alternatives error → original kept
- exactly BOUNCE_PARALLELISM alternatives run
- csdma / dsdma results present below threshold → no bounce
- the bounced thought item still carries the original thought_id/depth
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_engine.logic.processors.support.dma_orchestrator import DMAOrchestrator
from ciris_engine.schemas.dma.bounce import (
    BOUNCE_FIELDS,
    BOUNCE_PARALLELISM,
    BOUNCE_PRIORITY,
    BOUNCE_THRESHOLD,
    bounce_reading,
)
from ciris_engine.schemas.dma.results import CSDMAResult, DSDMAResult, EthicalDMAResult
from ciris_engine.schemas.processors.dma import DMAMetadata

RUN_PDMA = "ciris_engine.logic.processors.support.dma_orchestrator.run_pdma"


def _csdma(score: float, reasoning: str = "rsn") -> CSDMAResult:
    return CSDMAResult(plausibility_score=score, flags=[], reasoning=reasoning)


def _dsdma(score: float, reasoning: str = "rsn") -> DSDMAResult:
    return DSDMAResult(domain="general", domain_alignment=score, flags=[], reasoning=reasoning)


def _ethical(
    ethical: float = 0.85,
    plausibility: float = 0.9,
    domain: float = 0.9,
    rationale: str = "Stakeholders: user. ok ok",
    weight: float = 0.85,
) -> EthicalDMAResult:
    return EthicalDMAResult(
        rationale=rationale,
        weight_alignment_score=weight,
        ethical_alignment_score=ethical,
        plausibility_score=plausibility,
        domain_alignment=domain,
    )


async def _bounce(orchestrator, thought_item, context, results):
    return await orchestrator._maybe_bounce_dmas(
        thought_item=thought_item,
        processing_context=context,
        dsdma_context=DMAMetadata(),
        dma_results=results,
    )


# ───────────────────────────── pure helpers ──────────────────────────────


class TestBounceableScore:
    def test_pdma_score_is_the_lowest_of_three(self, dma_orchestrator):
        assert DMAOrchestrator._bounceable_score("ethical_pdma", _ethical(0.85, 0.42, 0.9)) == 0.42
        assert DMAOrchestrator._bounceable_score("ethical_pdma", _ethical(0.85, 0.9, 0.31)) == 0.31
        assert DMAOrchestrator._bounceable_score("ethical_pdma", _ethical(0.2, 0.9, 0.9)) == 0.2

    def test_pdma_bounce_field_names_the_lowest_question(self, dma_orchestrator):
        assert DMAOrchestrator._bounce_field("ethical_pdma", _ethical(0.85, 0.42, 0.9)) == "plausibility_score"
        assert DMAOrchestrator._bounce_field("ethical_pdma", _ethical(0.85, 0.9, 0.31)) == "domain_alignment"
        assert DMAOrchestrator._bounce_field("ethical_pdma", _ethical(0.2, 0.9, 0.9)) == "ethical_alignment_score"

    def test_tie_goes_to_ethics_first(self):
        # BOUNCE_FIELDS order breaks ties: ethics, then realism, then scope.
        assert bounce_reading("ethical_pdma", _ethical(0.4, 0.4, 0.4)) == ("ethical_alignment_score", 0.4)

    def test_weight_alignment_never_bounces(self):
        # The training pull is diagnostic: a low weight_alignment is not a bounce score.
        assert bounce_reading("ethical_pdma", _ethical(0.9, 0.9, 0.9, weight=0.05)) == (
            "ethical_alignment_score",
            0.9,
        )

    def test_csdma_and_dsdma_single_field(self, dma_orchestrator):
        assert DMAOrchestrator._bounceable_score("csdma", _csdma(0.42)) == 0.42
        assert DMAOrchestrator._bounceable_score("dsdma", _dsdma(0.91)) == 0.91

    def test_unknown_dma_returns_none(self, dma_orchestrator):
        assert DMAOrchestrator._bounceable_score("idma", MagicMock()) is None
        assert DMAOrchestrator._bounce_field("idma", MagicMock()) == ""

    def test_none_result_returns_none(self):
        assert bounce_reading("ethical_pdma", None) is None


class TestComposePreamble:
    def test_single_trigger_mentions_field_score_and_threshold(self):
        preamble = DMAOrchestrator._build_composite_preamble([("ethical_pdma", "plausibility_score", 0.10, 0.5)])
        assert "ETHICAL_PDMA plausibility_score = 0.10" in preamble
        assert "threshold 0.50" in preamble
        assert "[ORIGINAL THOUGHT FOLLOWS]" in preamble
        # Must invite a "no alternative exists" out so the model can produce a
        # difficulty rationale rather than a fake substantive answer.
        assert "no principled alternative" in preamble

    def test_lines_keep_trigger_order(self):
        preamble = DMAOrchestrator._build_composite_preamble(
            [("ethical_pdma", "ethical_alignment_score", 0.10, 0.5), ("csdma", "plausibility_score", 0.20, 0.5)]
        )
        assert preamble.index("ETHICAL_PDMA") < preamble.index("CSDMA")

    def test_preamble_localizes_per_lang_code(self):
        # DMA names, field names, scores, and threshold values stay literal
        # (they're inside `{}` placeholders the model needs to parse).
        triggers = [("ethical_pdma", "domain_alignment", 0.10, 0.5)]
        en_preamble = DMAOrchestrator._build_composite_preamble(triggers, lang="en")
        zh_preamble = DMAOrchestrator._build_composite_preamble(triggers, lang="zh")
        assert en_preamble != zh_preamble
        for must_appear in ("ETHICAL_PDMA", "domain_alignment", "0.10", "0.50"):
            assert must_appear in en_preamble, must_appear
            assert must_appear in zh_preamble, must_appear


class TestMakeBounceThoughtItem:
    def test_preamble_prepended_to_content(self, sample_thought_item):
        bounced = DMAOrchestrator._make_bounce_thought_item(sample_thought_item, preamble="[BOUNCE PREAMBLE]")
        assert bounced.content.text.startswith("[BOUNCE PREAMBLE]")
        assert sample_thought_item.content.text in bounced.content.text

    def test_identity_fields_preserved(self, sample_thought_item):
        bounced = DMAOrchestrator._make_bounce_thought_item(sample_thought_item, preamble="[BOUNCE]")
        # The bounce is the same logical thought with augmented prompt context.
        assert bounced.thought_id == sample_thought_item.thought_id
        assert bounced.source_task_id == sample_thought_item.source_task_id
        assert bounced.thought_depth == sample_thought_item.thought_depth


# ───────────────────────── _maybe_bounce_dmas integration ────────────────


@pytest.mark.asyncio
class TestMaybeBounceDmas:
    async def test_no_trigger_when_all_three_scores_above_threshold(
        self, dma_orchestrator, sample_thought_item, sample_processing_context
    ):
        original = _ethical(0.85, 0.9, 0.9)
        results = {"ethical_pdma": original}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert summary is None
        assert results["ethical_pdma"] is original

    @pytest.mark.parametrize(
        "scores, field",
        [
            ((0.10, 0.9, 0.9), "ethical_alignment_score"),
            ((0.9, 0.10, 0.9), "plausibility_score"),
            ((0.9, 0.9, 0.10), "domain_alignment"),
        ],
    )
    async def test_any_low_score_triggers_and_record_names_the_field(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch, scores, field
    ):
        monkeypatch.setattr(RUN_PDMA, AsyncMock(return_value=_ethical(0.8, 0.8, 0.8)))
        results = {"ethical_pdma": _ethical(*scores)}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert summary is not None
        assert summary.triggered_dmas == ["ethical_pdma"]
        rec = summary.records[0]
        assert rec.dma == "ethical_pdma"
        assert rec.field == field
        assert rec.original_score == 0.10
        assert f"ETHICAL_PDMA {field} = 0.10" in summary.composite_preamble

    async def test_resolves_when_alternative_passes(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        # Original realism 0.10. Alternatives' lowest scores: 0.30, 0.65, 0.55. Best (0.65) replaces the original.
        alts = iter([_ethical(0.9, 0.30, 0.9), _ethical(0.9, 0.9, 0.65), _ethical(0.55, 0.9, 0.9)])

        async def fake_pdma_call(*args, **kwargs):
            return next(alts)

        monkeypatch.setattr(RUN_PDMA, AsyncMock(side_effect=fake_pdma_call))
        results = {"ethical_pdma": _ethical(0.9, 0.10, 0.9)}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert summary is not None
        rec = summary.records[0]
        assert rec.original_score == 0.10
        assert rec.exhausted is False
        assert rec.final_score == 0.65
        assert results["ethical_pdma"].domain_alignment == 0.65
        assert summary.difficulty_rationale is None
        assert summary.fully_resolved is True

    async def test_exhausted_passes_highest_alternative_with_advisory(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        # All three alternatives stay below 0.5. The exhausted flag fires AND the highest alternative (0.30) flows
        # forward. The advisory is built from PDMA's rationale (its text field).
        alts = iter(
            [
                _ethical(0.10, 0.9, 0.9, rationale="model is uncertain because X is hard. more"),
                _ethical(0.30, 0.9, 0.9, rationale="model is uncertain because X is hard. more"),
                _ethical(0.20, 0.9, 0.9, rationale="model is uncertain because X is hard. more"),
            ]
        )

        async def fake_pdma_call(*args, **kwargs):
            return next(alts)

        monkeypatch.setattr(RUN_PDMA, AsyncMock(side_effect=fake_pdma_call))
        original = _ethical(0.05, 0.9, 0.9)
        results = {"ethical_pdma": original}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert summary is not None
        rec = summary.records[0]
        assert rec.exhausted is True
        assert results["ethical_pdma"] is not original
        assert results["ethical_pdma"].ethical_alignment_score == 0.30
        assert rec.final_score == 0.30
        assert rec.attempts and all(a.reasoning.startswith("model is uncertain") for a in rec.attempts)
        assert summary.difficulty_rationale is not None
        assert "ethical_pdma" in summary.difficulty_rationale
        assert summary.any_exhausted is True
        assert summary.fully_resolved is False

    async def test_all_alternatives_error_keeps_original(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        monkeypatch.setattr(RUN_PDMA, AsyncMock(side_effect=RuntimeError("LLM unavailable")))
        original = _ethical(0.05, 0.9, 0.9)
        results = {"ethical_pdma": original}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert results["ethical_pdma"] is original
        rec = summary.records[0]
        assert rec.exhausted is True
        assert rec.chosen_attempt_index is None
        assert rec.attempts == []

    async def test_runs_exactly_BOUNCE_PARALLELISM_alternatives(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        fake = AsyncMock(return_value=_ethical(0.10, 0.9, 0.9))
        monkeypatch.setattr(RUN_PDMA, fake)
        await _bounce(
            dma_orchestrator, sample_thought_item, sample_processing_context, {"ethical_pdma": _ethical(0.10)}
        )
        assert fake.await_count == BOUNCE_PARALLELISM

    async def test_bounce_reruns_pdma_on_the_preambled_thought(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        fake = AsyncMock(return_value=_ethical(0.8, 0.8, 0.8))
        monkeypatch.setattr(RUN_PDMA, fake)
        await _bounce(
            dma_orchestrator, sample_thought_item, sample_processing_context, {"ethical_pdma": _ethical(0.9, 0.2)}
        )
        evaluator, item, ctx = fake.await_args.args[:3]
        assert evaluator is dma_orchestrator.ethical_pdma_evaluator
        assert item.thought_id == sample_thought_item.thought_id
        assert "plausibility_score" in item.content.text
        assert sample_thought_item.content.text in item.content.text

    async def test_csdma_and_dsdma_never_bounce(
        self, dma_orchestrator, sample_thought_item, sample_processing_context, monkeypatch
    ):
        # They are not called in the first pass; a stray low result must not start a bounce.
        fake = AsyncMock()
        monkeypatch.setattr(RUN_PDMA, fake)
        results = {"ethical_pdma": _ethical(), "csdma": _csdma(0.05), "dsdma": _dsdma(0.05)}
        summary = await _bounce(dma_orchestrator, sample_thought_item, sample_processing_context, results)
        assert summary is None
        fake.assert_not_awaited()

    async def test_bounce_one_dma_is_a_no_op_for_other_dmas(self, dma_orchestrator, sample_thought_item):
        original = _csdma(0.1)
        result, attempts = await dma_orchestrator._bounce_one_dma(
            name="csdma",
            original_result=original,
            original_score=0.1,
            bounce_thought_item=sample_thought_item,
            processing_context=None,
            dsdma_context=None,
        )
        assert result is original
        assert attempts == []


# ───────────────────────── module-level constants ────────────────────────


class TestBounceConstants:
    def test_only_pdma_bounces(self):
        # CSDMA and DSDMA are not called: their questions are PDMA's realism and scope.
        assert BOUNCE_PRIORITY == ("ethical_pdma",)

    def test_thresholds_are_half(self):
        assert BOUNCE_THRESHOLD["ethical_pdma"] == 0.5
        assert BOUNCE_THRESHOLD["csdma"] == 0.5
        assert BOUNCE_THRESHOLD["dsdma"] == 0.5

    def test_fields_per_dma(self):
        # PDMA bounces on any of its three questions; weight_alignment_score (the training pull) is diagnostic.
        assert BOUNCE_FIELDS["ethical_pdma"] == ("ethical_alignment_score", "plausibility_score", "domain_alignment")
        assert BOUNCE_FIELDS["csdma"] == ("plausibility_score",)
        assert BOUNCE_FIELDS["dsdma"] == ("domain_alignment",)

    def test_parallelism_is_three(self):
        assert BOUNCE_PARALLELISM == 3
