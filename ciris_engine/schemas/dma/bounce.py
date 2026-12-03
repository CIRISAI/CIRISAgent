"""DMA bounce schemas.

DMA bounce: when PDMA reports any of its three self-ratings (ethical
alignment, plausibility, domain alignment) below threshold, the orchestrator
re-runs it BOUNCE_PARALLELISM times in parallel with a composite preamble
that names the low score. CSDMA and DSDMA are not called, so they do not
bounce.
The highest-scoring alternative ALWAYS replaces the original result —
even if it stays below threshold, the model's most recent attempt with
full self-rating context is more informed than the original. The
threshold gates only the `exhausted` flag and difficulty-rationale
advisory that the orchestrator emits to ASPDMA when no alternative
cleared it.

This module defines the schemas; the trigger and execution logic lives in
`ciris_engine.logic.processors.support.dma_orchestrator`.
"""

from typing import List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field

# Per-DMA bounce fields and threshold. A DMA's bounce score is the LOWEST of its fields: PDMA weighs three
# questions (ethics, realism, scope) and bounces when any of the three scores is below threshold. The record names
# the field that was lowest, so `field` says which question failed. CSDMA and DSDMA are not called (their questions
# are PDMA's realism and scope), so they are not in BOUNCE_PRIORITY; their rows stay so the names keep a meaning.
BOUNCE_PRIORITY: tuple[str, ...] = ("ethical_pdma",)
BOUNCE_FIELDS: dict[str, tuple[str, ...]] = {
    # Order breaks ties: ethics first, then realism, then scope.
    "ethical_pdma": ("ethical_alignment_score", "plausibility_score", "domain_alignment"),
    "csdma": ("plausibility_score",),
    "dsdma": ("domain_alignment",),
}
BOUNCE_THRESHOLD: dict[str, float] = {
    "ethical_pdma": 0.5,
    "csdma": 0.5,
    "dsdma": 0.5,
}
BOUNCE_PARALLELISM: int = 3


DMAName = Literal["ethical_pdma", "csdma", "dsdma"]


def bounce_reading(name: str, result: object) -> Optional[Tuple[str, float]]:
    """(field, score) of the lowest of ``name``'s bounce fields on ``result``; None when it carries none of them.

    A field that is absent or not a number is skipped (a partial result is read on what it has).
    """
    if result is None:
        return None
    lowest: Optional[Tuple[str, float]] = None
    for field in BOUNCE_FIELDS.get(name, ()):
        value = getattr(result, field, None)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if lowest is None or float(value) < lowest[1]:
            lowest = (field, float(value))
    return lowest


class DMABounceAttempt(BaseModel):
    """One alternative scoring run for a single DMA."""

    attempt_index: int = Field(..., ge=0, description="0-based attempt index, 0..N-1")
    score: float = Field(..., ge=0.0, le=1.0, description="Self-rating produced by this attempt")
    reasoning: str = Field(default="", description="Short reasoning the alternative DMA call produced")

    model_config = ConfigDict(defer_build=True)


class DMABounceRecord(BaseModel):
    """Full record of the bounce process for one DMA."""

    dma: DMAName
    field: str = Field(
        ..., description="The result field that was lowest on the original result, i.e. the question that bounced (BOUNCE_FIELDS)"
    )
    threshold: float
    original_score: float
    attempts: List[DMABounceAttempt] = Field(default_factory=list)
    chosen_attempt_index: Optional[int] = Field(
        None,
        description=(
            "Index of the alternative that replaced the original. None only when every "
            "alternative errored and the original had to be kept as a fallback."
        ),
    )
    final_score: float = Field(
        ..., description="Score on the result that flows forward (best alternative; original only if all errored)"
    )
    exhausted: bool = Field(
        ...,
        description=(
            "True if final_score < threshold. The best alternative still flows forward — "
            "this flag drives only the ASPDMA advisory and difficulty rationale."
        ),
    )

    model_config = ConfigDict(defer_build=True)


class BounceSummary(BaseModel):
    """Composite bounce summary attached to InitialDMAResults.

    None means the bounce gate did not trigger (no DMA scored below
    threshold). A non-None value means at least one DMA was bounced; each
    triggered DMA has a record with attempts and final state.
    """

    triggered_dmas: List[DMAName] = Field(default_factory=list)
    records: List[DMABounceRecord] = Field(default_factory=list)
    composite_preamble: str = Field(
        default="",
        description="The exact preamble injected into all bounce attempts (priority-ordered).",
    )
    difficulty_rationale: Optional[str] = Field(
        None,
        description=(
            "Synthesized one-line rationale forwarded to ASPDMA when one or more DMA bounces "
            "exhausted without clearing threshold. None when every triggered bounce found a "
            "passing alternative."
        ),
    )

    @property
    def fully_resolved(self) -> bool:
        """True when every triggered bounce found a passing alternative."""
        return all(not r.exhausted for r in self.records) if self.records else True

    @property
    def any_exhausted(self) -> bool:
        return any(r.exhausted for r in self.records)

    model_config = ConfigDict(defer_build=True)


__all__ = [
    "BOUNCE_PRIORITY",
    "BOUNCE_FIELDS",
    "bounce_reading",
    "BOUNCE_THRESHOLD",
    "BOUNCE_PARALLELISM",
    "DMAName",
    "DMABounceAttempt",
    "DMABounceRecord",
    "BounceSummary",
]
