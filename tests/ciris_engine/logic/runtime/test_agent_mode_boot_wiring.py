"""Boot-time AgentModeBroker wiring tests.

Covers the gap where ``EssentialConfig.agent_mode`` (which honors the
``AGENT_MODE`` env var) was parsed by ``load_env_vars`` but never propagated
to the module-level ``AgentModeBroker`` singleton, so readers of
``get_agent_mode_broker().current_mode()`` saw the broker's ``AgentMode.PROXY``
default, silently overriding ``AGENT_MODE=server``.

The boot step that seeds it is ``CIRISRuntime._seed_agent_mode``.

The boot path uses ``set_mode_sync`` because ConfigService is not yet wired
during the DATABASE phase.
"""

from __future__ import annotations

import os

import pytest

from ciris_engine.logic.utils.agent_mode_broker import AgentModeBroker, get_agent_mode_broker
from ciris_engine.schemas.config.essential import EssentialConfig
from ciris_engine.schemas.runtime.agent_mode import AgentMode


@pytest.fixture
def restore_broker_state():
    """Snapshot and restore the module-level broker mode around each test.

    The broker is a module-level singleton; tests that mutate it must not
    leak state into sibling tests.
    """
    broker = get_agent_mode_broker()
    saved = broker.current_mode()
    yield broker
    broker.reset_for_tests(mode=saved)


@pytest.fixture
def clean_agent_mode_env():
    """Ensure AGENT_MODE is unset around the test, restoring on exit."""
    saved = os.environ.pop("AGENT_MODE", None)
    yield
    if saved is not None:
        os.environ["AGENT_MODE"] = saved
    else:
        os.environ.pop("AGENT_MODE", None)


class TestEssentialConfigEnvParsing:
    """Sanity: EssentialConfig.load_env_vars() honors AGENT_MODE."""

    def test_no_env_defaults_to_proxy(self, clean_agent_mode_env: None) -> None:
        config = EssentialConfig()
        config.load_env_vars()
        assert config.agent_mode is AgentMode.PROXY

    def test_env_server_propagates_to_config(self, clean_agent_mode_env: None) -> None:
        os.environ["AGENT_MODE"] = "server"
        config = EssentialConfig()
        config.load_env_vars()
        assert config.agent_mode is AgentMode.SERVER

    def test_env_client_propagates_to_config(self, clean_agent_mode_env: None) -> None:
        os.environ["AGENT_MODE"] = "client"
        config = EssentialConfig()
        config.load_env_vars()
        assert config.agent_mode is AgentMode.CLIENT


class TestCIRISRuntimeSeedAgentMode:
    """CIRISRuntime._seed_agent_mode seeds the broker from config."""

    @pytest.mark.asyncio
    async def test_method_seeds_broker_from_essential_config(
        self,
        clean_agent_mode_env: None,
        restore_broker_state: AgentModeBroker,
    ) -> None:
        from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

        os.environ["AGENT_MODE"] = "server"
        config = EssentialConfig()
        config.load_env_vars()

        # Build a minimal-stub runtime without invoking __init__ — the
        # method only needs `essential_config` and `_ensure_config` to work.
        runtime = CIRISRuntime.__new__(CIRISRuntime)
        runtime.essential_config = config

        restore_broker_state.reset_for_tests(mode=AgentMode.PROXY)

        await runtime._seed_agent_mode()

        assert get_agent_mode_broker().current_mode() is AgentMode.SERVER

    @pytest.mark.asyncio
    async def test_method_no_env_defaults_to_proxy(
        self,
        clean_agent_mode_env: None,
        restore_broker_state: AgentModeBroker,
    ) -> None:
        from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

        config = EssentialConfig()
        config.load_env_vars()

        runtime = CIRISRuntime.__new__(CIRISRuntime)
        runtime.essential_config = config

        # Poison broker to prove the seed runs.
        restore_broker_state.reset_for_tests(mode=AgentMode.SERVER)

        await runtime._seed_agent_mode()

        assert get_agent_mode_broker().current_mode() is AgentMode.PROXY
