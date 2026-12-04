import pytest

from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, EthicalDMAResult
from tests.adapters.mock_llm import MockLLMClient


@pytest.mark.asyncio
async def test_mock_llm_structured_outputs():
    client = MockLLMClient()
    assert isinstance(await client._create(response_model=EthicalDMAResult), EthicalDMAResult)
    assert isinstance(await client._create(response_model=ActionSelectionDMAResult), ActionSelectionDMAResult)
    # The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md)
    assert isinstance(await client._create(response_model=VoiceResult), VoiceResult)
    assert isinstance(await client._create(response_model=GovernanceRuleResult), GovernanceRuleResult)
    assert isinstance(await client._create(response_model=GovernanceRecordResult), GovernanceRecordResult)
    assert isinstance(await client._create(response_model=FidelityResult), FidelityResult)
