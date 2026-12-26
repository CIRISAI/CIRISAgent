"""Tests for initialization_steps.py module."""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def clear_ciris_adapter_env():
    """Clear CIRIS_ADAPTER env var to prevent env fallback from interfering with tests."""
    old_value = os.environ.pop("CIRIS_ADAPTER", None)
    yield
    if old_value is not None:
        os.environ["CIRIS_ADAPTER"] = old_value


class TestInitializeIdentity:
    """Tests for the initialize_identity function."""

    @pytest.mark.asyncio
    async def test_initialize_identity_with_identity_update_flag(self) -> None:
        """Test that identity refresh is called when _identity_update is True."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.essential_config.default_template = "config_default"
        runtime.time_service = MagicMock()
        runtime._identity_update = True
        runtime._template_name = "scout"

        mock_identity_manager = MagicMock()
        mock_identity = MagicMock()
        mock_identity.agent_id = "test_agent"
        mock_identity_manager.initialize_identity = AsyncMock(return_value=mock_identity)
        mock_identity_manager.refresh_identity_from_template = AsyncMock(return_value=True)
        mock_identity_manager.agent_identity = mock_identity

        with patch(
            "ciris_engine.logic.runtime.identity_manager.IdentityManager",
            return_value=mock_identity_manager,
        ), patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            runtime._create_startup_node = AsyncMock()

            await initialize_identity(runtime)

            # Verify refresh was called with correct template
            mock_identity_manager.refresh_identity_from_template.assert_called_once_with(
                template_name="scout",
                updated_by="admin",
            )

    @pytest.mark.asyncio
    async def test_initialize_identity_without_identity_update_flag(self) -> None:
        """Test that identity refresh is NOT called when _identity_update is False."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.time_service = MagicMock()
        runtime._identity_update = False
        runtime._template_name = None

        mock_identity_manager = MagicMock()
        mock_identity = MagicMock()
        mock_identity.agent_id = "test_agent"
        mock_identity_manager.initialize_identity = AsyncMock(return_value=mock_identity)
        mock_identity_manager.refresh_identity_from_template = AsyncMock(return_value=True)

        with patch(
            "ciris_engine.logic.runtime.identity_manager.IdentityManager",
            return_value=mock_identity_manager,
        ), patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            runtime._create_startup_node = AsyncMock()

            await initialize_identity(runtime)

            # Verify refresh was NOT called
            mock_identity_manager.refresh_identity_from_template.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialize_identity_template_fallback_to_config(self) -> None:
        """Test that template_name falls back to config.default_template."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.essential_config.default_template = "config_template"
        runtime.time_service = MagicMock()
        runtime._identity_update = True
        runtime._template_name = None  # Not set via CLI

        mock_identity_manager = MagicMock()
        mock_identity = MagicMock()
        mock_identity.agent_id = "test_agent"
        mock_identity_manager.initialize_identity = AsyncMock(return_value=mock_identity)
        mock_identity_manager.refresh_identity_from_template = AsyncMock(return_value=True)
        mock_identity_manager.agent_identity = mock_identity

        with patch(
            "ciris_engine.logic.runtime.identity_manager.IdentityManager",
            return_value=mock_identity_manager,
        ), patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            runtime._create_startup_node = AsyncMock()

            await initialize_identity(runtime)

            # Verify refresh was called with config template
            mock_identity_manager.refresh_identity_from_template.assert_called_once_with(
                template_name="config_template",
                updated_by="admin",
            )

    @pytest.mark.asyncio
    async def test_initialize_identity_update_failure_raises(self) -> None:
        """Test that identity update failure raises RuntimeError."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.essential_config.default_template = "default"
        runtime.time_service = MagicMock()
        runtime._identity_update = True
        runtime._template_name = "scout"

        mock_identity_manager = MagicMock()
        mock_identity = MagicMock()
        mock_identity.agent_id = "test_agent"
        mock_identity_manager.initialize_identity = AsyncMock(return_value=mock_identity)
        mock_identity_manager.refresh_identity_from_template = AsyncMock(return_value=False)

        with patch(
            "ciris_engine.logic.runtime.identity_manager.IdentityManager",
            return_value=mock_identity_manager,
        ), patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            with pytest.raises(RuntimeError, match="Identity update failed"):
                await initialize_identity(runtime)

    @pytest.mark.asyncio
    async def test_initialize_identity_skips_in_first_run_mode(self) -> None:
        """Test that identity seeding is skipped in first-run mode."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.time_service = MagicMock()

        mock_identity_manager = MagicMock()

        with patch(
            "ciris_engine.logic.runtime.identity_manager.IdentityManager",
            return_value=mock_identity_manager,
        ), patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=True,
        ):
            await initialize_identity(runtime)

            # Verify identity was NOT initialized (first-run mode skips seeding)
            mock_identity_manager.initialize_identity.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialize_identity_no_time_service_raises(self) -> None:
        """Test that missing TimeService raises RuntimeError."""
        from ciris_engine.logic.runtime.initialization_steps import initialize_identity

        runtime = MagicMock()
        runtime.essential_config = MagicMock()
        runtime.time_service = None

        with pytest.raises(RuntimeError, match="TimeService not available"):
            await initialize_identity(runtime)


class TestLoadSavedAdaptersFromGraph:
    """Tests for the load_saved_adapters_from_graph function."""

    @pytest.mark.asyncio
    async def test_load_saved_adapters_skips_in_first_run_mode(self) -> None:
        """Test that saved adapter loading is skipped in first-run mode."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=True,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Should not try to access services
            runtime.service_initializer.config_service.list_configs.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_saved_adapters_skips_without_config_service(self) -> None:
        """Test that saved adapter loading is skipped without config service."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()
        runtime.service_initializer.config_service = None

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Should not fail - just skip

    @pytest.mark.asyncio
    async def test_load_saved_adapters_loads_from_graph(self) -> None:
        """Test that saved adapters are loaded from graph config."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()
        runtime.adapters = []

        # Create mock config nodes with value attribute
        class MockConfigNode:
            def __init__(self, value: str | bool | dict) -> None:
                self.value = value

        mock_config_service = MagicMock()
        mock_config_service.list_configs = AsyncMock(
            return_value={
                "adapter.accord_metrics.type": "ciris_accord_metrics",
                "adapter.accord_metrics.config": {},
                "adapter.accord_metrics.persist": True,
            }
        )
        mock_config_service.get_config = AsyncMock(
            side_effect=lambda key: {
                "adapter.accord_metrics.type": MockConfigNode("ciris_accord_metrics"),
                "adapter.accord_metrics.config": MockConfigNode({"enabled": True, "settings": {}}),
                "adapter.accord_metrics.persist": MockConfigNode(True),
            }.get(key)
        )

        mock_adapter_manager = MagicMock()
        mock_adapter_manager.loaded_adapters = {}
        mock_adapter_manager.load_adapter = AsyncMock(return_value=MagicMock(success=True))

        runtime.service_initializer.config_service = mock_config_service
        # adapter_manager is accessed via runtime_control_service
        mock_runtime_control_service = MagicMock()
        mock_runtime_control_service.adapter_manager = mock_adapter_manager
        runtime.service_initializer.runtime_control_service = mock_runtime_control_service

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Should have called load_adapter
            mock_adapter_manager.load_adapter.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_retired_adapter_type_is_dropped_not_loaded(self) -> None:
        """2.18.0 scouts: a saved ciris_covenant_metrics_<id> entry (renamed in 2.0.2)
        failed to import on every boot. It is dropped, with its keys cleared, not loaded."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()
        runtime.adapters = []

        class MockConfigNode:
            def __init__(self, value: str | bool | dict) -> None:
                self.value = value

        stale = {
            "adapter.ciris_covenant_metrics_8dc8b469.type": "ciris_covenant_metrics",
            "adapter.ciris_covenant_metrics_8dc8b469.config": {},
            "adapter.ciris_covenant_metrics_8dc8b469.persist": True,
        }
        mock_config_service = MagicMock()
        mock_config_service.list_configs = AsyncMock(return_value=stale)
        mock_config_service.get_config = AsyncMock(
            side_effect=lambda key: MockConfigNode(stale[key]) if key in stale else None
        )
        mock_config_service.set_config = AsyncMock()

        mock_adapter_manager = MagicMock()
        mock_adapter_manager.loaded_adapters = {}
        mock_adapter_manager.load_adapter = AsyncMock(return_value=MagicMock(success=True))
        runtime.service_initializer.config_service = mock_config_service
        mock_runtime_control_service = MagicMock()
        mock_runtime_control_service.adapter_manager = mock_adapter_manager
        runtime.service_initializer.runtime_control_service = mock_runtime_control_service

        with patch("ciris_engine.logic.setup.first_run.is_first_run", return_value=False), patch.dict(
            "os.environ", {"CIRIS_ADAPTER": ""}
        ):
            await load_saved_adapters_from_graph(runtime)

        loaded_types = [
            c.args[0] if c.args else c.kwargs.get("adapter_type")
            for c in mock_adapter_manager.load_adapter.call_args_list
        ]
        assert "ciris_covenant_metrics" not in loaded_types
        cleared = {c.args[0] for c in mock_config_service.set_config.call_args_list if c.args and c.args[1] is None}
        assert cleared == set(stale), "every key of the retired entry is cleared"

    @pytest.mark.asyncio
    async def test_load_saved_adapters_skips_already_loaded(self) -> None:
        """Test that already-loaded adapters are skipped."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()

        # Mock an adapter that's already loaded
        mock_adapter = MagicMock()
        mock_adapter.adapter_id = "api"
        runtime.adapters = [mock_adapter]

        mock_config_service = MagicMock()
        mock_config_service.list_configs = AsyncMock(
            return_value={
                "adapter.api.type": "api",
            }
        )

        mock_adapter_manager = MagicMock()
        mock_adapter_manager.loaded_adapters = {}
        mock_adapter_manager.load_adapter = AsyncMock()

        runtime.service_initializer.config_service = mock_config_service
        # adapter_manager is accessed via runtime_control_service
        mock_runtime_control_service = MagicMock()
        mock_runtime_control_service.adapter_manager = mock_adapter_manager
        runtime.service_initializer.runtime_control_service = mock_runtime_control_service

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Should NOT call load_adapter since adapter is already loaded
            mock_adapter_manager.load_adapter.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_saved_adapters_skips_non_persistent(self) -> None:
        """Test that adapters without persist=True are skipped."""
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()
        runtime.adapters = []

        # Create mock config nodes with value attribute
        class MockConfigNode:
            def __init__(self, value: str | bool | dict | None) -> None:
                self.value = value

        mock_config_service = MagicMock()
        mock_config_service.list_configs = AsyncMock(
            return_value={
                "adapter.test_adapter.type": "test_type",
                "adapter.test_adapter.config": {},
                # No persist=True flag
            }
        )
        mock_config_service.get_config = AsyncMock(
            side_effect=lambda key: {
                "adapter.test_adapter.type": MockConfigNode("test_type"),
                "adapter.test_adapter.config": MockConfigNode({"enabled": True}),
                "adapter.test_adapter.persist": None,  # Not persisted
            }.get(key)
        )

        mock_adapter_manager = MagicMock()
        mock_adapter_manager.loaded_adapters = {}
        mock_adapter_manager.load_adapter = AsyncMock(return_value=MagicMock(success=True))

        runtime.service_initializer.config_service = mock_config_service
        mock_runtime_control_service = MagicMock()
        mock_runtime_control_service.adapter_manager = mock_adapter_manager
        runtime.service_initializer.runtime_control_service = mock_runtime_control_service

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Should NOT call load_adapter since persist=False
            mock_adapter_manager.load_adapter.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_saved_adapters_restores_env_vars(self) -> None:
        """An adapter's own settings are there again before it is loaded, and no others."""
        import os

        from ciris_engine.logic.runtime.adapter_manager import RuntimeAdapterManager
        from ciris_engine.logic.runtime.initialization_steps import load_saved_adapters_from_graph

        runtime = MagicMock()
        runtime.adapters = []

        # Clear env var first
        os.environ.pop("CIRIS_LENS_ENDPOINT", None)
        os.environ.pop("SOMEBODY_ELSES_SETTING", None)
        saved = {"CIRIS_LENS_ENDPOINT": "https://lens.test.ai/api/v1", "SOMEBODY_ELSES_SETTING": "x"}

        # Define MockConfigNode inside the test
        # _extract_config_value checks config_node.value, then config_node.value.value
        class MockConfigValue:
            def __init__(self, val: object) -> None:
                self._value = val

            @property
            def value(self) -> object:
                return self._value

        class MockConfigNode:
            def __init__(self, val: object) -> None:
                self.value = MockConfigValue(val)

        mock_config_service = MagicMock()
        mock_config_service.list_configs = AsyncMock(
            return_value={
                "adapter.accord_metrics.type": "ciris_accord_metrics",
                "adapter.accord_metrics.config": {},
                "adapter.accord_metrics.persist": True,
                "adapter.accord_metrics.env_vars": saved,
            }
        )

        def mock_get_config(key: str) -> object:
            configs = {
                "adapter.accord_metrics.type": MockConfigNode("ciris_accord_metrics"),
                "adapter.accord_metrics.config": MockConfigNode({"enabled": True}),
                "adapter.accord_metrics.persist": MockConfigNode(True),
                "adapter.accord_metrics.env_vars": MockConfigNode(saved),
            }
            return configs.get(key)

        mock_config_service.get_config = AsyncMock(side_effect=mock_get_config)

        mock_adapter_manager = MagicMock()
        mock_adapter_manager.loaded_adapters = {}
        mock_adapter_manager.load_adapter = AsyncMock(return_value=MagicMock(success=True))
        own = RuntimeAdapterManager._ADAPTER_SPECIFIC_ENV_MAPS["ciris_accord_metrics"]
        mock_adapter_manager._get_env_map_for_adapter.return_value = own

        runtime.service_initializer.config_service = mock_config_service
        mock_runtime_control_service = MagicMock()
        mock_runtime_control_service.adapter_manager = mock_adapter_manager
        runtime.service_initializer.runtime_control_service = mock_runtime_control_service

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=False,
        ):
            await load_saved_adapters_from_graph(runtime)

            # Env var should have been restored
            assert os.environ.get("CIRIS_LENS_ENDPOINT") == "https://lens.test.ai/api/v1"
            assert "SOMEBODY_ELSES_SETTING" not in os.environ

            # Should have called load_adapter
            mock_adapter_manager.load_adapter.assert_called_once()

        # Cleanup
        os.environ.pop("CIRIS_LENS_ENDPOINT", None)


class TestVerifyIdentityIntegrity:
    """Tests for the verify_identity_integrity function."""

    @pytest.mark.asyncio
    async def test_verify_identity_integrity_first_run_mode(self) -> None:
        """Test that verification passes in first-run mode without seeding."""
        from ciris_engine.logic.runtime.initialization_steps import verify_identity_integrity

        runtime = MagicMock()
        runtime.identity_manager = MagicMock()

        with patch(
            "ciris_engine.logic.setup.first_run.is_first_run",
            return_value=True,
        ):
            result = await verify_identity_integrity(runtime)

            assert result is True
            runtime.identity_manager.verify_identity_integrity.assert_not_called()

    @pytest.mark.asyncio
    async def test_verify_identity_integrity_no_identity_manager(self) -> None:
        """Test that verification fails without identity manager."""
        from ciris_engine.logic.runtime.initialization_steps import verify_identity_integrity

        runtime = MagicMock()
        runtime.identity_manager = None

        result = await verify_identity_integrity(runtime)

        assert result is False
