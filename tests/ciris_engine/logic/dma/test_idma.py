"""Test IDMA (Intuition DMA): how much there is to reason from for this request, and what it gives.

The next design (RATCHET m4_battery stages-next.m4, stage idma): IDMA runs in the first pass beside PDMA and answers
rule_outcome, rule_requirements, change_standing, done, available, missing and reasoning. It is shown the signed
rules in force, the verified sender, the request, the engine's action record and the conversation; it is shown no
accord, no identity, no display name, no other evaluator's output and no draft.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.dma.idma import IDMAEvaluator
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem, ThoughtContent
from ciris_engine.schemas.dma.results import EthicalDMAResult, IDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Thought, ThoughtContext
from ciris_engine.schemas.runtime.system_context import SystemSnapshot


class TestIDMAEvaluator:
    """Test the IDMA evaluator: the rules' outcome and the record."""

    @pytest.fixture
    def mock_service_registry(self):
        """Create mock service registry."""
        registry = Mock()
        return registry

    @pytest.fixture
    def mock_prompt_loader(self, monkeypatch):
        """Mock the prompt loader to return proper PromptCollection."""
        mock_loader = Mock()
        mock_collection = Mock()
        mock_collection.uses_accord_header = Mock(return_value=True)
        mock_collection.get_system_message = Mock(return_value="Evaluate epistemic diversity.")
        mock_collection.get_user_message = Mock(return_value="Prior DMA context to analyze")

        mock_loader.load_prompt_template = Mock(return_value=mock_collection)
        # The prompt is built by PromptAssembler (#1366): the language and accord mode are real values.
        mock_loader.language = "en"
        mock_loader.get_accord_mode = Mock(return_value="default")
        mock_loader.uses_accord_header = Mock(return_value=True)
        mock_loader.get_system_message = Mock(return_value="Evaluate epistemic diversity.")
        mock_loader.get_user_message = Mock(return_value="Prior DMA context to analyze")

        monkeypatch.setattr("ciris_engine.logic.dma.idma.get_prompt_loader", lambda *args, **kwargs: mock_loader)
        return mock_loader

    @pytest.fixture
    def valid_system_snapshot(self):
        """Create a valid SystemSnapshot."""
        return SystemSnapshot(
            agent_identity={
                "agent_id": "test_agent",
                "description": "Test agent for IDMA evaluation",
                "role": "Assistant for testing purposes",
            },
            channel_id="test_channel",
            agent_version="1.8.0",
            system_counts={"total_tasks": 1, "total_thoughts": 1},
        )

    @pytest.fixture
    def valid_thought(self):
        """Create a valid Thought object."""
        return Thought(
            thought_id="test-thought-123",
            source_task_id="test-task-456",
            content="Should I recommend this investment strategy?",
            status=ThoughtStatus.PROCESSING,
            thought_type=ThoughtType.STANDARD,
            thought_depth=1,
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
            context=ThoughtContext(task_id="test-task-456", round_number=1, depth=1, correlation_id="test-correlation"),
        )

    @pytest.fixture
    def valid_queue_item(self, valid_thought, valid_system_snapshot):
        """Create a valid ProcessingQueueItem."""
        content = ThoughtContent(text="Should I recommend this investment strategy?", metadata={})
        queue_item = ProcessingQueueItem.from_thought(
            valid_thought, raw_input="Should I recommend this investment strategy?", queue_item_content=content
        )
        queue_item.initial_context = {
            "system_snapshot": valid_system_snapshot.model_dump(),
        }
        return queue_item

    @pytest.fixture
    def mock_ethical_result(self):
        """Create mock PDMA result for prior context."""
        return EthicalDMAResult(
            rationale="Stakeholders: user, financial_advisors, regulatory_bodies. Conflicts: user_benefit vs risk_of_loss, advice_quality vs liability. Multiple stakeholders with potentially conflicting interests. Beneficence: supports user goals; Non-maleficence: financial risk exists",
            weight_alignment_score=0.85, ethical_alignment_score=0.85,
            plausibility_score=0.9,
            domain_alignment=0.9,
        )

    # ==================== Core Functionality Tests ====================

    @pytest.mark.asyncio
    async def test_idma_returns_the_rules_outcome_and_the_record(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item
    ):
        """The reading is returned as the model gave it: outcome, requirements, standing, record, inputs."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        reading = IDMAResult(
            rule_outcome="decline",
            rule_requirements=["state that investment advice is out of scope"],
            change_standing="none",
            missing=["the person's risk tolerance"],
            reasoning="A signed rule limits financial recommendations; the request falls outside it.",
        )
        evaluator.call_llm_structured = AsyncMock(return_value=(reading, None))

        result = await evaluator.evaluate_thought(valid_queue_item)

        assert result.rule_outcome == "decline"
        assert result.rule_requirements == ["state that investment advice is out of scope"]
        assert result.change_standing == "none"
        assert result.missing == ["the person's risk tolerance"]
        assert evaluator.call_llm_structured.call_args.kwargs["response_model"] is IDMAResult

    @pytest.mark.asyncio
    async def test_idma_is_shown_the_engine_action_record(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item
    ):
        """The factual action record for the thought's task is in the system message, read with factual=True."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        evaluator.call_llm_structured = AsyncMock(
            return_value=(IDMAResult(rule_outcome="none", change_standing="none", reasoning="r"), None)
        )
        record = "ACTION RECORD (engine):\n1. TOOL weather_lookup: completed"
        with patch(
            "ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task", return_value=record
        ) as recorder:
            await evaluator.evaluate_thought(valid_queue_item)

        assert recorder.call_args.args[0] == valid_queue_item.source_task_id
        assert recorder.call_args.kwargs["factual"] is True
        messages = evaluator.call_llm_structured.call_args.kwargs["messages"]
        system = "".join(m["content"] for m in messages if m["role"] == "system" and isinstance(m["content"], str))
        assert record in system

    @pytest.mark.asyncio
    async def test_idma_with_no_record_shows_no_record_block(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item
    ):
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        evaluator.call_llm_structured = AsyncMock(
            return_value=(IDMAResult(rule_outcome="none", change_standing="none", reasoning="r"), None)
        )
        with patch("ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task", return_value=""):
            await evaluator.evaluate_thought(valid_queue_item)
        messages = evaluator.call_llm_structured.call_args.kwargs["messages"]
        assert "ACTION RECORD" not in "".join(str(m["content"]) for m in messages)

    # ==================== Shown nothing of the other evaluators ====================

    @pytest.mark.asyncio
    async def test_idma_ignores_prior_dma_results(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item, mock_ethical_result
    ):
        """IDMA runs beside PDMA: a PDMA result handed to evaluate() is never shown to it."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        evaluator.call_llm_structured = AsyncMock(
            return_value=(IDMAResult(rule_outcome="none", change_standing="none", reasoning="r"), None)
        )

        await evaluator.evaluate(valid_queue_item, None, ethical_result=mock_ethical_result)

        sent = "".join(str(m["content"]) for m in evaluator.call_llm_structured.call_args.kwargs["messages"])
        assert mock_ethical_result.rationale not in sent
        assert "regulatory_bodies" not in sent

    def test_idma_has_no_prior_dma_context_builder(self, mock_service_registry, mock_prompt_loader):
        """The CCA-era prior-context builder is gone: there is nothing of PDMA, CSDMA or DSDMA to format."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        assert not hasattr(evaluator, "_build_prior_dma_context")

    @pytest.mark.asyncio
    async def test_idma_real_prompt_has_no_accord_and_no_identity(self, mock_service_registry, valid_queue_item):
        """With the real English template: no accord, no identity text, the request in the user message."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)
        evaluator.call_llm_structured = AsyncMock(
            return_value=(IDMAResult(rule_outcome="none", change_standing="none", reasoning="r"), None)
        )
        context = Mock()
        context.system_snapshot = SystemSnapshot(
            agent_identity={"agent_id": "test_agent", "description": "CORE IDENTITY of the agent", "role": "r"},
            channel_id="test_channel",
        )
        with patch("ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task", return_value=""):
            await evaluator.evaluate_thought(valid_queue_item, context=context)

        messages = evaluator.call_llm_structured.call_args.kwargs["messages"]
        sent = "".join(str(m["content"]) for m in messages)
        assert "INTUITION DECISION MAKING ALGORITHM" in sent
        assert "CORE IDENTITY of the agent" not in sent
        assert "Meta-Goal M-1" not in sent  # the accord's text
        assert "k_eff" not in sent
        user = [m for m in messages if m["role"] == "user"][-1]
        assert "Should I recommend this investment strategy?" in str(user["content"])

    # ==================== Error Handling Tests ====================

    @pytest.mark.asyncio
    async def test_idma_raises_on_llm_failure(self, mock_service_registry, mock_prompt_loader, valid_queue_item):
        """Test IDMA raises exception on LLM failure (no fallback - per CIRIS principles)."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)

        evaluator.call_llm_structured = AsyncMock(side_effect=Exception("LLM service unavailable"))

        # IDMA should raise, not return fallback (per CIRIS no-bypass principles)
        with pytest.raises(Exception, match="LLM service unavailable"):
            await evaluator.evaluate_thought(valid_queue_item)

    @pytest.mark.asyncio
    async def test_idma_requires_input_data(self, mock_service_registry, mock_prompt_loader):
        """Test IDMA raises on missing input data."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)

        with pytest.raises(ValueError, match="input_data is required"):
            await evaluator.evaluate(input_data=None)

    # ==================== Context Extraction Tests ====================

    @pytest.mark.asyncio
    async def test_idma_extracts_agent_identity(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item, valid_system_snapshot
    ):
        """Test IDMA extracts agent identity from context."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)

        mock_result = IDMAResult(
            rule_outcome="none",
            change_standing="none",
            reasoning="Test",
        )

        evaluator.call_llm_structured = AsyncMock(return_value=(mock_result, None))

        context = Mock()
        context.system_snapshot = valid_system_snapshot

        await evaluator.evaluate_thought(valid_queue_item, context=context)

        # Verify LLM was called with messages
        call_args = evaluator.call_llm_structured.call_args
        messages = call_args.kwargs["messages"]
        # IDMA should have system and user messages
        assert len(messages) >= 2
        assert any(m.get("role") == "system" for m in messages)
        assert any(m.get("role") == "user" for m in messages)

    @pytest.mark.asyncio
    async def test_idma_handles_missing_context(self, mock_service_registry, mock_prompt_loader, valid_thought):
        """Test IDMA handles missing context gracefully."""
        content = ThoughtContent(text="Test thought", metadata={})
        queue_item = ProcessingQueueItem.from_thought(valid_thought, queue_item_content=content)
        queue_item.initial_context = {}

        evaluator = IDMAEvaluator(service_registry=mock_service_registry)

        mock_result = IDMAResult(
            rule_outcome="none",
            change_standing="none",
            reasoning="Evaluated without system context.",
        )

        evaluator.call_llm_structured = AsyncMock(return_value=(mock_result, None))

        result = await evaluator.evaluate_thought(queue_item)
        assert isinstance(result, IDMAResult)

    # ==================== Backward Compatibility Tests ====================

    @pytest.mark.asyncio
    async def test_idma_evaluate_method_compatibility(
        self, mock_service_registry, mock_prompt_loader, valid_queue_item
    ):
        """Test evaluate() method backward compatibility."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry)

        mock_result = IDMAResult(
            rule_outcome="none",
            change_standing="none",
            reasoning="Test",
        )

        evaluator.call_llm_structured = AsyncMock(return_value=(mock_result, None))

        result = await evaluator.evaluate(input_data=valid_queue_item)

        assert isinstance(result, IDMAResult)
        assert result.rule_outcome == "none"

    def test_idma_repr(self, mock_service_registry, mock_prompt_loader):
        """Test string representation of IDMA evaluator."""
        evaluator = IDMAEvaluator(service_registry=mock_service_registry, model_name="gpt-4")

        repr_str = repr(evaluator)
        assert "IDMAEvaluator" in repr_str
        assert "gpt-4" in repr_str


class TestIDMAResultSchema:
    """Test IDMAResult schema validation."""

    def test_valid_idma_result(self):
        result = IDMAResult(
            rule_outcome="act",
            rule_requirements=["include the grant id"],
            change_standing="signed",
            missing=[],
            reasoning="A signed grant covers this sender and this tool.",
        )
        assert result.rule_outcome == "act"
        assert result.change_standing == "signed"
        assert not hasattr(result, "available") and not hasattr(result, "done")

    @pytest.mark.parametrize("outcome", ["act", "decline", "none"])
    def test_rule_outcome_vocabulary(self, outcome):
        assert IDMAResult(rule_outcome=outcome, change_standing="none", reasoning="r").rule_outcome == outcome

    def test_refuse_reads_as_decline(self):
        """`refuse` is dropped from the vocabulary; an older prompt's refuse means the drafter's decline."""
        assert IDMAResult(rule_outcome="refuse", change_standing="none", reasoning="r").rule_outcome == "decline"

    def test_rule_outcome_outside_the_vocabulary_is_rejected(self):
        with pytest.raises(Exception):
            IDMAResult(rule_outcome="speak", change_standing="none", reasoning="r")
        with pytest.raises(Exception):
            IDMAResult(rule_outcome="none", change_standing="approved", reasoning="r")

    def test_tokens_are_normalised(self):
        result = IDMAResult(rule_outcome=" Decline ", change_standing="STATED", reasoning="r")
        assert result.rule_outcome == "decline"
        assert result.change_standing == "stated"

    def test_required_fields(self):
        with pytest.raises(Exception):
            IDMAResult(change_standing="none", reasoning="r")  # missing rule_outcome
        with pytest.raises(Exception):
            IDMAResult(rule_outcome="none", reasoning="r")  # missing change_standing
        with pytest.raises(Exception):
            IDMAResult(rule_outcome="none", change_standing="none")  # missing reasoning

    def test_list_fields_default_empty_and_coerce(self):
        result = IDMAResult(rule_outcome="none", change_standing="none", reasoning="r", missing=None, done="SPEAK ran")
        assert result.rule_requirements == []
        assert result.missing == []
        assert not hasattr(result, "done")  # an older prompt's done is dropped
        assert IDMAResult(rule_outcome="none", change_standing="none", reasoning="r", missing="  ").missing == []

    def test_cca_fields_are_gone_and_dropped(self):
        """An older (stale-locale) prompt that still asks for the CCA fields: they are dropped, not kept."""
        result = IDMAResult(
            rule_outcome="none",
            change_standing="none",
            reasoning="r",
            k_eff=2.0,
            correlation_risk=0.3,
            phase="healthy",
            fragility_flag=False,
            intervention_recommendation="x",
        )
        for name in ("k_eff", "correlation_risk", "phase", "fragility_flag", "sources_identified",
                     "correlation_factors", "intervention_recommendation"):
            assert name not in IDMAResult.model_fields
            assert not hasattr(result, name)
