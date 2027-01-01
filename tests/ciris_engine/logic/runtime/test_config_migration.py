"""Tests for config_migration.py module."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestConfigMigration:
    """Tests for configuration migration utilities."""

    def test_should_skip_cognitive_migration_in_first_run(self) -> None:
        """Test that cognitive migration is skipped in first-run mode without force."""
        from ciris_engine.logic.runtime.config_migration import should_skip_cognitive_migration

        with patch("ciris_engine.logic.setup.first_run.is_first_run", return_value=True):
            result = should_skip_cognitive_migration(force_from_template=False)
            assert result is True

    def test_should_not_skip_cognitive_migration_when_forced(self) -> None:
        """Test that cognitive migration proceeds when forced even in first-run."""
        from ciris_engine.logic.runtime.config_migration import should_skip_cognitive_migration

        with patch("ciris_engine.logic.setup.first_run.is_first_run", return_value=True):
            result = should_skip_cognitive_migration(force_from_template=True)
            assert result is False

    def test_should_not_skip_cognitive_migration_not_first_run(self) -> None:
        """Test that cognitive migration proceeds when not in first-run mode."""
        from ciris_engine.logic.runtime.config_migration import should_skip_cognitive_migration

        with patch("ciris_engine.logic.setup.first_run.is_first_run", return_value=False):
            result = should_skip_cognitive_migration(force_from_template=False)
            assert result is False

    @pytest.mark.asyncio
    async def test_check_existing_cognitive_config_exists(self) -> None:
        """Test detection of existing cognitive config in graph."""
        from ciris_engine.logic.runtime.config_migration import check_existing_cognitive_config

        config_service = AsyncMock()
        mock_config = MagicMock()
        mock_config.value.dict_value = {"wakeup": {"enabled": True}}
        config_service.get_config.return_value = mock_config

        result = await check_existing_cognitive_config(config_service)
        assert result is True

    @pytest.mark.asyncio
    async def test_check_existing_cognitive_config_not_exists(self) -> None:
        """Test when cognitive config doesn't exist in graph."""
        from ciris_engine.logic.runtime.config_migration import check_existing_cognitive_config

        config_service = AsyncMock()
        config_service.get_config.side_effect = Exception("Config not found")

        result = await check_existing_cognitive_config(config_service)
        assert result is False

    def test_get_cognitive_behaviors_from_template_with_template(self) -> None:
        """Test getting cognitive behaviors when template is available."""
        from ciris_engine.logic.runtime.config_migration import get_cognitive_behaviors_from_template

        runtime = MagicMock()
        mock_behaviors = MagicMock()
        runtime.identity_manager.agent_template.cognitive_state_behaviors = mock_behaviors

        result = get_cognitive_behaviors_from_template(runtime)
        assert result is mock_behaviors

    def test_get_cognitive_behaviors_from_template_no_template(self) -> None:
        """Test getting cognitive behaviors when no template is available."""
        from ciris_engine.logic.runtime.config_migration import get_cognitive_behaviors_from_template

        runtime = MagicMock()
        runtime.identity_manager = None

        result = get_cognitive_behaviors_from_template(runtime)
        assert result is None

    def test_create_legacy_cognitive_behaviors(self) -> None:
        """Test creation of legacy-compatible cognitive behaviors."""
        from ciris_engine.logic.runtime.config_migration import create_legacy_cognitive_behaviors

        behaviors = create_legacy_cognitive_behaviors()

        # Verify legacy behaviors are disabled
        assert behaviors.play.enabled is False
        assert behaviors.dream.enabled is False
        assert behaviors.solitude.enabled is False
        # State preservation should be enabled
        assert behaviors.state_preservation.enabled is True

    @pytest.mark.asyncio
    async def test_save_cognitive_behaviors_to_graph(self) -> None:
        """Test saving cognitive behaviors to graph."""
        from ciris_engine.logic.runtime.config_migration import save_cognitive_behaviors_to_graph
        from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors

        config_service = AsyncMock()
        behaviors = CognitiveStateBehaviors()

        await save_cognitive_behaviors_to_graph(config_service, behaviors)

        config_service.set_config.assert_called_once()
        call_kwargs = config_service.set_config.call_args.kwargs
        assert call_kwargs["key"] == "cognitive_state_behaviors"
        assert call_kwargs["updated_by"] == "system_bootstrap"


SHIPPED = Path(__file__).parents[4] / "ciris_engine" / "ciris_templates"


async def _as_stored(name: str) -> Any:
    """What a new home of this agent has stored: its template's word, or the stand-in where the template says nothing."""
    from ciris_engine.logic.runtime.config_migration import (
        get_cognitive_behaviors_from_template,
        no_template_cognitive_behaviors,
    )
    from ciris_engine.logic.utils.profile_loader import load_template

    template = await load_template(SHIPPED / f"{name}.yaml")
    runtime = SimpleNamespace(identity_manager=SimpleNamespace(agent_template=template))
    return get_cognitive_behaviors_from_template(runtime) or no_template_cognitive_behaviors()


class TestTheWakeupIsAnOptionOfWhoeverRunsTheAgent:
    """Eric, 2026-12-31: "The wakeup should be an option turned on by the manager for our research agents"."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", sorted(file.stem for file in SHIPPED.glob("*.yaml")))
    async def test_only_echo_wakes_up_by_itself_and_every_agent_when_asked(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ciris_engine.logic.runtime.config_migration import WAKEUP_OPTION, with_the_wakeup_turned_on

        stored = await _as_stored(name)
        monkeypatch.delenv(WAKEUP_OPTION, raising=False)
        by_itself = with_the_wakeup_turned_on(stored)
        monkeypatch.setenv(WAKEUP_OPTION, "true")
        asked = with_the_wakeup_turned_on(stored)

        assert by_itself is not None
        assert by_itself.wakeup.enabled is (name == "echo")
        assert asked is not None
        assert asked.wakeup.enabled

    @pytest.mark.parametrize(
        "value, on", [("1", True), (" On ", True), ("yes", True), ("false", False), ("", False), ("perhaps", False)]
    )
    def test_it_changes_the_wakeup_and_nothing_else(
        self, value: str, on: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ciris_engine.logic.runtime.config_migration import (
            WAKEUP_OPTION,
            no_template_cognitive_behaviors,
            with_the_wakeup_turned_on,
        )

        stored = no_template_cognitive_behaviors()
        monkeypatch.setenv(WAKEUP_OPTION, value)
        behaviors = with_the_wakeup_turned_on(stored)

        assert behaviors is not None
        assert behaviors.wakeup.enabled is on
        assert not stored.wakeup.enabled, "what is stored stays as it is"
        assert behaviors.model_copy(update={"wakeup": stored.wakeup}) == stored

    @pytest.mark.asyncio
    async def test_it_leaves_no_wakeup_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """That is a template's to say, with its reason (FSD/COGNITIVE_STATE_BEHAVIORS.md)."""
        from ciris_engine.logic.runtime.config_migration import WAKEUP_OPTION, with_the_wakeup_turned_on

        echo = await _as_stored("echo")
        monkeypatch.setenv(WAKEUP_OPTION, "false")

        assert with_the_wakeup_turned_on(echo) is echo
        assert echo.wakeup.enabled
        assert with_the_wakeup_turned_on(None) is None
