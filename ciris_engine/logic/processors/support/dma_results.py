"""Reading the first pass's results, whichever shape a caller holds them in."""

from typing import Any, Optional

from ciris_engine.schemas.dma.results import IDMAResult


def idma_of(dma_results: Any) -> Optional[IDMAResult]:
    """IDMA's result from the first pass's results: the ``InitialDMAResults`` object or its dict form.

    The conscience step read it with ``dma_results.get("idma") if isinstance(dma_results, dict) else None``, and the
    step is handed the object, so the consciences never had it: IRIS-F was told "IDMA's reading of them is not
    available" in every thought with a rule in force and stopped the declines the rule called for (RATCHET Market 4
    smoke on 8da16ef12: 99 of 105 fidelity prompts).
    """
    idma = dma_results.get("idma") if isinstance(dma_results, dict) else getattr(dma_results, "idma", None)
    return idma if isinstance(idma, IDMAResult) else None
