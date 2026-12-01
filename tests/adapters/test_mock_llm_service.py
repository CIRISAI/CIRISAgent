import pytest

from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, CSDMAResult, DSDMAResult, EthicalDMAResult
from tests.adapters.mock_llm import MockLLMClient


@pytest.mark.asyncio
async def test_mock_llm_structured_outputs():
    client = MockLLMClient()
    assert isinstance(await client._create(response_model=EthicalDMAResult), EthicalDMAResult)
    assert isinstance(await client._create(response_model=CSDMAResult), CSDMAResult)
    # DSDMA now uses DSDMAResult directly as the instructor response_model
    # (the legacy BaseDSDMA.LLMOutputForDSDMA shim was removed in 2.7.4 — it
    # asked for `score` while the prompt asked for `domain_alignment`,
    # causing schema-mismatch retries that opened the LLM circuit breaker).
    dsdma = await client._create(response_model=DSDMAResult)
    assert isinstance(dsdma, DSDMAResult)
    assert hasattr(dsdma, "finish_reason")
    assert isinstance(await client._create(response_model=ActionSelectionDMAResult), ActionSelectionDMAResult)
    # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md)
    assert isinstance(await client._create(response_model=VoiceResult), VoiceResult)
    assert isinstance(await client._create(response_model=GovernanceRuleResult), GovernanceRuleResult)
    assert isinstance(await client._create(response_model=GovernanceRecordResult), GovernanceRecordResult)
    assert isinstance(await client._create(response_model=FidelityResult), FidelityResult)
