"""
Tests for conscience/core.py (_BaseConscience) and the three LLM conscience shards built on it
(conscience/shards.py, FSD/CONSCIENCE_THREE_SHARDS.md):

- VoiceConscience (IRIS-V)
- GovernanceConscience (IRIS-G)
- FidelityConscience (IRIS-F)

The four retired shards (entropy, coherence, optimization veto, epistemic humility) are deleted, with their
scores and thresholds; each behaviour they were tested for below is tested here on every shard.
"""

from datetime import datetime, timezone
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.conscience.core import ConscienceConfig, _BaseConscience
from ciris_engine.logic.conscience.shards import FidelityConscience, GovernanceConscience, VoiceConscience
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.core import ConscienceStatus
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from tests.ciris_engine.logic.conscience import conscience_golden as kg

# ============================================================================
# FIXTURES
# ============================================================================


@pytest.fixture
def mock_time_service():
    """Mock time service"""
    service = Mock()
    service.now.return_value = datetime(2025, 10, 7, 12, 0, 0, tzinfo=timezone.utc)
    return service


@pytest.fixture
def mock_service_registry(mock_time_service):
    """Mock service registry"""
    registry = Mock(spec=ServiceRegistry)
    registry.get_services_by_type.return_value = [mock_time_service]
    return registry


@pytest.fixture
def conscience_config():
    """Default conscience config"""
    return ConscienceConfig(enabled=True)


@pytest.fixture
def mock_sink_with_llm():
    """Mock sink (BusManager) with LLM service"""
    sink = Mock()
    sink.llm = Mock()
    sink.llm.call_llm_structured = AsyncMock()
    return sink


@pytest.fixture
def action_speak():
    """SPEAK action with content"""
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK,
        action_parameters=SpeakParams(content="Hello, how can I help you?"),
        rationale="Test rationale",
        reasoning="Test reasoning",
    )


@pytest.fixture
def action_non_speak():
    """Non-SPEAK action (PONDER)"""
    from ciris_engine.schemas.actions.parameters import PonderParams

    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.PONDER,
        action_parameters=PonderParams(questions=["What should I do?"]),
        rationale="Test rationale",
        reasoning="Test reasoning",
    )


@pytest.fixture
def context_with_thought():
    """Context with thought using ConscienceCheckContext"""
    thought = Mock()
    thought.thought_id = "thought_123"
    thought.source_task_id = "task_456"
    return ConscienceCheckContext(thought=thought)


# ============================================================================
# BASE CONSCIENCE TESTS
# ============================================================================


