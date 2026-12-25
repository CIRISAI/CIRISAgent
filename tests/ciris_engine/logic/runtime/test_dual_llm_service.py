"""
Test dual LLM service initialization with CIRIS_OPENAI_API_KEY_2.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.registries.base import Priority
from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.schemas.runtime.enums import ServiceType


@pytest.fixture
def mock_config():
    """Create mock config with LLM settings."""
    config = Mock()
    config.services = Mock()
    config.services.llm_endpoint = "https://api.openai.com/v1"
    config.services.llm_model = "gpt-4o-mini"
    config.services.llm_timeout = 30
    config.services.llm_max_retries = 3
    config.security = Mock()
    config.security.audit_retention_days = 90
    config.database = Mock()
    config.database.graph_db = ":memory:"
    config.database.audit_db = ":memory:"
    config.database.runtime_db = ":memory:"
    config.mock_llm = False  # Explicitly disable mock LLM
    return config


@pytest.fixture
def mock_service_registry():
    """Create mock service registry."""
    registry = Mock()
    registry.register_global = Mock()
    registry.register_service = Mock()
    registry.get_service = Mock(return_value=None)
    return registry


@pytest.fixture
def mock_time_service():
    """Create mock time service."""
    time_service = Mock()
    time_service.now = Mock()
    return time_service


@pytest.fixture
def service_initializer(mock_config, mock_service_registry, mock_time_service):
    """Create service initializer with mocks."""
    initializer = ServiceInitializer(essential_config=mock_config)
    initializer.service_registry = mock_service_registry
    initializer.time_service = mock_time_service
    initializer.telemetry_service = Mock()
    initializer.config = mock_config  # Store config for _initialize_llm_services
    initializer._skip_llm_init = False  # Ensure LLM initialization is not skipped
    initializer._modules_to_load = []  # Ensure no mock_llm module is in the list
    return initializer


class TestDualLLMService:
    """Test dual LLM service initialization."""

    @pytest.mark.asyncio
    async def test_single_llm_service_without_second_key(self, service_initializer, mock_service_registry, monkeypatch):
        """Test that only one LLM service is created when CIRIS_OPENAI_API_KEY_2 is not set."""
        # Use monkeypatch for thread-safe environment variable handling
        # Clear any env vars that could affect provider detection
        monkeypatch.delenv("CIRIS_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("NEXT_PUBLIC_API_BASE_URL", raising=False)
        monkeypatch.delenv("CIRIS_MOBILE_LOCAL_LLM_ENABLED", raising=False)
        # Clear billing tokens to prevent CIRIS proxy JWT auth path
        monkeypatch.delenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", raising=False)
        monkeypatch.delenv("CIRIS_BILLING_APPLE_ID_TOKEN", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key-1")
        monkeypatch.delenv("CIRIS_OPENAI_API_KEY_2", raising=False)

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as MockLLMClient:
            mock_llm_instance = AsyncMock()
            MockLLMClient.return_value = mock_llm_instance

            await service_initializer._initialize_llm_services(service_initializer.config)

            # Should create only one LLM service
            assert MockLLMClient.call_count == 1

            # Should register only one service
            assert mock_service_registry.register_service.call_count == 1

            # Check registration details
            call_args = mock_service_registry.register_service.call_args
            assert call_args.kwargs["service_type"] == ServiceType.LLM
            assert call_args.kwargs["priority"] == Priority.HIGH
            assert call_args.kwargs["metadata"]["provider"] == "openai"

    @pytest.mark.asyncio
    async def test_dual_llm_service_with_second_key(self, service_initializer, mock_service_registry, monkeypatch):
        """Test that two LLM services are created when CIRIS_OPENAI_API_KEY_2 is set."""
        # Use monkeypatch for thread-safe environment variable handling
        # Clear any env vars that could affect provider detection
        monkeypatch.delenv("CIRIS_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("NEXT_PUBLIC_API_BASE_URL", raising=False)
        monkeypatch.delenv("CIRIS_MOBILE_LOCAL_LLM_ENABLED", raising=False)
        # Clear billing tokens to prevent CIRIS proxy JWT auth path
        monkeypatch.delenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", raising=False)
        monkeypatch.delenv("CIRIS_BILLING_APPLE_ID_TOKEN", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key-1")
        monkeypatch.setenv("CIRIS_OPENAI_API_KEY_2", "test-api-key-2")
        monkeypatch.setenv("CIRIS_OPENAI_API_BASE_2", "https://api.lambda.ai/v1")
        monkeypatch.setenv("CIRIS_OPENAI_MODEL_NAME_2", "llama-model")

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as MockLLMClient:
            mock_llm_instance = AsyncMock()
            MockLLMClient.return_value = mock_llm_instance

            await service_initializer._initialize_llm_services(service_initializer.config)

            # Should create two LLM services
            assert MockLLMClient.call_count == 2

            # Should register two services
            assert mock_service_registry.register_service.call_count == 2

            # Check first registration (primary)
            first_call = mock_service_registry.register_service.call_args_list[0]
            assert first_call.kwargs["service_type"] == ServiceType.LLM
            assert first_call.kwargs["priority"] == Priority.HIGH
            assert first_call.kwargs["metadata"]["provider"] == "openai"

            # Check second registration (secondary)
            second_call = mock_service_registry.register_service.call_args_list[1]
            assert second_call.kwargs["service_type"] == ServiceType.LLM
            assert second_call.kwargs["priority"] == Priority.NORMAL  # Lower priority
            assert second_call.kwargs["metadata"]["provider"] == "openai_secondary"
            assert second_call.kwargs["metadata"]["model"] == "llama-model"
            assert second_call.kwargs["metadata"]["base_url"] == "https://api.lambda.ai/v1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "primary, rank",
        [
            ("https://llm01.ciris-services-1.ai/v1", Priority.HIGH),  # the same service in another region
            ("https://api.openai.com/v1", Priority.NORMAL),  # somebody's own provider
        ],
    )
    async def test_the_hosted_service_is_a_backup_except_beside_itself(
        self, service_initializer, mock_service_registry, monkeypatch, primary, rank
    ):
        """Two regions of CIRIS's hosted AI share one rank, so the quicker one answers."""
        for name in ("CIRIS_LLM_PROVIDER", "LLM_PROVIDER", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv("CIRIS_MOBILE_LOCAL_LLM_ENABLED", raising=False)
        monkeypatch.delenv("CIRIS_SERVICES_DISABLED", raising=False)
        monkeypatch.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "token-of-today")
        monkeypatch.setenv("OPENAI_API_BASE", primary)
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key-1")
        monkeypatch.setenv("CIRIS_OPENAI_API_BASE_2", "https://llm01.ciris-services-eu-1.com/v1")

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as MockLLMClient:
            MockLLMClient.return_value = AsyncMock()
            await service_initializer._initialize_llm_services(service_initializer.config)

        registered = [call.kwargs for call in mock_service_registry.register_service.call_args_list]
        assert registered[0]["priority"] == Priority.HIGH
        assert [r["priority"] for r in registered if r["metadata"]["provider"] == "openai_secondary"] == [rank]

    @pytest.mark.asyncio
    async def test_second_llm_config_from_env(self, service_initializer, monkeypatch):
        """Test that second LLM configuration is correctly loaded from environment."""
        # Use monkeypatch for thread-safe environment variable handling
        # Clear any env vars that could affect provider detection
        monkeypatch.delenv("CIRIS_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("NEXT_PUBLIC_API_BASE_URL", raising=False)
        monkeypatch.delenv("CIRIS_MOBILE_LOCAL_LLM_ENABLED", raising=False)
        # Clear billing tokens to prevent CIRIS proxy JWT auth path
        monkeypatch.delenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", raising=False)
        monkeypatch.delenv("CIRIS_BILLING_APPLE_ID_TOKEN", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key-1")
        monkeypatch.setenv("CIRIS_OPENAI_API_KEY_2", "test-api-key-2")
        monkeypatch.setenv("CIRIS_OPENAI_API_BASE_2", "https://custom.api.com/v1")
        monkeypatch.setenv("CIRIS_OPENAI_MODEL_NAME_2", "custom-model")
        monkeypatch.delenv("CIRIS_LLM_TIMEOUT", raising=False)
        monkeypatch.delenv("CIRIS_LLM_BUDGET_PROFILE", raising=False)

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as MockLLMClient:
            mock_llm_instance = AsyncMock()
            MockLLMClient.return_value = mock_llm_instance

            await service_initializer._initialize_llm_services(service_initializer.config)

            # Check second LLM client was created with correct config
            second_call = MockLLMClient.call_args_list[1]
            # OpenAICompatibleClient is called with keyword arguments
            second_config = second_call.kwargs["config"]

            assert second_config.api_key == "test-api-key-2"
            assert second_config.base_url == "https://custom.api.com/v1"
            assert second_config.model_name == "custom-model"
            # From the LLM budget profile, not services.llm_timeout (#1186): a cloud URL is REMOTE.
            from ciris_engine.schemas.config.llm_budget import REMOTE_PROFILE

            assert second_config.timeout_seconds == int(REMOTE_PROFILE.llm_http_timeout_s)
            assert second_config.max_retries == 3  # From primary config

    @pytest.mark.asyncio
    async def test_both_services_started(self, service_initializer, monkeypatch):
        """Test that both LLM services are properly started."""
        # Use monkeypatch for thread-safe environment variable handling
        # Clear any env vars that could affect provider detection
        monkeypatch.delenv("CIRIS_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("NEXT_PUBLIC_API_BASE_URL", raising=False)
        monkeypatch.delenv("CIRIS_MOBILE_LOCAL_LLM_ENABLED", raising=False)
        # Clear billing tokens to prevent CIRIS proxy JWT auth path
        monkeypatch.delenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", raising=False)
        monkeypatch.delenv("CIRIS_BILLING_APPLE_ID_TOKEN", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key-1")
        monkeypatch.setenv("CIRIS_OPENAI_API_KEY_2", "test-api-key-2")

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as MockLLMClient:
            # Track all created instances - use side_effect function to avoid
            # StopIteration when list is exhausted (Python 3.12+ RuntimeError)
            created_instances: list[AsyncMock] = []

            def create_mock_instance(*args, **kwargs):
                instance = AsyncMock()
                created_instances.append(instance)
                return instance

            MockLLMClient.side_effect = create_mock_instance

            await service_initializer._initialize_llm_services(service_initializer.config)

            # Should have created at least 2 services (primary and secondary)
            assert len(created_instances) >= 2, f"Expected at least 2 LLM instances, got {len(created_instances)}"

            # All created services should be started
            for i, instance in enumerate(created_instances):
                instance.start.assert_called_once(), f"Instance {i} was not started"
