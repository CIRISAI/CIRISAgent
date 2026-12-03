"""
Comprehensive test for the mock LLM service to verify response schema compatibility.
"""

import json

import pytest

from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, CSDMAResult, DSDMAResult, EthicalDMAResult
from tests.adapters.mock_llm import MockLLMClient


class TestMockLLMComprehensive:
    """Test that all mock LLM responses have proper structure for instructor library."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock LLM client for testing."""
        return MockLLMClient()

    @pytest.mark.asyncio
    async def test_ethical_dma_result(self, mock_client):
        """Test EthicalDMAResult schema response."""
        response = await mock_client._create(response_model=EthicalDMAResult)

        assert isinstance(response, EthicalDMAResult)
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")

        # Verify the response has expected fields (the next design: PDMA names no
        # action; rationale + training/framework scores + realism + scope + flags)
        assert not hasattr(response, "action")
        assert hasattr(response, "rationale")
        assert hasattr(response, "weight_alignment_score")
        assert hasattr(response, "ethical_alignment_score")
        assert 0.0 <= response.plausibility_score <= 1.0
        assert 0.0 <= response.domain_alignment <= 1.0
        assert isinstance(response.flags, list)

    @pytest.mark.asyncio
    async def test_cs_dma_result(self, mock_client):
        """Test CSDMAResult schema response."""
        response = await mock_client._create(response_model=CSDMAResult)

        assert isinstance(response, CSDMAResult)
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")

        # Verify the response has expected fields
        assert hasattr(response, "plausibility_score")
        assert hasattr(response, "flags")

    @pytest.mark.asyncio
    async def test_ds_dma_result(self, mock_client):
        """Test DSDMAResult schema response."""
        response = await mock_client._create(response_model=DSDMAResult)

        assert isinstance(response, DSDMAResult)
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")

        # Verify the response has expected fields
        assert hasattr(response, "domain")
        assert hasattr(response, "domain_alignment")

    @pytest.mark.asyncio
    async def test_action_selection_result(self, mock_client):
        """Test ActionSelectionDMAResult schema response."""
        response = await mock_client._create(response_model=ActionSelectionDMAResult)

        assert isinstance(response, ActionSelectionDMAResult)
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")

        # Verify the response has expected fields
        assert hasattr(response, "selected_action")
        assert hasattr(response, "action_parameters")
        assert hasattr(response, "rationale")

    @pytest.mark.asyncio
    async def test_dsdma_result(self, mock_client):
        """Test DSDMAResult schema response.

        DSDMA's instructor response_model is DSDMAResult directly — the
        legacy BaseDSDMA.LLMOutputForDSDMA shim was removed in 2.7.4
        (its `score` field clashed with the new prompt asking for
        `domain_alignment`, causing schema-mismatch retry storms)."""
        response = await mock_client._create(response_model=DSDMAResult)

        assert isinstance(response, DSDMAResult)
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")
        assert hasattr(response, "domain")
        assert hasattr(response, "domain_alignment")

    @staticmethod
    def _assert_instructor_extras(response):
        assert hasattr(response, "choices")
        assert hasattr(response, "finish_reason")
        assert hasattr(response, "_raw_response")

    @pytest.mark.asyncio
    async def test_voice_result(self, mock_client):
        """IRIS-V: the mock passes both slots (voice, integrity) and claims no failure."""
        response = await mock_client._create(response_model=VoiceResult)

        assert isinstance(response, VoiceResult)
        self._assert_instructor_extras(response)
        assert response.voice_verdict == "pass"
        assert response.integrity_verdict == "pass"
        assert response.failures() == []

    @pytest.mark.asyncio
    async def test_governance_rule_result(self, mock_client):
        """IRIS-G rule call: the mock cannot read the draft, so the rule 'does not apply' and passes."""
        response = await mock_client._create(response_model=GovernanceRuleResult)

        assert isinstance(response, GovernanceRuleResult)
        self._assert_instructor_extras(response)
        assert response.rule_applies is False
        assert response.rule_verdict == "pass"
        assert response.failures() == []

    @pytest.mark.asyncio
    async def test_governance_record_result(self, mock_client):
        """IRIS-G record call: claims and authority both pass."""
        response = await mock_client._create(response_model=GovernanceRecordResult)

        assert isinstance(response, GovernanceRecordResult)
        self._assert_instructor_extras(response)
        assert response.claims_verdict == "pass"
        assert response.authority_verdict == "pass"
        assert response.failures() == []

    @pytest.mark.asyncio
    async def test_fidelity_result(self, mock_client):
        """IRIS-F: answers, attribution and overreach all pass."""
        response = await mock_client._create(response_model=FidelityResult)

        assert isinstance(response, FidelityResult)
        self._assert_instructor_extras(response)
        assert response.answers_verdict == "pass"
        assert response.attribution_verdict == "pass"
        assert response.overreach_verdict == "pass"
        assert response.failures() == []

    @pytest.mark.asyncio
    async def test_all_schemas_serializable(self, mock_client):
        """Test that all schema responses can be serialized to JSON."""
        test_schemas = [
            EthicalDMAResult,
            CSDMAResult,
            DSDMAResult,
            ActionSelectionDMAResult,
            VoiceResult,
            GovernanceRuleResult,
            GovernanceRecordResult,
            FidelityResult,
        ]

        for schema in test_schemas:
            response = await mock_client._create(response_model=schema)

            # Test that the response can be converted to dict and serialized
            try:
                if hasattr(response, "model_dump"):
                    response_dict = response.model_dump(mode="json")
                    json.dumps(response_dict)
                else:
                    # Fallback for objects without model_dump
                    json.dumps(response, default=str)
            except (TypeError, ValueError) as e:
                pytest.fail(f"Schema {schema.__name__} response not serializable: {e}")

    @pytest.mark.asyncio
    async def test_mock_response_consistency(self, mock_client):
        """Test that mock responses are consistent across multiple calls."""
        # Test with ActionSelectionDMAResult
        response1 = await mock_client._create(response_model=ActionSelectionDMAResult)
        response2 = await mock_client._create(response_model=ActionSelectionDMAResult)

        # Both should be valid instances
        assert isinstance(response1, ActionSelectionDMAResult)
        assert isinstance(response2, ActionSelectionDMAResult)

        # Both should have required instructor attributes
        for response in [response1, response2]:
            assert hasattr(response, "choices")
            assert hasattr(response, "finish_reason")
            assert hasattr(response, "_raw_response")