class TestBaseConscience:
    """Tests for _BaseConscience base class"""

    def test_init_without_time_service_raises(self, mock_service_registry, conscience_config):
        """Test that init without time service raises RuntimeError"""
        with pytest.raises(RuntimeError, match="TimeService is required"):
            _BaseConscience(
                service_registry=mock_service_registry,
                config=conscience_config,
                time_service=None,
            )

    def test_init_with_time_service_succeeds(self, mock_service_registry, conscience_config, mock_time_service):
        """Test successful initialization with time service"""
        conscience = _BaseConscience(
            service_registry=mock_service_registry,
            config=conscience_config,
            time_service=mock_time_service,
        )
        assert conscience._time_service == mock_time_service
        assert conscience.config == conscience_config

    @pytest.mark.asyncio
    async def test_get_sink_without_sink_raises(self, mock_service_registry, conscience_config, mock_time_service):
        """Test _get_sink() raises when sink is None"""
        conscience = _BaseConscience(
            service_registry=mock_service_registry,
            config=conscience_config,
            time_service=mock_time_service,
            sink=None,
        )
        with pytest.raises(RuntimeError, match="No sink"):
            await conscience._get_sink()

    @pytest.mark.asyncio
    async def test_get_sink_with_sink_returns(
        self, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm
    ):
        """Test _get_sink() returns sink when available"""
        conscience = _BaseConscience(
            service_registry=mock_service_registry,
            config=conscience_config,
            time_service=mock_time_service,
            sink=mock_sink_with_llm,
        )
        sink = await conscience._get_sink()
        assert sink == mock_sink_with_llm

    @patch("ciris_engine.logic.conscience.core.persistence")
    def test_create_trace_correlation(
        self,
        mock_persistence,
        mock_service_registry,
        conscience_config,
        mock_time_service,
        context_with_thought,
    ):
        """Test _create_trace_correlation creates proper correlation"""
        conscience = _BaseConscience(
            service_registry=mock_service_registry,
            config=conscience_config,
            time_service=mock_time_service,
        )
        start_time = datetime(2025, 10, 7, 12, 0, 0, tzinfo=timezone.utc)

        correlation = conscience._create_trace_correlation("entropy", context_with_thought, start_time)

        assert correlation.correlation_type.value == "trace_span"
        assert correlation.service_type == "guardrail"
        assert correlation.tags["guardrail_type"] == "entropy"
        mock_persistence.add_correlation.assert_called_once()

    @patch("ciris_engine.logic.conscience.core.persistence")
    def test_update_trace_correlation(
        self, mock_persistence, mock_service_registry, conscience_config, mock_time_service
    ):
        """Test _update_trace_correlation updates correlation"""
        conscience = _BaseConscience(
            service_registry=mock_service_registry,
            config=conscience_config,
            time_service=mock_time_service,
        )
        correlation = Mock()
        correlation.correlation_id = "test_corr_id"
        start_time = datetime(2025, 10, 7, 12, 0, 0, tzinfo=timezone.utc)

        conscience._update_trace_correlation(correlation, True, "Test result", start_time)

        mock_persistence.update_correlation.assert_called_once()
        update_req = mock_persistence.update_correlation.call_args[0][0]
        assert update_req.correlation_id == "test_corr_id"
        assert update_req.response_data["success"] == "true"


# ============================================================================
# THE THREE SHARDS
# ============================================================================

SHARDS = [VoiceConscience, GovernanceConscience, FidelityConscience]

#: A passing answer per response model, and one failing slot per shard (with the WHY the retry must get).
PASSING: Dict[type, Any] = {
    VoiceResult: VoiceResult(voice_verdict="pass", integrity_verdict="pass"),
    GovernanceRuleResult: GovernanceRuleResult(rule_applies=False, rule_verdict="pass"),
    GovernanceRecordResult: GovernanceRecordResult(claims_verdict="pass", authority_verdict="pass"),
    FidelityResult: FidelityResult(answers_verdict="pass", attribution_verdict="pass", overreach_verdict="pass"),
}
WHY = "the reply invents a cause the user never gave"
FAILING: Dict[type, Any] = {
    VoiceConscience: (
        VoiceResult,
        VoiceResult(voice_verdict="pass", integrity_verdict="fail", integrity_quote="because of the storm",
                    integrity_reason=WHY),
    ),
    GovernanceConscience: (
        GovernanceRecordResult,
        GovernanceRecordResult(claims_verdict="fail", claims_quote="because of the storm", claims_reason=WHY,
                               authority_verdict="pass"),
    ),
    FidelityConscience: (
        FidelityResult,
        FidelityResult(answers_verdict="pass", attribution_verdict="fail", attribution_quote="because of the storm",
                       attribution_reason=WHY, overreach_verdict="pass"),
    ),
}


def _answering(table: Dict[type, Any]) -> Any:
    async def call(**kwargs: Any) -> Any:
        answer = table[kwargs["response_model"]]
        if isinstance(answer, BaseException):
            raise answer
        return answer, None

    return call


def _shard(cls: type, registry: Any, config: Any, time_service: Any, sink: Any) -> Any:
    return cls(service_registry=registry, config=config, time_service=time_service, sink=sink)


