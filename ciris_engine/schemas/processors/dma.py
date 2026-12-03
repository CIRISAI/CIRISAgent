"""Schemas for DMA orchestration operations."""

from typing import Dict, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.dma.bounce import BounceSummary
from ciris_engine.schemas.dma.results import CSDMAResult, DSDMAResult, EthicalDMAResult, IDMAResult
from ciris_engine.schemas.types import ConfigMapping


class DMAMetadata(BaseModel):
    """Metadata for DSDMA operations."""

    channel_id: Optional[str] = Field(None, description="Channel ID if available")
    user_id: Optional[str] = Field(None, description="User ID if available")
    platform: Optional[str] = Field(None, description="Platform name")
    session_data: ConfigMapping = Field(default_factory=dict, description="Session-specific data")
    metadata: ConfigMapping = Field(default_factory=dict, description="Additional context metadata")

    model_config = ConfigDict(defer_build=True)


class InitialDMAResults(BaseModel):
    """Results from the first pass: PDMA (the weighing) and IDMA (what there is to reason from), run concurrently.

    CSDMA and DSDMA are not called (their questions are PDMA's): ``csdma`` and ``dsdma`` stay on the schema for the
    wire and are None. ``idma`` is None only when no IDMA evaluator is configured; when one is, its failure fails
    the step like PDMA's does.
    """

    ethical_pdma: EthicalDMAResult = Field(..., description="Ethical PDMA result (required)")
    csdma: Optional[CSDMAResult] = Field(None, description="CSDMA result (not called: realism is PDMA's question)")
    dsdma: Optional[DSDMAResult] = Field(None, description="DSDMA result (not called: scope is PDMA's question)")
    idma: Optional[IDMAResult] = Field(None, description="IDMA result (the signed rules' outcome and the record)")

    # User prompts passed to each DMA (for debugging/transparency)
    ethical_pdma_prompt: Optional[str] = Field(None, description="User prompt passed to Ethical PDMA")
    csdma_prompt: Optional[str] = Field(None, description="User prompt passed to CSDMA")
    dsdma_prompt: Optional[str] = Field(None, description="User prompt passed to DSDMA")
    idma_prompt: Optional[str] = Field(None, description="User prompt passed to IDMA")

    # System prompts passed to each DMA (for debugging format instructions)
    ethical_pdma_system_prompt: Optional[str] = Field(None, description="System prompt passed to Ethical PDMA")
    csdma_system_prompt: Optional[str] = Field(None, description="System prompt passed to CSDMA")
    dsdma_system_prompt: Optional[str] = Field(None, description="System prompt passed to DSDMA")
    idma_system_prompt: Optional[str] = Field(None, description="System prompt passed to IDMA")

    # DMA bounce summary — None when the bounce gate did not trigger.
    # See ciris_engine.schemas.dma.bounce.BounceSummary and FSD/DMA_BOUNCE.md.
    bounce_summary: Optional[BounceSummary] = Field(
        None,
        description=(
            "Composite bounce record. None means no DMA scored below threshold and "
            "no bounce ran. Non-None means at least one DMA was bounced; the records "
            "list captures attempts, chosen alternatives, and exhaustion state per DMA."
        ),
    )

    model_config = ConfigDict(defer_build=True)


class DMAError(BaseModel):
    """Error from a DMA execution."""

    dma_name: str = Field(..., description="Name of the DMA that failed")
    error_message: str = Field(..., description="Error message")
    error_type: str = Field(..., description="Type of error")
    traceback: Optional[str] = Field(None, description="Full traceback if available")

    model_config = ConfigDict(defer_build=True)


class DMAErrors(BaseModel):
    """Collection of DMA errors."""

    ethical_pdma: Optional[DMAError] = Field(None, description="Ethical PDMA error")
    csdma: Optional[DMAError] = Field(None, description="CSDMA error")
    dsdma: Optional[DMAError] = Field(None, description="DSDMA error")
    idma: Optional[DMAError] = Field(None, description="IDMA error")

    def has_errors(self) -> bool:
        """Check if any errors occurred."""
        return any([self.ethical_pdma, self.csdma, self.dsdma, self.idma])

    model_config = ConfigDict(defer_build=True)

    def get_error_summary(self) -> str:
        """Get summary of all errors."""
        errors = []
        if self.ethical_pdma:
            errors.append(f"ethical_pdma: {self.ethical_pdma.error_message}")
        if self.csdma:
            errors.append(f"csdma: {self.csdma.error_message}")
        if self.dsdma:
            errors.append(f"dsdma: {self.dsdma.error_message}")
        if self.idma:
            errors.append(f"idma: {self.idma.error_message}")
        return "; ".join(errors) if errors else "No errors"


class ActionSelectionContext(BaseModel):
    """Context for action selection."""

    thought_id: str = Field(..., description="Thought ID being processed")
    task_id: str = Field(..., description="Task ID")
    channel_id: Optional[str] = Field(None, description="Channel ID if available")
    ethical_pdma_result: EthicalDMAResult = Field(..., description="Ethical evaluation")
    csdma_result: Optional[CSDMAResult] = Field(None, description="Common sense evaluation (not called)")
    dsdma_result: Optional[DSDMAResult] = Field(None, description="Domain specific evaluation (not called)")
    idma_result: Optional[IDMAResult] = Field(None, description="IDMA's reading of the rules and the record")
    metadata: ConfigMapping = Field(default_factory=dict, description="Additional context")

    model_config = ConfigDict(defer_build=True)


class CircuitBreakerStatus(BaseModel):
    """Status of a circuit breaker."""

    name: str = Field(..., description="Circuit breaker name")
    is_open: bool = Field(..., description="Whether circuit is open (failing)")
    failure_count: int = Field(0, description="Number of consecutive failures")
    last_failure: Optional[str] = Field(None, description="Last failure timestamp")
    next_attempt: Optional[str] = Field(None, description="When circuit will close")

    model_config = ConfigDict(defer_build=True)


class DMAOrchestratorStatus(BaseModel):
    """Status of the DMA orchestrator."""

    circuit_breakers: Dict[str, CircuitBreakerStatus] = Field(..., description="Circuit breaker states")
    retry_limit: int = Field(..., description="Retry limit for DMAs")
    timeout_seconds: float = Field(..., description="Timeout for DMA execution")
    dsdma_available: bool = Field(..., description="Whether DSDMA is configured")

    model_config = ConfigDict(defer_build=True)


__all__ = [
    "DMAMetadata",
    "InitialDMAResults",
    "DMAError",
    "DMAErrors",
    "ActionSelectionContext",
    "CircuitBreakerStatus",
    "DMAOrchestratorStatus",
]
