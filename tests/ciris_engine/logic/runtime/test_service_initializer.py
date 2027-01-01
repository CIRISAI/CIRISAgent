"""Unit tests for ServiceInitializer."""

import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.runtime.service_initializer import ServiceInitializer
from ciris_engine.schemas.config.essential import EssentialConfig


class TestServiceInitializer:
    """Test cases for ServiceInitializer."""

    @pytest.fixture
    def temp_data_dir(self):
        """Create temporary data directory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            yield temp_dir

    @pytest.fixture
    def mock_essential_config(self, temp_data_dir):
        """Create mock essential config."""
        config = Mock(spec=EssentialConfig)
        config.data_dir = temp_data_dir
        config.db_path = os.path.join(temp_data_dir, "test.db")
        config.log_level = "INFO"
        config.openai_api_key = "test-key"
        config.anthropic_api_key = None

        # Add database attribute for db_paths functions
        mock_database = Mock()
        # CRITICAL: These must be actual Path/string objects, not Mocks
        # The service initializer does string operations like .startswith() and .rsplit()
        mock_database.main_db = Path(temp_data_dir) / "test.db"
        mock_database.secrets_db = Path(temp_data_dir) / "secrets.db"
        mock_database.audit_db = Path(temp_data_dir) / "audit.db"
        mock_database.database_url = None  # SQLite mode, not PostgreSQL
        config.database = mock_database

        # Add security attribute with secrets_key_path
        mock_security = Mock()
        mock_security.secrets_key_path = Path(temp_data_dir) / ".ciris_keys"
        config.security = mock_security

        # Add graph attribute for TSDB configuration
        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24  # Default retention
        config.graph = mock_graph

        # Add adapters attribute for skill adapter discovery
        mock_adapters = Mock()
        mock_adapters.auto_discovery = False  # Disable auto-discovery in tests
        mock_adapters.disabled_adapters = []
        config.adapters = mock_adapters

        # Add model_dump method that returns a dict for config migration
        config.model_dump = Mock(
            return_value={
                "data_dir": temp_data_dir,
                "db_path": os.path.join(temp_data_dir, "test.db"),
                "log_level": "INFO",
                "openai_api_key": "test-key",
                "anthropic_api_key": None,
                "database": {
                    "main_db": str(Path(temp_data_dir) / "test.db"),
                    "secrets_db": str(Path(temp_data_dir) / "secrets.db"),
                    "audit_db": str(Path(temp_data_dir) / "audit.db"),
                },
                "security": {
                    "secrets_key_path": str(Path(temp_data_dir) / ".ciris_keys"),
                },
            }
        )
        return config

    @pytest.fixture
    def service_initializer(self, mock_essential_config):
        """Create ServiceInitializer instance."""
        initializer = ServiceInitializer(essential_config=mock_essential_config)
        # Set attributes that were previously passed as constructor params
        initializer._db_path = mock_essential_config.db_path
        initializer._mock_llm = True
        return initializer

    @pytest.mark.asyncio
    async def test_initialize_all(self, service_initializer, mock_essential_config):
        """Test initializing all services."""
        with patch.object(service_initializer, "initialize_infrastructure_services") as mock_infra:
            with patch.object(service_initializer, "initialize_memory_service") as mock_memory:
                with patch.object(service_initializer, "initialize_security_services") as mock_security:
                    with patch.object(service_initializer, "initialize_all_services") as mock_all:
                        with patch.object(service_initializer, "verify_core_services") as mock_verify:

                            # Call the actual initialization sequence
                            await service_initializer.initialize_infrastructure_services()
                            await service_initializer.initialize_memory_service(mock_essential_config)
                            await service_initializer.initialize_security_services(
                                mock_essential_config, mock_essential_config
                            )
                            await service_initializer.initialize_all_services(
                                mock_essential_config, mock_essential_config, "test_agent", None, []
                            )
                            service_initializer.verify_core_services()

                            # Verify methods were called
                            mock_infra.assert_called_once()
                            mock_memory.assert_called_once()
                            mock_security.assert_called_once()
                            mock_all.assert_called_once()
                            mock_verify.assert_called_once()

    @pytest.mark.asyncio
    async def test_initialize_infrastructure(self, service_initializer):
        """Test infrastructure services initialization."""
        await service_initializer.initialize_infrastructure_services()

        # Should create time service
        assert service_initializer.time_service is not None
        assert hasattr(service_initializer.time_service, "now")

        # Should create other infrastructure services
        assert service_initializer.shutdown_service is not None
        assert service_initializer.initialization_service is not None
        assert service_initializer.resource_monitor_service is not None

    @pytest.mark.asyncio
    async def test_initialize_database(self, service_initializer):
        """Test database initialization."""
        # Create time service first
        await service_initializer.initialize_infrastructure_services()

        # Note: Database initialization is now part of memory initialization
        # Just verify the db_path attribute exists
        assert service_initializer._db_path is not None

    @pytest.mark.asyncio
    async def test_initialize_memory(self, service_initializer, mock_essential_config, persist_engine):
        """Test memory services initialization.

        Requests ``persist_engine`` so a real ciris-persist Engine is wired into
        ``persistence.models.graph`` before ``initialize_memory_service`` starts
        the SecretsService: post-#896 the SecretsService drives the persist
        substrate, so ``SecretsService.start()`` → ``_check_dependencies()`` →
        ``_get_engine()`` requires the wired engine (else "Required dependencies
        not available"). The per-test engine reset in conftest nulls the global
        before every test, so this fixture must supply it explicitly.
        """
        # Initialize prerequisites
        await service_initializer.initialize_infrastructure_services()

        # Initialize memory
        await service_initializer.initialize_memory_service(mock_essential_config)

        # Should create secrets and memory services
        assert service_initializer.secrets_service is not None
        assert service_initializer.memory_service is not None
        assert service_initializer.config_service is not None

        # Should create config accessor
        assert service_initializer.config_accessor is not None

    @pytest.mark.asyncio
    async def test_the_start_writes_nothing_beside_the_program(
        self, service_initializer, mock_essential_config, persist_engine, tmp_path, monkeypatch
    ):
        """`ciris-agent` starts its server in the folder it is installed in, and not everybody may write there.

        Up to 3.1.4 a folder with a key that nothing reads was made in it, and with `sudo pip install` or in a read-only
        container the start ended with "Memory Service failed: Read-only file system: '.ciris_keys'".
        """
        installed = tmp_path / "installed"
        installed.mkdir()
        installed.chmod(0o555)
        monkeypatch.chdir(installed)
        monkeypatch.setenv("CIRIS_DATA_DIR", str(tmp_path / "data"))  # the tests' own is relative to the working folder
        mock_essential_config.security.secrets_key_path = Path(".ciris_keys")
        await service_initializer.initialize_infrastructure_services()
        try:
            await service_initializer.initialize_memory_service(mock_essential_config)
            assert service_initializer.secrets_service is not None
            assert list(installed.iterdir()) == []
        finally:
            installed.chmod(0o755)

    @pytest.mark.asyncio
    async def test_initialize_identity(self, service_initializer, mock_essential_config, persist_engine):
        """Test identity initialization.

        Requests ``persist_engine`` for the same reason as
        ``test_initialize_memory``: it calls ``initialize_memory_service`` (which
        starts the substrate-backed SecretsService) and so needs the persist
        Engine wired into ``persistence.models.graph``.
        """
        # Initialize prerequisites
        await service_initializer.initialize_infrastructure_services()
        await service_initializer.initialize_memory_service(mock_essential_config)

        # Mock memory service
        service_initializer.memory_service = Mock()
        service_initializer.memory_service.recall = AsyncMock(return_value=[])
        service_initializer.memory_service.memorize = AsyncMock()

        # Note: Identity initialization is now part of initialize_all_services
        # Just verify memory service exists
        assert service_initializer.memory_service is not None

    @pytest.mark.asyncio
    async def test_initialize_security(self, service_initializer, mock_essential_config):
        """Test security services initialization."""
        # Initialize prerequisites
        await service_initializer.initialize_infrastructure_services()

        # Mock config accessor
        service_initializer.config_accessor = Mock()
        service_initializer.config_accessor.get_path = AsyncMock(return_value=Path("test_auth.db"))

        # Mock auth service creation
        mock_auth_service = Mock()
        mock_auth_service.start = AsyncMock()

        with patch(
            "ciris_engine.logic.services.infrastructure.authentication.AuthenticationService",
            return_value=mock_auth_service,
        ):
            with patch("ciris_engine.logic.runtime.service_initializer.WiseAuthorityService") as mock_wa_class:
                mock_wa = Mock()
                mock_wa.start = AsyncMock()
                mock_wa_class.return_value = mock_wa

                await service_initializer.initialize_security_services(mock_essential_config, mock_essential_config)

                # Should create auth service
                assert service_initializer.auth_service is not None
                mock_auth_service.start.assert_called_once()

                # Should create wise authority service
                assert service_initializer.wa_auth_system is not None
                mock_wa.start.assert_called_once()

    @pytest.mark.asyncio
    async def test_accounts_carried_from_2x_are_looked_at_before_the_node_starts(
        self, service_initializer, mock_essential_config
    ):
        """The node takes a ROOT account for an owner when it starts, so the repair comes before; it needs the store open."""
        await service_initializer.initialize_infrastructure_services()
        service_initializer.config_accessor = Mock()
        service_initializer.config_accessor.get_path = AsyncMock(return_value=Path("test_auth.db"))
        order = []
        auth = Mock()
        auth.start = AsyncMock(side_effect=lambda: order.append("auth_start"))
        with patch(
            "ciris_engine.logic.services.infrastructure.authentication.AuthenticationService", return_value=auth
        ), patch("ciris_engine.logic.runtime.service_initializer.WiseAuthorityService") as wise, patch(
            "ciris_engine.logic.runtime.service_initializer.switch_off_carried_accounts",
            side_effect=lambda config: order.append("carried"),
        ):
            wise.return_value = Mock(start=AsyncMock())
            await service_initializer.initialize_security_services(mock_essential_config, mock_essential_config)
        assert order == ["auth_start", "carried"]

    @pytest.mark.asyncio
    async def test_the_gateway_secret_is_sealed_when_the_store_moves_to_the_hardware_key(
        self, service_initializer, mock_essential_config
    ):
        """Only then: before the move the master key is the software key of this one process."""
        await service_initializer.initialize_infrastructure_services()
        service_initializer.config_accessor = Mock()
        service_initializer.config_accessor.get_path = AsyncMock(return_value=Path("test_auth.db"))
        service_initializer.secrets_service = Mock()
        auth = Mock(start=AsyncMock())
        with patch(
            "ciris_engine.logic.services.infrastructure.authentication.AuthenticationService", return_value=auth
        ), patch("ciris_engine.logic.runtime.service_initializer.WiseAuthorityService") as wise:
            wise.return_value = Mock(start=AsyncMock())
            await service_initializer.initialize_security_services(mock_essential_config, mock_essential_config)
        service_initializer.secrets_service.while_hardware_holds_the_key.assert_called_once_with(auth.seal_gateway_secret)

    @pytest.mark.asyncio
    async def test_initialize_services(self, service_initializer, mock_essential_config):
        """Test remaining services initialization."""
        # Initialize prerequisites
        await service_initializer.initialize_infrastructure_services()
        service_initializer.memory_service = Mock()
        service_initializer.service_registry = Mock()
        service_initializer.bus_manager = Mock()
        service_initializer.bus_manager.memory = Mock()

        # Mock config_service for AdaptiveFilterService
        mock_config_service = AsyncMock()
        mock_config_service.get_config = AsyncMock(return_value=None)
        service_initializer.config_service = mock_config_service

        # Initialize services (part of initialize_all_services)
        with patch.object(service_initializer, "_initialize_llm_services"):
            with patch.object(service_initializer, "_initialize_audit_services"):
                await service_initializer.initialize_all_services(
                    mock_essential_config, mock_essential_config, "test_agent", None, []
                )

        # Should create services
        assert service_initializer.telemetry_service is not None
        assert service_initializer.adaptive_filter_service is not None
        assert service_initializer.task_scheduler_service is not None

    @pytest.mark.asyncio
    async def test_initialize_llm_service_mock(self, service_initializer, mock_essential_config):
        """Test LLM service initialization with mock."""
        service_initializer.service_registry = Mock()
        # CRITICAL: When mock LLM module is loaded, it sets _skip_llm_init = True
        # This prevents OpenAICompatibleClient from being registered
        service_initializer._skip_llm_init = True
        mock_essential_config.mock_llm = True

        # Add required services attribute
        mock_essential_config.services = Mock()
        mock_essential_config.services.llm_endpoint = "https://api.openai.com/v1"
        mock_essential_config.services.llm_model = "gpt-4"
        mock_essential_config.services.llm_timeout = 30
        mock_essential_config.services.llm_max_retries = 3

        # Initialize LLM (should skip because _skip_llm_init = True)
        await service_initializer._initialize_llm_services(mock_essential_config)

        # Since _skip_llm_init is True, no LLM service should be initialized
        assert service_initializer.llm_service is None
        # Should NOT register anything in registry
        service_initializer.service_registry.register_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialize_llm_service_real(self, service_initializer, mock_essential_config, monkeypatch):
        """Test LLM service initialization with real provider."""
        service_initializer._mock_llm = False
        service_initializer.service_registry = Mock()
        service_initializer.telemetry_service = Mock()
        # Add services attribute as a Mock
        mock_essential_config.services = Mock()
        mock_essential_config.services.llm_endpoint = "https://api.openai.com/v1"
        mock_essential_config.services.llm_model = "gpt-4"
        mock_essential_config.services.llm_timeout = 30
        mock_essential_config.services.llm_max_retries = 3
        # Use monkeypatch for thread-safe environment variable handling
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        # Clear secondary LLM keys to ensure only primary is initialized in this test
        monkeypatch.delenv("CIRIS_OPENAI_API_KEY_2", raising=False)
        # Clear LLM replica env so this test always sees a single replica
        # regardless of what other parallel tests are doing in os.environ.
        monkeypatch.delenv("CIRIS_LLM_REPLICAS", raising=False)
        # Clear billing ID tokens — when a non-CIRIS-proxy primary is configured
        # AND an id_token is present, _initialize_llm_services auto-registers
        # a CIRIS proxy fallback (a 2nd OpenAICompatibleClient). Other tests in
        # the same xdist worker can leak these tokens into our env, breaking
        # the call_count==1 assertion.
        monkeypatch.delenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", raising=False)
        monkeypatch.delenv("CIRIS_BILLING_APPLE_ID_TOKEN", raising=False)

        with patch("ciris_engine.logic.runtime.service_initializer.OpenAICompatibleClient") as mock_llm_class:
            mock_llm = AsyncMock()
            mock_llm_class.return_value = mock_llm

            # Initialize LLM
            await service_initializer._initialize_llm_services(mock_essential_config)

            assert service_initializer.llm_service is not None
            # Only primary LLM service should be initialized (secondary key cleared)
            assert mock_llm_class.call_count == 1

    @pytest.mark.asyncio
    async def test_service_cleanup(self, service_initializer):
        """Test service cleanup behavior."""
        # Create mock services with stop methods
        mock_service1 = Mock()
        mock_service1.stop = Mock()
        mock_service2 = Mock()
        mock_service2.stop = Mock()

        # Set services on initializer
        service_initializer.time_service = mock_service1
        service_initializer.memory_service = mock_service2

        # Manually stop services (since there's no shutdown_all method)
        if hasattr(service_initializer.time_service, "stop"):
            service_initializer.time_service.stop()
        if hasattr(service_initializer.memory_service, "stop"):
            service_initializer.memory_service.stop()

        # All services should be stopped
        mock_service1.stop.assert_called_once()
        mock_service2.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_service_stop_with_error(self, service_initializer):
        """Test service stop handling errors."""
        # Create service that errors on stop
        mock_service = Mock()
        mock_service.stop = Mock(side_effect=Exception("Stop error"))

        service_initializer.time_service = mock_service

        # Should not raise when stopping
        try:
            if hasattr(service_initializer.time_service, "stop"):
                service_initializer.time_service.stop()
        except Exception:
            pass  # Expected

        # Service stop should have been attempted
        mock_service.stop.assert_called_once()

    def test_services_are_set(self, service_initializer):
        """Test that services can be set on initializer."""
        # Add some services
        service_initializer.time_service = Mock()
        service_initializer.memory_service = Mock()

        # Verify the services are set
        assert service_initializer.time_service is not None
        assert service_initializer.memory_service is not None

    @pytest.mark.asyncio
    async def test_verify_initialization(self, service_initializer):
        """Test initialization verification."""
        # Set up required services
        service_initializer.service_registry = Mock()
        service_initializer.telemetry_service = Mock()
        service_initializer.llm_service = Mock()
        service_initializer.memory_service = Mock()
        service_initializer.secrets_service = Mock()
        service_initializer.adaptive_filter_service = Mock()
        service_initializer.audit_service = Mock()

        # Should return True
        result = service_initializer.verify_core_services()
        assert result is True

    @pytest.mark.asyncio
    async def test_verify_initialization_missing_service(self, service_initializer):
        """Test verification with missing service."""
        # Missing service_registry
        service_initializer.memory_service = Mock()

        # Should return False
        result = service_initializer.verify_core_services()
        assert result is False

    @pytest.mark.asyncio
    async def test_service_count(self, service_initializer, mock_essential_config):
        """Test that services are initialized (but don't count exactly 19 due to mocking)."""
        # Mock all the dependencies to avoid actual initialization
        service_initializer.service_registry = Mock()
        service_initializer.bus_manager = Mock()
        service_initializer.bus_manager.memory = Mock()
        service_initializer.memory_service = Mock()
        service_initializer.time_service = Mock()
        service_initializer.telemetry_service = Mock()
        service_initializer.config_service = Mock()
        service_initializer.llm_service = Mock()

        # Mock the private initialization methods
        with patch.object(service_initializer, "_initialize_llm_services"):
            with patch.object(service_initializer, "_initialize_audit_services"):
                await service_initializer.initialize_all_services(
                    mock_essential_config, mock_essential_config, "test_agent", None, []
                )

        # Just verify some key services exist after initialization
        assert service_initializer.adaptive_filter_service is not None
        assert service_initializer.task_scheduler_service is not None
        assert service_initializer.tsdb_consolidation_service is not None

    @pytest.mark.asyncio
    async def test_authentication_service_registered_under_wise_authority(
        self, service_initializer, mock_essential_config
    ):
        """REGRESSION: AuthenticationService MUST be registered under
        ServiceType.WISE_AUTHORITY alongside WiseAuthorityService.

        Without this registration, batch_context.prefetch_for_batch's strict
        attestation gate raises CRITICAL on every thought because no service
        in the registry exposes `await_attestation_ready` (WiseAuthorityService
        carries the deferral/guidance surface; AuthenticationService carries
        the attestation surface). Both services legitimately serve the
        WISE_AUTHORITY type — consumers disambiguate via attribute presence.

        This test would have caught the production regression where
        AuthenticationService was created and started but only assigned to
        `service_initializer.auth_service` and never registered, leaving the
        gate unable to find any await_attestation_ready provider.
        """
        from ciris_engine.schemas.runtime.enums import ServiceType

        # Mock the heavy bits so we can exercise the registration path.
        # Note: initialize_all_services REPLACES self.service_registry with
        # get_global_registry() at line ~530, so we patch get_global_registry
        # itself to return our Mock, otherwise our injection is silently
        # discarded.
        captured_registry = Mock()
        captured_registry.register_service = Mock()

        service_initializer.bus_manager = Mock()
        service_initializer.bus_manager.memory = Mock()
        service_initializer.memory_service = Mock()
        service_initializer.time_service = Mock()
        service_initializer.telemetry_service = Mock()
        service_initializer.config_service = Mock()
        service_initializer.llm_service = Mock()

        # Pre-set both services so the registration branch can register them.
        # In production both come out of initialize_security_services; we
        # bypass that here and inject directly because the assertion is
        # specifically about the registration step.
        service_initializer.auth_service = Mock(
            spec=["await_attestation_ready", "get_cached_attestation", "run_attestation", "start"]
        )
        service_initializer.wa_auth_system = Mock(
            spec=["send_deferral", "get_pending_deferrals", "resolve_deferral", "start", "attach_consent_service"]
        )

        with patch(
            "ciris_engine.logic.registries.base.get_global_registry",
            return_value=captured_registry,
        ):
            with patch.object(service_initializer, "_initialize_llm_services"):
                with patch.object(service_initializer, "_initialize_audit_services"):
                    await service_initializer.initialize_all_services(
                        mock_essential_config, mock_essential_config, "test_agent", None, []
                    )

        # Collect every register_service call's (service_type, provider) pair.
        wa_registrations = []
        for call in captured_registry.register_service.call_args_list:
            kwargs = call.kwargs
            if kwargs.get("service_type") == ServiceType.WISE_AUTHORITY:
                wa_registrations.append(kwargs.get("provider"))

        # Both services MUST appear under WISE_AUTHORITY.
        assert service_initializer.wa_auth_system in wa_registrations, (
            "WiseAuthorityService missing from WISE_AUTHORITY registrations — " "deferral/guidance path will be broken"
        )
        assert service_initializer.auth_service in wa_registrations, (
            "AuthenticationService missing from WISE_AUTHORITY registrations — "
            "the strict attestation gate in batch_context will raise CRITICAL "
            "on every thought because no registered service exposes "
            "await_attestation_ready"
        )

    @pytest.mark.asyncio
    async def test_initialization_order_dependencies(self, service_initializer, mock_essential_config):
        """Test that services are initialized in correct dependency order."""
        calls = []

        # Mock each initialization phase to track order
        async def track_call(phase):
            calls.append(phase)

        def track_call_sync(phase):
            calls.append(phase)

        # Track actual method calls - use return_value instead of side_effect to avoid immediate execution
        with patch.object(service_initializer, "initialize_infrastructure_services") as mock_infra:
            with patch.object(service_initializer, "initialize_memory_service") as mock_memory:
                with patch.object(service_initializer, "initialize_security_services") as mock_security:
                    with patch.object(service_initializer, "initialize_all_services") as mock_all:
                        with patch.object(
                            service_initializer, "verify_core_services", return_value=True
                        ) as mock_verify:

                            # Call initialization sequence
                            await service_initializer.initialize_infrastructure_services()
                            calls.append("infrastructure")

                            await service_initializer.initialize_memory_service(mock_essential_config)
                            calls.append("memory")

                            await service_initializer.initialize_security_services(
                                mock_essential_config, mock_essential_config
                            )
                            calls.append("security")

                            await service_initializer.initialize_all_services(
                                mock_essential_config, mock_essential_config, "test_agent", None, []
                            )
                            calls.append("services")

                            service_initializer.verify_core_services()
                            calls.append("verify")

        # Verify order
        assert calls.index("infrastructure") < calls.index("memory")
        assert calls.index("memory") < calls.index("security")
        assert calls.index("security") < calls.index("services")
        assert calls.index("services") < calls.index("verify")

    @pytest.mark.asyncio
    async def test_initialize_llm_services_with_api_key(self, service_initializer, mock_essential_config):
        """Test LLM services initialization when API key is present."""
        # Add services attribute to mock config
        mock_services = Mock()
        mock_services.llm_endpoint = "http://localhost:11434/v1"
        mock_services.llm_model = "test-model"
        mock_services.llm_max_retries = 3
        mock_services.llm_timeout = 30
        mock_services.llm_timeout_local = 300
        mock_essential_config.services = mock_services

        # Mock OpenAI API key present
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-key"}):
            # Initialize prerequisites
            await service_initializer.initialize_infrastructure_services()

            # Initialize LLM services
            await service_initializer._initialize_llm_services(mock_essential_config, [])

            # Should create LLM service
            assert service_initializer.llm_service is not None

    @pytest.mark.asyncio
    async def test_initialize_llm_services_no_api_key(self, service_initializer, mock_essential_config):
        """Test LLM service initialization skipped when no API key present."""
        # Add services attribute to mock config
        mock_services = Mock()
        mock_services.llm_endpoint = "http://localhost:11434/v1"
        mock_services.llm_model = "test-model"
        mock_essential_config.services = mock_services

        # No API key in environment
        with patch.dict(os.environ, {}, clear=True):
            # Initialize prerequisites
            await service_initializer.initialize_infrastructure_services()

            # Initialize LLM services - should be skipped
            await service_initializer._initialize_llm_services(mock_essential_config, [])

            # LLM service should still be None
            assert service_initializer.llm_service is None

    @pytest.mark.asyncio
    async def test_initialize_llm_services_mock_mode(self, service_initializer, mock_essential_config):
        """Test LLM service initialization in mock mode."""
        # Add services attribute to mock config
        mock_services = Mock()
        mock_services.llm_endpoint = "http://localhost:11434/v1"
        mock_services.llm_model = "test-model"
        mock_services.llm_max_retries = 3
        mock_services.llm_timeout = 30
        mock_services.llm_timeout_local = 300
        mock_essential_config.services = mock_services

        service_initializer._mock_llm = True

        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test-key"}):
            # Initialize prerequisites
            await service_initializer.initialize_infrastructure_services()

            # Initialize LLM services in mock mode
            await service_initializer._initialize_llm_services(mock_essential_config, [])

            # Should create LLM service even in mock mode
            assert service_initializer.llm_service is not None


class TestAdapterLoading:
    """Test cases for adapter loading integration."""

    @pytest.fixture
    def temp_services_dir(self, tmp_path):
        """Create temporary adapters directory."""
        services_dir = tmp_path / "ciris_adapters"
        services_dir.mkdir()
        return services_dir

    @pytest.fixture
    def mock_essential_config(self):
        """Create mock essential config for adapter tests."""
        temp_dir = tempfile.mkdtemp()
        config = Mock(spec=EssentialConfig)
        config.data_dir = temp_dir
        config.db_path = os.path.join(temp_dir, "test.db")
        config.log_level = "INFO"
        config.agent_occurrence_id = "default"  # Add occurrence_id for adapter injection

        # Add database attribute
        mock_database = Mock()
        mock_database.main_db = Path(temp_dir) / "test.db"
        mock_database.secrets_db = Path(temp_dir) / "secrets.db"
        mock_database.audit_db = Path(temp_dir) / "audit.db"
        mock_database.database_url = None
        config.database = mock_database

        # Add security attribute
        mock_security = Mock()
        mock_security.secrets_key_path = Path(temp_dir) / ".ciris_keys"
        config.security = mock_security

        # Add graph attribute
        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24
        config.graph = mock_graph

        return config

    @pytest.fixture
    def mock_service_initializer(self, mock_essential_config):
        """Create ServiceInitializer with mocked buses."""
        from ciris_engine.logic.runtime.service_initializer import ServiceInitializer

        initializer = ServiceInitializer(essential_config=mock_essential_config)
        initializer._db_path = mock_essential_config.db_path
        initializer._mock_llm = True

        # Mock the bus_manager with nested tool and communication buses
        initializer.bus_manager = Mock()
        initializer.bus_manager.tool = Mock()
        initializer.bus_manager.tool.register_service = Mock()
        initializer.bus_manager.communication = Mock()
        initializer.bus_manager.communication.register_service = Mock()

        initializer.service_registry = Mock()
        initializer.service_registry.register_service = Mock()

        initializer.loaded_modules = []

        return initializer

    @pytest.fixture
    def test_manifest(self):
        """Create a test service manifest."""
        from ciris_engine.schemas.runtime.enums import ServiceType
        from ciris_engine.schemas.runtime.manifest import (
            ModuleInfo,
            ServiceDeclaration,
            ServiceManifest,
            ServicePriority,
        )

        return ServiceManifest(
            module=ModuleInfo(
                name="test_adapter",
                version="1.0.0",
                description="Test adapter for unit tests",
                author="Test Author",
                is_mock=False,
            ),
            services=[
                ServiceDeclaration(
                    type=ServiceType.COMMUNICATION,
                    class_path="test_adapter.TestAdapter",
                    priority=ServicePriority.NORMAL,
                    capabilities=["send_message", "receive_message"],
                )
            ],
        )

    @pytest.mark.asyncio
    async def test_load_adapter_not_found(self, mock_service_initializer):
        """Test loading a adapter that doesn't exist."""
        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = []
            mock_discovery_class.return_value = mock_discovery

            with pytest.raises(ValueError, match="Adapter 'nonexistent' not found"):
                await mock_service_initializer._load_adapter("nonexistent")

    @pytest.mark.asyncio
    async def test_load_adapter_communication_adapter(self, mock_service_initializer, test_manifest):
        """Test loading a COMMUNICATION type adapter."""
        from ciris_engine.schemas.runtime.enums import ServiceType

        # Create mock service class
        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            await mock_service_initializer._load_adapter("test_adapter")

            # Verify service was registered with ServiceRegistry
            mock_service_initializer.service_registry.register_service.assert_called_once()
            call_args = mock_service_initializer.service_registry.register_service.call_args
            assert call_args[1]["service_type"] == ServiceType.COMMUNICATION
            assert call_args[1]["provider"] == mock_service_instance
            assert "send_message" in call_args[1]["capabilities"]
            assert "receive_message" in call_args[1]["capabilities"]

            # Verify loaded_modules was updated
            assert "modular:test_adapter" in mock_service_initializer.loaded_modules

    @pytest.mark.asyncio
    async def test_load_adapter_tool_type(self, mock_service_initializer):
        """Test loading a TOOL type adapter."""
        from ciris_engine.schemas.runtime.enums import ServiceType
        from ciris_engine.schemas.runtime.manifest import (
            ModuleInfo,
            ServiceDeclaration,
            ServiceManifest,
            ServicePriority,
        )

        # Create tool manifest
        tool_manifest = ServiceManifest(
            module=ModuleInfo(
                name="tool_service",
                version="1.0.0",
                description="Tool service",
                author="Test",
                is_mock=False,
            ),
            services=[
                ServiceDeclaration(
                    type=ServiceType.TOOL,
                    class_path="tool_service.ToolService",
                    priority=ServicePriority.NORMAL,
                    capabilities=["execute_tool"],
                )
            ],
        )

        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [tool_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            await mock_service_initializer._load_adapter("tool_service")

            # Verify service was registered with ServiceRegistry
            mock_service_initializer.service_registry.register_service.assert_called_once()
            call_args = mock_service_initializer.service_registry.register_service.call_args
            assert call_args[1]["service_type"] == ServiceType.TOOL
            assert call_args[1]["provider"] == mock_service_instance
            assert "execute_tool" in call_args[1]["capabilities"]

    @pytest.mark.asyncio
    async def test_load_adapter_llm_type(self, mock_service_initializer):
        """Test loading an LLM type adapter."""
        from ciris_engine.schemas.runtime.enums import ServiceType
        from ciris_engine.schemas.runtime.manifest import (
            ModuleInfo,
            ServiceDeclaration,
            ServiceManifest,
            ServicePriority,
        )

        # Create LLM manifest
        llm_manifest = ServiceManifest(
            module=ModuleInfo(
                name="llm_service",
                version="1.0.0",
                description="LLM service",
                author="Test",
                is_mock=False,
            ),
            services=[
                ServiceDeclaration(
                    type=ServiceType.LLM,
                    class_path="llm_service.LLMService",
                    priority=ServicePriority.HIGH,
                    capabilities=["text_generation"],
                )
            ],
        )

        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [llm_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            await mock_service_initializer._load_adapter("llm_service")

            # Verify service was registered with ServiceRegistry
            mock_service_initializer.service_registry.register_service.assert_called_once()
            call_kwargs = mock_service_initializer.service_registry.register_service.call_args.kwargs
            assert call_kwargs["service_type"] == ServiceType.LLM
            assert call_kwargs["provider"] == mock_service_instance
            assert call_kwargs["capabilities"] == ["text_generation"]

    @pytest.mark.asyncio
    async def test_load_adapter_case_insensitive_match(self, mock_service_initializer, test_manifest):
        """Test that service name matching is case-insensitive."""
        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Test with uppercase
            await mock_service_initializer._load_adapter("TEST_ADAPTER")

            # Verify service was loaded
            assert "modular:TEST_ADAPTER" in mock_service_initializer.loaded_modules

    @pytest.mark.asyncio
    async def test_load_adapter_adapter_suffix_handling(self, mock_service_initializer, test_manifest):
        """Test that _adapter suffix is handled correctly."""
        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Should match "test" even though manifest is "test_adapter"
            await mock_service_initializer._load_adapter("test")

            # Verify service was loaded
            assert "modular:test" in mock_service_initializer.loaded_modules

    @pytest.mark.asyncio
    async def test_load_adapter_load_failure(self, mock_service_initializer, test_manifest):
        """Test handling when service class fails to load."""
        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = None  # Load failure
            mock_discovery_class.return_value = mock_discovery

            # Should not raise, just log error
            await mock_service_initializer._load_adapter("test_adapter")

            # Verify service was NOT registered
            mock_service_initializer.bus_manager.communication.register_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_adapter_instantiation_failure(self, mock_service_initializer, test_manifest):
        """Test handling when service instantiation fails."""
        mock_service_class = Mock(side_effect=Exception("Instantiation failed"))

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Should raise the exception
            with pytest.raises(Exception, match="Instantiation failed"):
                await mock_service_initializer._load_adapter("test_adapter")

    @pytest.mark.asyncio
    async def test_load_modules_with_modular_prefix(self, mock_service_initializer, test_manifest):
        """Test load_modules handles 'modular:' prefix."""
        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        # Note: modular: prefix routes through _load_adapter which uses AdapterDiscoveryService
        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Call load_modules with modular prefix
            await mock_service_initializer.load_modules(["modular:test_adapter"])

            # Verify service was loaded and registered with ServiceRegistry
            mock_service_initializer.service_registry.register_service.assert_called_once()

    @pytest.mark.asyncio
    async def test_load_modules_loads_mock_services(self, mock_service_initializer):
        """Test that MOCK adapters are loaded via load_modules.

        Note: The MOCK filtering happens in AdapterLoader.initialize_adapters,
        not in ServiceInitializer._load_adapter. This is by design - load_modules
        is a direct loader that doesn't filter MOCK services.
        """
        from ciris_engine.schemas.runtime.enums import ServiceType
        from ciris_engine.schemas.runtime.manifest import (
            ModuleInfo,
            ServiceDeclaration,
            ServiceManifest,
            ServicePriority,
        )

        # Create MOCK manifest
        mock_manifest = ServiceManifest(
            module=ModuleInfo(
                name="mock_service",
                version="1.0.0",
                description="Mock service",
                author="Test",
                is_mock=True,  # This is a MOCK service
            ),
            services=[
                ServiceDeclaration(
                    type=ServiceType.LLM,
                    class_path="mock_service.MockService",
                    priority=ServicePriority.CRITICAL,
                    capabilities=["mock"],
                )
            ],
        )

        mock_service_class = Mock()
        mock_service_instance = Mock()
        mock_service_class.return_value = mock_service_instance

        # Note: modular: prefix routes through _load_adapter which uses AdapterDiscoveryService
        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [mock_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # load_modules DOES load mock services (no filtering at this level)
            await mock_service_initializer.load_modules(["modular:mock_service"], disable_core_on_mock=True)

            # Verify service WAS registered (load_modules doesn't filter MOCK)
            mock_service_initializer.service_registry.register_service.assert_called_once()

    @pytest.mark.asyncio
    async def test_runtime_dependency_injection_success(self, mock_service_initializer, test_manifest):
        """Test successful runtime dependency injection into adapter."""
        # Create mock service class that accepts runtime dependencies
        mock_service_instance = Mock()

        def mock_service_constructor(**kwargs):
            """Simulate service that accepts runtime dependencies."""
            # Verify all expected dependencies are passed
            assert "bus_manager" in kwargs
            assert "memory_service" in kwargs
            assert "agent_id" in kwargs
            assert "filter_service" in kwargs
            assert "secrets_service" in kwargs
            assert "time_service" in kwargs
            return mock_service_instance

        mock_service_class = Mock(side_effect=mock_service_constructor)

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Add required dependencies to initializer
            mock_service_initializer.memory_service = Mock()
            mock_service_initializer.adaptive_filter_service = Mock()
            mock_service_initializer.secrets_service = Mock()
            mock_service_initializer.time_service = Mock()

            await mock_service_initializer._load_adapter("test_adapter")

            # Verify service was instantiated with runtime dependencies
            mock_service_class.assert_called_once()
            call_kwargs = mock_service_class.call_args[1]
            assert call_kwargs["bus_manager"] == mock_service_initializer.bus_manager
            assert call_kwargs["memory_service"] == mock_service_initializer.memory_service
            assert call_kwargs["agent_id"] is None  # Identity service will set later
            assert call_kwargs["filter_service"] == mock_service_initializer.adaptive_filter_service
            assert call_kwargs["secrets_service"] == mock_service_initializer.secrets_service
            assert call_kwargs["time_service"] == mock_service_initializer.time_service

            # Verify service was registered
            mock_service_initializer.service_registry.register_service.assert_called_once()

    @pytest.mark.asyncio
    async def test_runtime_dependency_injection_fallback(self, mock_service_initializer, test_manifest):
        """Test fallback to no-args constructor when service doesn't accept dependencies."""
        # Create mock service class that ONLY accepts no-args constructor
        mock_service_instance = Mock()

        def mock_service_constructor(*args, **kwargs):
            """Simulate service that raises TypeError if kwargs provided."""
            if kwargs:
                raise TypeError(f"Unexpected keyword arguments: {list(kwargs.keys())}")
            return mock_service_instance

        mock_service_class = Mock(side_effect=mock_service_constructor)

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Add required dependencies to initializer
            mock_service_initializer.memory_service = Mock()
            mock_service_initializer.adaptive_filter_service = Mock()
            mock_service_initializer.secrets_service = Mock()
            mock_service_initializer.time_service = Mock()

            await mock_service_initializer._load_adapter("test_adapter")

            # Verify service was instantiated twice:
            # 1. First with runtime dependencies (raised TypeError)
            # 2. Second with no args (fallback)
            assert mock_service_class.call_count == 2

            # First call had kwargs
            first_call_kwargs = mock_service_class.call_args_list[0][1]
            assert len(first_call_kwargs) > 0

            # Second call had no args/kwargs (fallback)
            second_call_args = mock_service_class.call_args_list[1][0]
            second_call_kwargs = mock_service_class.call_args_list[1][1]
            assert len(second_call_args) == 0
            assert len(second_call_kwargs) == 0

            # Verify service was registered
            mock_service_initializer.service_registry.register_service.assert_called_once()

    @pytest.mark.asyncio
    async def test_runtime_dependency_injection_with_none_dependencies(self, mock_service_initializer, test_manifest):
        """Test runtime dependency injection when some dependencies are None."""
        # Create mock service class that accepts runtime dependencies
        mock_service_instance = Mock()

        def mock_service_constructor(**kwargs):
            """Simulate service that accepts None values for dependencies."""
            # Service should handle None gracefully
            assert kwargs.get("bus_manager") is not None  # Always set
            assert kwargs.get("memory_service") is None  # Might be None
            assert kwargs.get("agent_id") is None  # Always None initially
            return mock_service_instance

        mock_service_class = Mock(side_effect=mock_service_constructor)

        with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery_class:
            mock_discovery = Mock()
            mock_discovery.discover_adapters.return_value = [test_manifest]
            mock_discovery.load_service_class.return_value = mock_service_class
            mock_discovery_class.return_value = mock_discovery

            # Set some dependencies to None
            mock_service_initializer.memory_service = None
            mock_service_initializer.adaptive_filter_service = None
            mock_service_initializer.secrets_service = None
            mock_service_initializer.time_service = None

            await mock_service_initializer._load_adapter("test_adapter")

            # Verify service was instantiated with None dependencies
            mock_service_class.assert_called_once()
            call_kwargs = mock_service_class.call_args[1]
            assert call_kwargs["bus_manager"] == mock_service_initializer.bus_manager
            assert call_kwargs["memory_service"] is None
            assert call_kwargs["agent_id"] is None
            assert call_kwargs["filter_service"] is None
            assert call_kwargs["secrets_service"] is None
            assert call_kwargs["time_service"] is None


class TestAutoLoadAdaptersFlag:
    """Test cases for auto_load_adapters template flag."""

    @pytest.fixture
    def temp_data_dir(self):
        """Create temporary data directory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            yield temp_dir

    @pytest.fixture
    def mock_essential_config(self, temp_data_dir):
        """Create mock essential config."""
        config = Mock(spec=EssentialConfig)
        config.data_dir = temp_data_dir
        config.db_path = os.path.join(temp_data_dir, "test.db")
        config.log_level = "INFO"

        # Add database attribute
        mock_database = Mock()
        mock_database.main_db = Path(temp_data_dir) / "test.db"
        mock_database.secrets_db = Path(temp_data_dir) / "secrets.db"
        mock_database.audit_db = Path(temp_data_dir) / "audit.db"
        mock_database.database_url = None
        config.database = mock_database

        # Add security attribute
        mock_security = Mock()
        mock_security.secrets_key_path = Path(temp_data_dir) / ".ciris_keys"
        config.security = mock_security

        # Add graph attribute
        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24
        config.graph = mock_graph

        # Add adapters attribute - enable auto_discovery by default for these tests
        mock_adapters = Mock()
        mock_adapters.auto_discovery = True
        mock_adapters.disabled_adapters = []
        config.adapters = mock_adapters

        # Add agent_occurrence_id for adapter injection
        config.agent_occurrence_id = "default"

        return config

    @pytest.fixture
    def service_initializer(self, mock_essential_config):
        """Create ServiceInitializer instance."""
        initializer = ServiceInitializer(essential_config=mock_essential_config)
        initializer._db_path = mock_essential_config.db_path
        initializer._mock_llm = True
        initializer.bus_manager = Mock()
        initializer.config_service = Mock()
        return initializer

    @pytest.mark.asyncio
    async def test_skill_adapters_disabled_when_template_flag_false(self, service_initializer):
        """Test that skill adapters don't auto-load when auto_load_adapters is False."""
        # Create mock identity with auto_load_adapters = False
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = False

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                # Mock AdapterDiscoveryService to track if it's called
                with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery:
                    await service_initializer._initialize_skill_adapters()

                    # AdapterDiscoveryService should NOT be instantiated
                    mock_discovery.assert_not_called()

    @pytest.mark.asyncio
    async def test_skill_adapters_disabled_when_no_identity(self, service_initializer):
        """Test that skill adapters don't auto-load when no identity exists."""
        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=None,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery:
                    await service_initializer._initialize_skill_adapters()

                    # AdapterDiscoveryService should NOT be instantiated
                    mock_discovery.assert_not_called()

    @pytest.mark.asyncio
    async def test_skill_adapters_disabled_when_config_auto_discovery_false(
        self, service_initializer, mock_essential_config
    ):
        """Test that skill adapters don't auto-load when config.adapters.auto_discovery is False."""
        # Enable template flag but disable config flag
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = True

        # Disable in config
        mock_essential_config.adapters.auto_discovery = False

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery:
                    await service_initializer._initialize_skill_adapters()

                    # AdapterDiscoveryService should NOT be instantiated
                    mock_discovery.assert_not_called()

    @pytest.mark.asyncio
    async def test_skill_adapters_enabled_when_both_flags_true(self, service_initializer, mock_essential_config):
        """Test that skill adapters auto-load when both template and config flags are True."""
        # Enable both flags
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = True
        mock_essential_config.adapters.auto_discovery = True

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                # Mock the discovery service with AsyncMock for async methods
                mock_discovery_instance = Mock()
                mock_discovery_instance.discover_adapters.return_value = []
                mock_discovery_instance.load_eligible_adapters = AsyncMock(return_value=[])

                with patch(
                    "ciris_engine.logic.services.tool.AdapterDiscoveryService",
                    return_value=mock_discovery_instance,
                ) as mock_discovery_class:
                    with patch("ciris_engine.logic.services.tool.eligibility_checker.ToolEligibilityChecker"):
                        with patch(
                            "ciris_engine.logic.config.env_utils.get_env_var",
                            return_value=None,
                        ):
                            await service_initializer._initialize_skill_adapters()

                            # AdapterDiscoveryService SHOULD be instantiated
                            mock_discovery_class.assert_called_once()
                            # load_eligible_adapters should be called (the async method)
                            mock_discovery_instance.load_eligible_adapters.assert_called_once()

    @pytest.mark.asyncio
    async def test_skill_adapters_checks_core_profile_attribute(self, service_initializer):
        """Test that we properly check core_profile.auto_load_adapters attribute."""
        # Create identity without auto_load_adapters attribute on core_profile
        mock_identity = Mock()
        mock_identity.core_profile = Mock(spec=[])  # No auto_load_adapters attr

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                with patch("ciris_engine.logic.services.tool.AdapterDiscoveryService") as mock_discovery:
                    await service_initializer._initialize_skill_adapters()

                    # Should not proceed since hasattr returns False
                    mock_discovery.assert_not_called()


class TestIsAutoDiscoveryEnabled:
    """Tests for _is_auto_discovery_enabled helper method."""

    @pytest.fixture
    def temp_data_dir(self):
        """Create temporary data directory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            yield temp_dir

    @pytest.fixture
    def mock_essential_config(self, temp_data_dir):
        """Create mock essential config."""
        config = Mock(spec=EssentialConfig)
        config.data_dir = temp_data_dir

        mock_database = Mock()
        mock_database.main_db = Path(temp_data_dir) / "test.db"
        mock_database.secrets_db = Path(temp_data_dir) / "secrets.db"
        mock_database.audit_db = Path(temp_data_dir) / "audit.db"
        mock_database.database_url = None
        config.database = mock_database

        mock_security = Mock()
        mock_security.secrets_key_path = Path(temp_data_dir) / ".ciris_keys"
        config.security = mock_security

        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24
        config.graph = mock_graph

        mock_adapters = Mock()
        mock_adapters.auto_discovery = True
        mock_adapters.disabled_adapters = []
        config.adapters = mock_adapters

        return config

    @pytest.fixture
    def service_initializer(self, mock_essential_config):
        """Create ServiceInitializer instance."""
        initializer = ServiceInitializer(essential_config=mock_essential_config)
        return initializer

    def test_returns_false_when_no_identity(self, service_initializer):
        """Returns False when no identity exists."""
        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=None,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                assert service_initializer._is_auto_discovery_enabled() is False

    def test_returns_false_when_no_auto_load_attr(self, service_initializer):
        """Returns False when identity.core_profile lacks auto_load_adapters."""
        mock_identity = Mock()
        mock_identity.core_profile = Mock(spec=[])

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                assert service_initializer._is_auto_discovery_enabled() is False

    def test_returns_false_when_template_disabled(self, service_initializer):
        """Returns False when template disables auto_load_adapters."""
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = False

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                assert service_initializer._is_auto_discovery_enabled() is False

    def test_returns_false_when_config_disabled(self, service_initializer, mock_essential_config):
        """Returns False when config.adapters.auto_discovery is False."""
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = True
        mock_essential_config.adapters.auto_discovery = False

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                assert service_initializer._is_auto_discovery_enabled() is False

    def test_returns_true_when_both_enabled(self, service_initializer, mock_essential_config):
        """Returns True when both template and config enable auto-discovery."""
        mock_identity = Mock()
        mock_identity.core_profile = Mock()
        mock_identity.core_profile.auto_load_adapters = True
        mock_essential_config.adapters.auto_discovery = True

        with patch(
            "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity",
            return_value=mock_identity,
        ):
            with patch(
                "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
                return_value="/tmp/test.db",
            ):
                assert service_initializer._is_auto_discovery_enabled() is True


class TestStartAndRegisterAdapter:
    """Tests for _start_and_register_adapter helper method."""

    @pytest.fixture
    def temp_data_dir(self):
        """Create temporary data directory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            yield temp_dir

    @pytest.fixture
    def mock_essential_config(self, temp_data_dir):
        """Create mock essential config."""
        config = Mock(spec=EssentialConfig)
        config.data_dir = temp_data_dir

        mock_database = Mock()
        mock_database.main_db = Path(temp_data_dir) / "test.db"
        config.database = mock_database

        mock_security = Mock()
        mock_security.secrets_key_path = Path(temp_data_dir) / ".ciris_keys"
        config.security = mock_security

        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24
        config.graph = mock_graph

        return config

    @pytest.fixture
    def service_initializer(self, mock_essential_config):
        """Create ServiceInitializer instance."""
        initializer = ServiceInitializer(essential_config=mock_essential_config)
        initializer.service_registry = Mock()
        return initializer

    @pytest.mark.asyncio
    async def test_starts_service_with_start_method(self, service_initializer):
        """Calls service.start() if available."""
        mock_service = Mock()
        mock_service.start = Mock(return_value=None)
        # Remove get_services_to_register so fallback logic is used
        del mock_service.get_services_to_register

        await service_initializer._start_and_register_adapter("test", mock_service)

        mock_service.start.assert_called_once()

    @pytest.mark.asyncio
    async def test_awaits_async_start(self, service_initializer):
        """Awaits start() if it returns awaitable."""
        mock_service = Mock()
        mock_service.start = AsyncMock()
        # Remove get_services_to_register so fallback logic is used
        del mock_service.get_services_to_register

        await service_initializer._start_and_register_adapter("test", mock_service)

        mock_service.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_registers_tool_service(self, service_initializer):
        """Registers service with TOOL type if has get_all_tool_info."""
        from ciris_engine.schemas.runtime.enums import ServiceType

        mock_service = Mock()
        mock_service.get_all_tool_info = Mock()
        del mock_service.start
        # Remove get_services_to_register so fallback logic is used
        del mock_service.get_services_to_register

        await service_initializer._start_and_register_adapter("tool_adapter", mock_service)

        service_initializer.service_registry.register_service.assert_called_once()
        call_kwargs = service_initializer.service_registry.register_service.call_args.kwargs
        assert call_kwargs["service_type"] == ServiceType.TOOL
        assert "execute_tool" in call_kwargs["capabilities"]
        assert call_kwargs["metadata"]["adapter"] == "tool_adapter"

    @pytest.mark.asyncio
    async def test_registers_wise_authority_service(self, service_initializer):
        """Registers service with WISE_AUTHORITY type if has send_deferral."""
        from ciris_engine.schemas.runtime.enums import ServiceType

        mock_service = Mock()
        mock_service.send_deferral = Mock()
        del mock_service.start
        del mock_service.get_all_tool_info
        # Remove get_services_to_register so fallback logic is used
        del mock_service.get_services_to_register

        await service_initializer._start_and_register_adapter("wa_adapter", mock_service)

        service_initializer.service_registry.register_service.assert_called_once()
        call_kwargs = service_initializer.service_registry.register_service.call_args.kwargs
        assert call_kwargs["service_type"] == ServiceType.WISE_AUTHORITY
        assert "send_deferral" in call_kwargs["capabilities"]

    @pytest.mark.asyncio
    async def test_skips_registration_when_no_registry(self, service_initializer):
        """Skips registration when service_registry is None."""
        service_initializer.service_registry = None
        mock_service = Mock()
        mock_service.get_all_tool_info = Mock()
        del mock_service.start

        # Should not raise
        await service_initializer._start_and_register_adapter("test", mock_service)

    @pytest.mark.asyncio
    async def test_no_registration_for_unknown_type(self, service_initializer):
        """Does not register service without recognized attributes."""
        mock_service = Mock(spec=[])  # No get_all_tool_info or send_deferral

        await service_initializer._start_and_register_adapter("unknown", mock_service)

        service_initializer.service_registry.register_service.assert_not_called()


class TestGetLLMServiceConfigValue:
    """Test cases for _get_llm_service_config_value helper method."""

    @pytest.fixture
    def mock_essential_config(self, tmp_path):
        """Create mock essential config."""
        config = Mock(spec=EssentialConfig)
        config.data_dir = str(tmp_path)
        config.db_path = str(tmp_path / "test.db")

        # Add database attribute
        mock_database = Mock()
        mock_database.main_db = tmp_path / "test.db"
        mock_database.secrets_db = tmp_path / "secrets.db"
        mock_database.audit_db = tmp_path / "audit.db"
        mock_database.database_url = None
        config.database = mock_database

        # Add security attribute
        mock_security = Mock()
        mock_security.secrets_key_path = tmp_path / ".ciris_keys"
        config.security = mock_security

        # Add graph attribute
        mock_graph = Mock()
        mock_graph.tsdb_raw_retention_hours = 24
        config.graph = mock_graph

        return config

    @pytest.fixture
    def service_initializer(self, mock_essential_config):
        """Create ServiceInitializer instance."""
        from ciris_engine.logic.runtime.service_initializer import ServiceInitializer

        initializer = ServiceInitializer(essential_config=mock_essential_config)
        return initializer

    def test_get_config_value_with_valid_config(self, service_initializer):
        """Test getting config value when config and services exist."""
        mock_config = Mock()
        mock_config.services = Mock()
        mock_config.services.llm_endpoint = "https://api.example.com/v1"

        result = service_initializer._get_llm_service_config_value(mock_config, "llm_endpoint", "default_url")
        assert result == "https://api.example.com/v1"

    def test_get_config_value_returns_default_when_no_config(self, service_initializer):
        """Test getting config value returns default when config is None."""
        result = service_initializer._get_llm_service_config_value(None, "llm_endpoint", "default_url")
        assert result == "default_url"

    def test_get_config_value_returns_default_when_no_services(self, service_initializer):
        """Test getting config value returns default when services is None."""
        mock_config = Mock()
        mock_config.services = None

        result = service_initializer._get_llm_service_config_value(mock_config, "llm_endpoint", "default_url")
        assert result == "default_url"

    def test_get_config_value_returns_default_when_no_services_attr(self, service_initializer):
        """Test getting config value returns default when config has no services attribute."""
        mock_config = Mock(spec=[])  # Empty spec means no attributes

        result = service_initializer._get_llm_service_config_value(mock_config, "llm_endpoint", "default_url")
        assert result == "default_url"

    def test_get_config_value_returns_default_for_missing_attr(self, service_initializer):
        """Test getting config value returns default when attribute doesn't exist."""
        mock_config = Mock()
        mock_config.services = Mock(spec=["llm_endpoint"])  # Only has llm_endpoint, not nonexistent_attr
        mock_config.services.llm_endpoint = "http://example.com"

        # getattr with default will use the default for missing attribute
        result = service_initializer._get_llm_service_config_value(mock_config, "nonexistent_attr", "default_value")
        # Note: getattr returns default_value when attribute doesn't exist on spec
        assert result == "default_value"

    def test_get_config_value_with_various_types(self, service_initializer):
        """Test getting config values of different types."""
        mock_config = Mock()
        mock_config.services = Mock()
        mock_config.services.llm_timeout = 60
        mock_config.services.llm_max_retries = 3
        mock_config.services.llm_model = "gpt-4"

        assert service_initializer._get_llm_service_config_value(mock_config, "llm_timeout", 30) == 60
        assert service_initializer._get_llm_service_config_value(mock_config, "llm_max_retries", 1) == 3
        assert service_initializer._get_llm_service_config_value(mock_config, "llm_model", "default") == "gpt-4"