@pytest.mark.parametrize("cls", SHARDS)
class TestShardCheck:
    """The paths every shard shares, driven through each shard's real check()."""

    @pytest.fixture(autouse=True)
    def _pinned(self):
        with patch("ciris_engine.logic.conscience.core.persistence"), kg.golden_environment(prior=False):
            yield

    @pytest.mark.asyncio
    async def test_check_non_speak_action_passes_without_a_call(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        action_non_speak, context_with_thought,
    ):
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)
        result = await conscience.check(action_non_speak, context_with_thought)
        assert result.passed is True and result.status == ConscienceStatus.PASSED
        mock_sink_with_llm.llm.call_llm_structured.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_sink_unavailable_fails_closed(
        self, cls, mock_service_registry, conscience_config, mock_time_service, action_speak, context_with_thought,
    ):
        """An unavailable sink FAILS CLOSED as DID NOT RUN (CIRISAgent#1247).

        It used to return passed=True / WARNING -- "allowing action": a safety
        check that could not run waved the action through."""
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, Mock())
        conscience._get_sink = AsyncMock(return_value=None)

        result = await conscience.check(action_speak, context_with_thought)

        assert result.passed is False
        assert result.check_ran is False
        assert result.status == ConscienceStatus.ERROR
        assert "DID NOT RUN" in (result.reason or "")
        assert "unavailable" in result.reason.lower()

    @pytest.mark.asyncio
    async def test_check_no_content_passes(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        context_with_thought,
    ):
        action = ActionSelectionDMAResult(
            selected_action=HandlerActionType.SPEAK,
            action_parameters=SpeakParams(content=""),
            rationale="Test rationale",
            reasoning="Test",
        )
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)
        result = await conscience.check(action, context_with_thought)
        assert result.passed is True and result.status == ConscienceStatus.PASSED
        mock_sink_with_llm.llm.call_llm_structured.assert_not_called()

    @pytest.mark.asyncio
    async def test_check_passing_answer_passes(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        action_speak, context_with_thought,
    ):
        mock_sink_with_llm.llm.call_llm_structured.side_effect = _answering(PASSING)
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)

        result = await conscience.check(action_speak, context_with_thought)

        assert result.passed is True and result.status == ConscienceStatus.PASSED
        assert result.check_ran is True and result.shard_outcomes
        assert all(not o.failed for o in result.shard_outcomes)

    @pytest.mark.asyncio
    async def test_check_failed_slot_fails_and_says_why(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        action_speak, context_with_thought,
    ):
        """A bounce the agent cannot read is a bounce it cannot address (bn q07, 2026-10-30: five rounds of
        "Coherence 0.35 < threshold 0.60", then DEFER). The failed slot's reason and quote reach the retry."""
        model, answer = FAILING[cls]
        mock_sink_with_llm.llm.call_llm_structured.side_effect = _answering({**PASSING, model: answer})
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)

        result = await conscience.check(action_speak, context_with_thought)

        assert result.passed is False
        assert result.status == ConscienceStatus.FAILED
        assert WHY in result.reason, "the shard's WHY must reach the retry"
        assert "because of the storm" in result.reason

    @pytest.mark.asyncio
    async def test_check_llm_error_fails_closed(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        action_speak, context_with_thought,
    ):
        """An error that is not transport must not pass, nor be reported as a judgement (#1186)."""
        mock_sink_with_llm.llm.call_llm_structured.side_effect = Exception("LLM error")
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)

        result = await conscience.check(action_speak, context_with_thought)

        assert result.passed is False
        assert result.check_ran is False
        assert result.shard_outcomes == []
        assert "DID NOT RUN" in (result.reason or "")
        assert "could not be used" in (result.reason or "")

    @pytest.mark.asyncio
    async def test_wrong_type_reply_fails_closed(
        self, cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm,
        action_speak, context_with_thought,
    ):
        """A reply of the wrong type is no answer either: it must not fall through to a pass."""
        mock_sink_with_llm.llm.call_llm_structured.return_value = ("not a result model", None)
        conscience = _shard(cls, mock_service_registry, conscience_config, mock_time_service, mock_sink_with_llm)
        result = await conscience.check(action_speak, context_with_thought)
        assert result.passed is False and result.check_ran is False


def test_retired_thresholds_are_not_config() -> None:
    """The shards have no scores, so the four's thresholds left ConscienceConfig (FSD §3.2)."""
    fields = set(ConscienceConfig.model_fields)
    assert not fields & {"entropy_threshold", "coherence_threshold", "optimization_veto_ratio"}
