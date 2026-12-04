"""
Tests for DMA Orchestrator.

This module tests the DMAOrchestrator. The first pass (the next design, RATCHET stages-next.m4) runs:
- Ethical PDMA (the weighing: ethics, realism, scope), always
- IDMA (the rules' outcome and the record), concurrently, REQUIRED when configured
CSDMA and DSDMA are constructed but not called.

And the ActionSelectionPDMA that runs after them.

Test coverage includes:
- Concurrent execution of PDMA and IDMA
- Error handling and retry logic
- Circuit breaker protection
- Action selection with enhanced DMA inputs

Fixtures are shared via conftest.py for reusability across support tests.
"""

from unittest.mock import MagicMock, patch

import pytest

from ciris_engine.logic.processors.support.dma_orchestrator import DMAOrchestrator
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult, CSDMAResult, DSDMAResult, EthicalDMAResult, IDMAResult
from ciris_engine.schemas.processors.core import DMAResults
from ciris_engine.schemas.processors.dma import InitialDMAResults
from ciris_engine.schemas.runtime.enums import HandlerActionType

# Test Class


class TestDMAOrchestrator:
    """Test suite for DMAOrchestrator."""

    # Initialization Tests

    def test_initialization(self, dma_orchestrator):
        """Test that DMAOrchestrator initializes correctly with all dependencies."""
        assert dma_orchestrator.ethical_pdma_evaluator is not None
        assert dma_orchestrator.csdma_evaluator is not None
        assert dma_orchestrator.dsdma is not None
        assert dma_orchestrator.action_selection_pdma_evaluator is not None
        assert dma_orchestrator.time_service is not None
        # REMOTE budget profile (#1186): 90s x 2 attempts
        assert dma_orchestrator.retry_limit == 2
        assert dma_orchestrator.timeout_seconds == 90.0

    def test_circuit_breakers_initialized(self, dma_orchestrator):
        """Test that circuit breakers are initialized for all DMA types."""
        assert "ethical_pdma" in dma_orchestrator._circuit_breakers
        assert "csdma" in dma_orchestrator._circuit_breakers
        assert "dsdma" in dma_orchestrator._circuit_breakers

    def test_initialization_without_dsdma(
        self,
        mock_ethical_pdma,
        mock_csdma,
        mock_action_selection_pdma,
        mock_time_service,
        mock_app_config,
    ):
        """Test initialization without DSDMA doesn't create dsdma circuit breaker."""
        orchestrator = DMAOrchestrator(
            ethical_pdma_evaluator=mock_ethical_pdma,
            csdma_evaluator=mock_csdma,
            dsdma=None,  # No DSDMA
            action_selection_pdma_evaluator=mock_action_selection_pdma,
            time_service=mock_time_service,
            app_config=mock_app_config,
        )

        assert "dsdma" not in orchestrator._circuit_breakers

    # run_initial_dmas Tests

    @staticmethod
    def _by_name(**results):
        """A run_dma_with_retries side effect answering by the run_* function's name (run_pdma, run_idma, ...)."""

        async def side_effect(func, *args, **kwargs):
            outcome = results[func.__name__]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return side_effect

    @staticmethod
    def _with_idma(orchestrator):
        """Configure an IDMA evaluator (and its breaker) as the constructor does when one is passed."""
        from ciris_engine.logic.registries.circuit_breaker import CircuitBreaker

        orchestrator.idma_evaluator = MagicMock()
        orchestrator._circuit_breakers["idma"] = CircuitBreaker("idma")
        return orchestrator.idma_evaluator

    @staticmethod
    def _idma_result():
        return IDMAResult(rule_outcome="none", change_standing="none", available=["the request"], reasoning="r")

    @pytest.mark.asyncio
    async def test_run_initial_dmas_success(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """Without IDMA configured: PDMA alone runs; CSDMA and DSDMA are not called and are None."""
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result)

            result = await dma_orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)

            assert isinstance(result, InitialDMAResults)
            assert result.ethical_pdma == sample_ethical_result
            assert result.csdma is None
            assert result.dsdma is None
            assert result.idma is None
            assert [c.args[0].__name__ for c in mock_run.call_args_list] == ["run_pdma"]

    @pytest.mark.asyncio
    async def test_a_low_pdma_score_is_passed_on_and_pdma_is_not_run_again(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """No bounce (Eric, 2026-12-04): a low score is a finding for the drafter. The bounce re-ran PDMA asking
        for an evaluation it would rate higher and kept the highest, replacing "out of scope" with a weighing that
        argued for the request."""
        low = sample_ethical_result.model_copy(update={"domain_alignment": 0.2})
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=low)

            result = await dma_orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)

            assert result.ethical_pdma.domain_alignment == 0.2
            assert result.bounce_summary is None
            assert [c.args[0].__name__ for c in mock_run.call_args_list] == ["run_pdma"]

    @pytest.mark.asyncio
    async def test_run_initial_dmas_runs_idma_beside_pdma(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """With IDMA configured: PDMA and IDMA run in the first pass, and IDMA is handed no PDMA result."""
        self._with_idma(dma_orchestrator)
        idma = self._idma_result()
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result, run_idma=idma)

            result = await dma_orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)

        assert result.ethical_pdma == sample_ethical_result
        assert result.idma == idma
        assert result.csdma is None and result.dsdma is None
        assert sorted(c.args[0].__name__ for c in mock_run.call_args_list) == ["run_idma", "run_pdma"]
        (idma_call,) = [c for c in mock_run.call_args_list if c.args[0].__name__ == "run_idma"]
        assert idma_call.args[1:] == (dma_orchestrator.idma_evaluator, sample_thought_item, sample_processing_context)
        assert sample_ethical_result not in idma_call.args and sample_ethical_result not in idma_call.kwargs.values()

    @pytest.mark.asyncio
    async def test_run_initial_dmas_idma_is_required_when_configured(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """A configured IDMA that fails fails the step, as PDMA does: no fallback reading."""
        self._with_idma(dma_orchestrator)
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result, run_idma=Exception("IDMA down"))

            with pytest.raises(Exception, match="DMA\\(s\\) failed.*IDMA down"):
                await dma_orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)

    @pytest.mark.asyncio
    async def test_run_initial_dmas_idma_open_breaker_fails_the_step(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        self._with_idma(dma_orchestrator)
        breaker = MagicMock()
        breaker.is_available.return_value = False
        dma_orchestrator._circuit_breakers["idma"] = breaker
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result)

            with pytest.raises(Exception, match="DMA\\(s\\) failed.*IDMA circuit breaker open"):
                await dma_orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)

    @pytest.mark.asyncio
    async def test_run_initial_dmas_without_dsdma_configured(
        self,
        mock_ethical_pdma,
        mock_csdma,
        mock_action_selection_pdma,
        mock_time_service,
        mock_app_config,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
        budget_env,
    ):
        """DSDMA is not called in the first pass, so an orchestrator without one runs (it used to fail fast)."""
        orchestrator = DMAOrchestrator(
            ethical_pdma_evaluator=mock_ethical_pdma,
            csdma_evaluator=mock_csdma,
            dsdma=None,  # No DSDMA
            action_selection_pdma_evaluator=mock_action_selection_pdma,
            time_service=mock_time_service,
            app_config=mock_app_config,
        )
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result)
            result = await orchestrator.run_initial_dmas(sample_thought_item, sample_processing_context)
        assert result.ethical_pdma == sample_ethical_result
        assert result.dsdma is None

    @pytest.mark.asyncio
    async def test_run_initial_dmas_ethical_pdma_failure(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
    ):
        """Test handling of Ethical PDMA failure."""
        self._with_idma(dma_orchestrator)
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=Exception("Ethical PDMA failed"), run_idma=self._idma_result())

            with pytest.raises(Exception, match="DMA\\(s\\) failed"):
                await dma_orchestrator.run_initial_dmas(
                    sample_thought_item,
                    sample_processing_context,
                )

    @pytest.mark.asyncio
    async def test_run_initial_dmas_all_fail(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
    ):
        """Test handling when every first-pass DMA fails."""
        self._with_idma(dma_orchestrator)
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            # All calls raise exceptions
            mock_run.side_effect = Exception("DMA failure")

            with pytest.raises(Exception, match="DMA\\(s\\) failed"):
                await dma_orchestrator.run_initial_dmas(
                    sample_thought_item,
                    sample_processing_context,
                )

    # run_dmas Tests (with circuit breakers)

    @pytest.mark.asyncio
    async def test_run_dmas_with_circuit_breakers_success(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """Test run_dmas with circuit breaker protection: PDMA and IDMA succeed; CSDMA/DSDMA are not called."""
        self._with_idma(dma_orchestrator)
        idma = self._idma_result()
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.side_effect = self._by_name(run_pdma=sample_ethical_result, run_idma=idma)

            result = await dma_orchestrator.run_dmas(
                sample_thought_item,
                sample_processing_context,
            )

            assert isinstance(result, DMAResults)
            assert result.ethical_pdma == sample_ethical_result
            assert result.idma == idma
            assert result.csdma is None
            assert result.dsdma is None
            assert len(result.errors) == 0

    @pytest.mark.asyncio
    async def test_run_dmas_records_circuit_breaker_success(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_ethical_result,
    ):
        """Test that successful DMA execution records success in circuit breaker."""
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:

            async def return_results(*args, **kwargs):
                return sample_ethical_result

            mock_run.side_effect = return_results

            # Get circuit breaker before execution
            cb = dma_orchestrator._circuit_breakers["ethical_pdma"]
            initial_successes = cb.total_successes

            await dma_orchestrator.run_dmas(sample_thought_item, sample_processing_context)

            # Circuit breaker should record success
            assert cb.total_successes > initial_successes

    # run_action_selection Tests

    @pytest.mark.asyncio
    async def test_run_action_selection_success(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_initial_dma_results,
        sample_action_selection_result,
    ):
        """Test successful action selection after DMAs."""
        # Create mock thought from the sample content
        mock_thought = MagicMock()
        mock_thought.thought_id = sample_thought_item.thought_id
        mock_thought.thought_depth = 0

        # Mock identity retrieval
        with patch("ciris_engine.logic.persistence.models.get_identity_for_context") as mock_identity:
            mock_identity_context = MagicMock()
            mock_identity_context.agent_name = "test_agent"
            mock_identity_context.description = "Test agent description"
            mock_identity_context.agent_role = "assistant"
            mock_identity_context.permitted_actions = [
                HandlerActionType.SPEAK,
                HandlerActionType.RECALL,
                HandlerActionType.MEMORIZE,
            ]
            mock_identity.return_value = mock_identity_context

            with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
                mock_run.return_value = sample_action_selection_result

                result = await dma_orchestrator.run_action_selection(
                    sample_thought_item,
                    mock_thought,
                    sample_processing_context,
                    sample_initial_dma_results,
                    "default",
                )

                assert isinstance(result, ActionSelectionDMAResult)
                assert result.selected_action == HandlerActionType.SPEAK
                assert result.rationale == "Best action based on DMA results"
                # No process_thought ran here, so no deadline: static per-try x attempts.
                assert mock_run.call_args.kwargs["deadline"] is None

                # With a thought deadline, ASPDMA spends from it (#1186).
                from ciris_engine.logic.config.llm_budget import Deadline

                deadline = Deadline(50.0)
                sample_thought_item.start_deadline(deadline)
                await dma_orchestrator.run_action_selection(
                    sample_thought_item,
                    mock_thought,
                    sample_processing_context,
                    sample_initial_dma_results,
                    "default",
                )
                assert mock_run.call_args.kwargs["deadline"] is deadline

    @pytest.mark.asyncio
    async def test_run_action_selection_with_conscience_retry(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_initial_dma_results,
    ):
        """Test action selection marks recursive evaluation when conscience retry."""
        # Set conscience retry flag
        sample_processing_context.is_conscience_retry = True

        # Create action result with DEFER
        from ciris_engine.schemas.actions import DeferParams

        action_result = ActionSelectionDMAResult(
            selected_action=HandlerActionType.DEFER,
            action_parameters=DeferParams(reason="Need more information"),
            rationale="Retry after conscience feedback",
        )

        # Create mock thought
        mock_thought = MagicMock()
        mock_thought.thought_id = sample_thought_item.thought_id
        mock_thought.thought_depth = 0

        with patch("ciris_engine.logic.persistence.models.get_identity_for_context") as mock_identity:
            mock_identity_context = MagicMock()
            mock_identity_context.agent_name = "test_agent"
            mock_identity_context.description = "Test agent"
            mock_identity_context.agent_role = "assistant"
            mock_identity_context.permitted_actions = [HandlerActionType.DEFER, HandlerActionType.SPEAK]
            mock_identity.return_value = mock_identity_context

            with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
                mock_run.return_value = action_result

                result = await dma_orchestrator.run_action_selection(
                    sample_thought_item,
                    mock_thought,
                    sample_processing_context,
                    sample_initial_dma_results,
                    "default",
                )

                # Should have called with recursive_evaluation=True
                assert isinstance(result, ActionSelectionDMAResult)

    @pytest.mark.asyncio
    async def test_run_action_selection_unexpected_result_type(
        self,
        dma_orchestrator,
        sample_thought_item,
        sample_processing_context,
        sample_initial_dma_results,
    ):
        """Test that unexpected result type raises TypeError."""
        # Create mock thought
        mock_thought = MagicMock()
        mock_thought.thought_id = sample_thought_item.thought_id
        mock_thought.thought_depth = 0

        with patch("ciris_engine.logic.persistence.models.get_identity_for_context") as mock_identity:
            mock_identity_context = MagicMock()
            mock_identity_context.agent_name = "test_agent"
            mock_identity_context.description = "Test agent"
            mock_identity_context.agent_role = "assistant"
            mock_identity_context.permitted_actions = [HandlerActionType.SPEAK]
            mock_identity.return_value = mock_identity_context

            with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
                # Return wrong type
                mock_run.return_value = {"wrong": "type"}

                with pytest.raises(TypeError, match="Expected ActionSelectionDMAResult"):
                    await dma_orchestrator.run_action_selection(
                        sample_thought_item,
                        mock_thought,
                        sample_processing_context,
                        sample_initial_dma_results,
                        "default",
                    )

    # Configuration Tests

    @staticmethod
    def _build(mock_ethical_pdma, mock_csdma, mock_dsdma, mock_action_selection_pdma, mock_time_service, app_config=None):
        return DMAOrchestrator(
            ethical_pdma_evaluator=mock_ethical_pdma,
            csdma_evaluator=mock_csdma,
            dsdma=mock_dsdma,
            action_selection_pdma_evaluator=mock_action_selection_pdma,
            time_service=mock_time_service,
            app_config=app_config,
        )

    def test_default_config_values(
        self,
        budget_env,
        mock_ethical_pdma,
        mock_csdma,
        mock_dsdma,
        mock_action_selection_pdma,
        mock_time_service,
    ):
        """With no app_config the DMA knobs still come from the budget profile (REMOTE)."""
        orchestrator = self._build(
            mock_ethical_pdma, mock_csdma, mock_dsdma, mock_action_selection_pdma, mock_time_service
        )
        assert orchestrator.retry_limit == 2
        assert orchestrator.timeout_seconds == 90.0

    @pytest.mark.parametrize(
        "env, attempts, per_try",
        [
            ({"CIRIS_LLM_BUDGET_PROFILE": "local"}, 1, 300.0),
            ({"OPENAI_API_BASE": "http://jetson.local:11434/v1"}, 1, 300.0),
            ({"CIRIS_DMA_TIMEOUT": "123"}, 2, 123.0),  # the old env knob still works, via resolve_budget
            ({"CIRIS_DMA_ATTEMPTS": "3"}, 3, 90.0),
        ],
    )
    def test_dma_knobs_follow_the_budget_profile(
        self,
        budget_env,
        env,
        attempts,
        per_try,
        mock_ethical_pdma,
        mock_csdma,
        mock_dsdma,
        mock_action_selection_pdma,
        mock_time_service,
    ):
        budget_env.update(env)
        orchestrator = self._build(
            mock_ethical_pdma, mock_csdma, mock_dsdma, mock_action_selection_pdma, mock_time_service
        )
        assert (orchestrator.retry_limit, orchestrator.timeout_seconds) == (attempts, per_try)

    @pytest.mark.asyncio
    async def test_thought_deadline_is_passed_to_every_dma(self, dma_orchestrator, sample_thought_item):
        """The queue item's deadline reaches run_dma_with_retries for every first-pass DMA (PDMA, IDMA)."""
        from ciris_engine.logic.config.llm_budget import Deadline

        deadline = Deadline(100.0)
        sample_thought_item.start_deadline(deadline)
        self._with_idma(dma_orchestrator)
        with patch("ciris_engine.logic.processors.support.dma_orchestrator.run_dma_with_retries") as mock_run:
            mock_run.return_value = MagicMock()
            await dma_orchestrator.run_dmas(sample_thought_item)
        assert mock_run.call_count == 2
        assert all(c.kwargs["deadline"] is deadline for c in mock_run.call_args_list)

    def test_bounce_item_shares_the_thought_deadline(self, sample_thought_item):
        from ciris_engine.logic.config.llm_budget import Deadline

        deadline = Deadline(100.0)
        sample_thought_item.start_deadline(deadline)
        bounce = DMAOrchestrator._make_bounce_thought_item(sample_thought_item, "preamble")
        assert bounce.deadline is deadline
