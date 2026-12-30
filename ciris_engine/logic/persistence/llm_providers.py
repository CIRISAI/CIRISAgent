"""LLM Provider Persistence - CRUD operations for runtime LLM providers.

Provides helpers to persist LLM provider configurations to:
1. GraphConfigService (graph database) - primary persistence for runtime providers

Standard .env env vars (OPENAI_API_KEY, OPENAI_API_BASE, OPENAI_MODEL) are used
for bootstrap only and are managed separately by the setup wizard.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from dotenv import dotenv_values
from pydantic import BaseModel, Field

from ciris_engine.logic.config.llm_addresses import (
    HOSTED_ONLY,
    NO_PROVIDER,
    OPENAI_ADDRESS,
    NoProviderAddress,
    address_for,
    has_own_sdk,
)
from ciris_engine.logic.config.llm_budget import primary_provider_declaration
from ciris_engine.logic.utils.env_file import env_line, write_env_file

logger = logging.getLogger(__name__)

# Config key used in GraphConfigService
RUNTIME_PROVIDERS_CONFIG_KEY = "runtime_llm_providers"

# Env var name for disabling CIRIS services
CIRIS_SERVICES_DISABLED_VAR = "CIRIS_SERVICES_DISABLED"

# Maximum number of providers allowed
MAX_PROVIDERS = 5

#: The providers a start builds from the settings file and not from the graph (runtime/service_initializer.py). The main
#: one is called after its kind: local_primary, openai_primary, openai_compatible_primary, ...
MAIN_PROVIDER_SUFFIX = "_primary"
HOSTED_MAIN_PROVIDER = "ciris_primary"
HOSTED_BESIDE_ANOTHER = "ciris_proxy_fallback"
SECOND_PROVIDER = "ciris_secondary"
SECOND_PROVIDER_SETTINGS = ("CIRIS_OPENAI_API_KEY_2", "CIRIS_OPENAI_API_BASE_2", "CIRIS_OPENAI_MODEL_NAME_2")

#: Turns on the model on the phone itself (ciris_adapters/mobile_local_llm).
ON_DEVICE_SWITCH = "CIRIS_MOBILE_LOCAL_LLM_ENABLED"


class LLMProviderConfig(BaseModel):
    """Configuration for a runtime LLM provider."""

    provider_id: str = Field(..., description="Provider type (e.g., 'local', 'openai', 'anthropic')")
    base_url: str = Field(..., description="API base URL")
    model: str = Field(default="default", description="Model name")
    api_key: str = Field(default="", description="API key (empty for local)")
    priority: str = Field(default="fallback", description="Priority level")
    enabled: bool = Field(default=True, description="Whether this provider is enabled")

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for persistence."""
        return self.model_dump()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LLMProviderConfig":
        """Create from dict."""
        return cls(**data)


@dataclass
class PersistenceResult:
    """Result of a persistence operation."""

    success: bool
    graph_persisted: bool = False
    env_persisted: bool = False
    error: Optional[str] = None


# =============================================================================
# .env File Operations (for bootstrap env vars only)
# =============================================================================


def _get_env_path() -> Optional[Path]:
    """Get the .env file path."""
    try:
        from ciris_engine.logic.setup.first_run import get_default_config_path

        return get_default_config_path()
    except Exception as e:
        logger.warning(f"Could not determine .env path: {e}")
        return None


def _change_settings(gone: Callable[[str, str], bool], new: Mapping[str, str]) -> bool:
    """Take settings out of the .env file and out of this process, and set ``new`` in both. True when the file has it.

    ``gone`` is asked for each setting's name and value. A line is removed and not commented out: a key in a comment is
    still the key. The process is changed too, or the next reload would read the old values back from it.
    """
    path = _get_env_path()
    if path is None or not path.exists():
        logger.warning("Cannot change the LLM settings: no .env file")
        return False
    try:
        in_file = dotenv_values(path, interpolate=False, encoding="utf-8")
        doomed = {name for name, value in in_file.items() if gone(name, value or "")} | set(new)
        kept = [line for line in path.read_text(encoding="utf-8").splitlines() if _setting_of(line) not in doomed]
        write_env_file(path, "\n".join(kept) + "\n" + "".join(env_line(name, value) for name, value in new.items()))
    except (OSError, UnicodeError) as error:
        logger.warning("Could not change the LLM settings in %s: %s", path, error)
        return False
    for name in [name for name, value in os.environ.items() if name in doomed or gone(name, value)]:
        del os.environ[name]
    os.environ.update(new)
    logger.info("Took %d LLM setting(s) out of .env", len(doomed.intersection(in_file)))
    return True


def _setting_of(line: str) -> str:
    """The name a line of the .env file sets; "" for a comment or an empty line."""
    text = line.strip()
    return "" if text.startswith("#") else text.removeprefix("export ").partition("=")[0].strip()


def forget_main_provider(hosted_stays: bool) -> bool:
    """Take the main provider's key, address and model out of the settings, so that no start brings it back.

    Until 3.1.2 a removal commented out the address of an old web page and nothing else, so every provider with an
    address outside this machine was back at the next start, and its key had never left the file.

    ``hosted_stays``: CIRIS's hosted AI stands in the person's list beside it, and is still to be there after a restart.
    """
    from ciris_engine.logic.services.runtime.llm_service.service import (
        PRIMARY_BASE_URL_ENV,
        PRIMARY_MODEL_ENV,
        _detect_provider_from_env,
        first_env,
        provider_api_key_from_env,
    )

    # By its value, because a key may stand under several names. A key of another provider, left from before, is not
    # this one's: it stays, and LLM_PROVIDER keeps it from being taken for the main provider's.
    key = provider_api_key_from_env(_detect_provider_from_env())
    named = {"CIRIS_LLM_PROVIDER", *PRIMARY_BASE_URL_ENV, *PRIMARY_MODEL_ENV}
    new = {"LLM_PROVIDER": HOSTED_ONLY if hosted_stays else NO_PROVIDER}
    if os.environ.get(ON_DEVICE_SWITCH):
        new[ON_DEVICE_SWITCH] = "false"
    second_key, second_address, _ = (os.environ.get(name) for name in SECOND_PROVIDER_SETTINGS)
    if second_key and not second_address:
        # It was a second key for this provider, so it had this one's address. That is written down before it goes.
        declared = primary_provider_declaration()[0] or "openai"
        try:
            new[SECOND_PROVIDER_SETTINGS[1]] = (
                OPENAI_ADDRESS if has_own_sdk(declared) else address_for(declared, first_env(PRIMARY_BASE_URL_ENV))
            )
        except NoProviderAddress:
            logger.warning("The second LLM provider has no address, so it will not be started")

    def of_the_main_one(name: str, value: str) -> bool:
        return name in named or (bool(key) and value == key and name.endswith("_API_KEY"))

    return _change_settings(of_the_main_one, new)


def forget_second_provider() -> bool:
    """Take the second provider from setup (its key, address and model) out of the settings."""
    return _change_settings(lambda name, _: name in SECOND_PROVIDER_SETTINGS, {})


def set_ciris_services_disabled(disabled: bool) -> bool:
    """Set CIRIS_SERVICES_DISABLED flag in .env file.

    Args:
        disabled: True to disable CIRIS services, False to re-enable

    Returns:
        True if successfully persisted
    """
    env_path = _get_env_path()
    if not env_path:
        logger.warning("Cannot set CIRIS services disabled - .env path unknown")
        return False

    if not env_path.exists():
        logger.warning("Cannot set CIRIS services disabled - .env not found")
        return False

    try:
        # Read existing content
        content = env_path.read_text(encoding="utf-8")
        lines = content.splitlines()

        # Remove existing CIRIS_SERVICES_DISABLED line
        new_lines = [line for line in lines if not line.strip().startswith(f"{CIRIS_SERVICES_DISABLED_VAR}=")]

        # Add new line
        value = "true" if disabled else "false"
        new_lines.append(f"{CIRIS_SERVICES_DISABLED_VAR}={value}")

        # Write back
        write_env_file(env_path, "\n".join(new_lines) + "\n")
        logger.info(f"Set CIRIS_SERVICES_DISABLED={value} in .env")
        return True

    except Exception as e:
        logger.warning(f"Failed to set CIRIS services disabled in .env: {e}")
        return False


def get_ciris_services_disabled() -> bool:
    """Check if CIRIS services are disabled.

    Returns:
        True if CIRIS services are disabled
    """
    import os

    return os.environ.get(CIRIS_SERVICES_DISABLED_VAR, "").lower() in ("true", "1", "yes")


# =============================================================================
# Graph Config Operations (Primary Persistence)
# =============================================================================


async def read_providers_from_graph(config_service: Any) -> dict[str, LLMProviderConfig]:
    """Read runtime LLM providers from GraphConfigService.

    Args:
        config_service: GraphConfigService instance

    Returns:
        Dict mapping provider_name -> LLMProviderConfig
    """
    if not config_service:
        return {}

    try:
        existing_config = await config_service.get_config(RUNTIME_PROVIDERS_CONFIG_KEY)
        if existing_config and existing_config.value.dict_value:
            data = dict(existing_config.value.dict_value)
            return {name: LLMProviderConfig.from_dict(config) for name, config in data.items()}
        return {}
    except Exception as e:
        logger.warning(f"Failed to read runtime providers from graph: {e}")
        return {}


async def write_providers_to_graph(
    config_service: Any,
    providers: dict[str, LLMProviderConfig],
    updated_by: str = "llm_provider_crud",
) -> bool:
    """Write runtime LLM providers to GraphConfigService.

    Args:
        config_service: GraphConfigService instance
        providers: Dict mapping provider_name -> LLMProviderConfig
        updated_by: Attribution for the update

    Returns:
        True if successfully persisted
    """
    if not config_service:
        logger.warning("Cannot persist to graph - config_service not available")
        return False

    try:
        providers_dict = {name: cfg.to_dict() for name, cfg in providers.items()}
        await config_service.set_config(
            key=RUNTIME_PROVIDERS_CONFIG_KEY,
            value=providers_dict,
            updated_by=updated_by,
        )
        logger.info(f"Persisted {len(providers)} runtime LLM provider(s) to graph")
        return True
    except Exception as e:
        logger.warning(f"Failed to persist runtime providers to graph: {e}")
        return False


# =============================================================================
# CRUD Operations (Graph-based)
# =============================================================================


async def list_providers(config_service: Optional[Any] = None) -> dict[str, LLMProviderConfig]:
    """List all persisted runtime LLM providers.

    Args:
        config_service: Optional GraphConfigService instance

    Returns:
        Dict mapping provider_name -> LLMProviderConfig
    """
    if config_service:
        return await read_providers_from_graph(config_service)
    return {}


async def get_provider(name: str, config_service: Optional[Any] = None) -> Optional[LLMProviderConfig]:
    """Get a specific provider by name.

    Args:
        name: Provider name
        config_service: Optional GraphConfigService instance

    Returns:
        LLMProviderConfig if found, None otherwise
    """
    providers = await list_providers(config_service)
    return providers.get(name)


async def create_provider(
    name: str,
    config: LLMProviderConfig,
    config_service: Optional[Any] = None,
) -> PersistenceResult:
    """Create a new runtime LLM provider.

    Args:
        name: Provider name (unique identifier)
        config: Provider configuration
        config_service: Optional GraphConfigService instance

    Returns:
        PersistenceResult with success status
    """
    # Load existing providers
    providers = await list_providers(config_service)

    # Check if already exists
    if name in providers:
        return PersistenceResult(success=False, error=f"Provider '{name}' already exists")

    # Check limit
    if len(providers) >= MAX_PROVIDERS:
        return PersistenceResult(
            success=False,
            error=f"Maximum of {MAX_PROVIDERS} providers allowed. Remove one first.",
        )

    # Add new provider
    providers[name] = config

    # Persist to graph
    graph_ok = await write_providers_to_graph(config_service, providers)

    return PersistenceResult(
        success=graph_ok,
        graph_persisted=graph_ok,
    )


async def update_provider(
    name: str,
    config: LLMProviderConfig,
    config_service: Optional[Any] = None,
) -> PersistenceResult:
    """Update an existing runtime LLM provider.

    Args:
        name: Provider name
        config: New provider configuration
        config_service: Optional GraphConfigService instance

    Returns:
        PersistenceResult with success status
    """
    # Load existing providers
    providers = await list_providers(config_service)

    # Check if exists
    if name not in providers:
        return PersistenceResult(success=False, error=f"Provider '{name}' not found")

    # Update provider
    providers[name] = config

    # Persist to graph
    graph_ok = await write_providers_to_graph(config_service, providers)

    return PersistenceResult(
        success=graph_ok,
        graph_persisted=graph_ok,
    )


async def delete_provider(
    name: str,
    config_service: Optional[Any] = None,
    *,
    built_at_start: bool = True,
    hosted_stays: bool = False,
) -> PersistenceResult:
    """Delete an LLM provider from wherever a start would bring it back.

    The graph holds the providers added while the agent runs; the settings file holds the main one and the second one
    from setup. (CIRIS's hosted AI has a switch: ``set_ciris_services_disabled``.)

    Args:
        name: Provider name
        config_service: Optional GraphConfigService instance
        built_at_start: The provider in the list is one a start built, so its settings go too. One added while the
            agent runs may be called anything, "my_primary" too, and the main provider is not removed for its name.
        hosted_stays: CIRIS's hosted AI stands beside it in the list and is to be there after a restart

    Returns:
        PersistenceResult with success status
    """
    providers = await list_providers(config_service)
    in_graph = name in providers
    graph_ok = False
    if in_graph:
        del providers[name]
        graph_ok = await write_providers_to_graph(config_service, providers)

    in_settings = built_at_start and (name == SECOND_PROVIDER or name.endswith(MAIN_PROVIDER_SUFFIX))
    env_ok = False
    if in_settings:
        env_ok = forget_second_provider() if name == SECOND_PROVIDER else forget_main_provider(hosted_stays)

    if not in_graph and not in_settings:
        return PersistenceResult(success=False, error=f"Provider '{name}' not found")
    not_written = [
        place
        for place, held_it, written in (("the graph", in_graph, graph_ok), ("the settings file", in_settings, env_ok))
        if held_it and not written
    ]
    return PersistenceResult(
        success=not not_written,
        graph_persisted=graph_ok,
        env_persisted=env_ok,
        error=f"Could not take it out of {' and '.join(not_written)}" if not_written else None,
    )


async def upsert_provider(
    name: str,
    config: LLMProviderConfig,
    config_service: Optional[Any] = None,
) -> PersistenceResult:
    """Create or update a runtime LLM provider.

    Args:
        name: Provider name
        config: Provider configuration
        config_service: Optional GraphConfigService instance

    Returns:
        PersistenceResult with success status
    """
    # Load existing providers
    providers = await list_providers(config_service)

    # Check limit if adding new
    if name not in providers and len(providers) >= MAX_PROVIDERS:
        return PersistenceResult(
            success=False,
            error=f"Maximum of {MAX_PROVIDERS} providers allowed. Remove one first.",
        )

    # Add/update provider
    providers[name] = config

    # Persist to graph
    graph_ok = await write_providers_to_graph(config_service, providers)

    return PersistenceResult(
        success=graph_ok,
        graph_persisted=graph_ok,
    )


async def clear_all_providers(
    config_service: Optional[Any] = None,
) -> PersistenceResult:
    """Remove all runtime LLM providers.

    Args:
        config_service: Optional GraphConfigService instance

    Returns:
        PersistenceResult with success status
    """
    empty_providers: dict[str, LLMProviderConfig] = {}

    graph_ok = await write_providers_to_graph(config_service, empty_providers)

    return PersistenceResult(
        success=graph_ok,
        graph_persisted=graph_ok,
    )


async def get_enabled_providers(
    config_service: Optional[Any] = None,
) -> dict[str, LLMProviderConfig]:
    """Get only enabled providers.

    Args:
        config_service: Optional GraphConfigService instance

    Returns:
        Dict of enabled providers
    """
    providers = await list_providers(config_service)
    return {name: cfg for name, cfg in providers.items() if cfg.enabled}


async def disable_provider(
    name: str,
    config_service: Optional[Any] = None,
) -> PersistenceResult:
    """Disable a provider without removing it.

    Args:
        name: Provider name to disable
        config_service: Optional GraphConfigService instance

    Returns:
        PersistenceResult with success status
    """
    providers = await list_providers(config_service)

    if name not in providers:
        return PersistenceResult(
            success=False,
            error=f"Provider '{name}' not found",
        )

    providers[name].enabled = False

    graph_ok = await write_providers_to_graph(config_service, providers)
    logger.info(f"Disabled provider '{name}'")

    return PersistenceResult(
        success=graph_ok,
        graph_persisted=graph_ok,
    )


# =============================================================================
# Adapter Enable/Disable Persistence (CIRIS_ADAPTER)
# =============================================================================
# Manages the CIRIS_ADAPTER env var to enable/disable adapters persistently.

CIRIS_ADAPTER_VAR = "CIRIS_ADAPTER"


def read_enabled_adapters_from_env() -> list[str]:
    """Read enabled adapter list from CIRIS_ADAPTER env var.

    Returns:
        List of enabled adapter names
    """
    env_path = _get_env_path()
    if not env_path or not env_path.exists():
        return []

    try:
        content = env_path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line = line.strip()
            if line.startswith(f"{CIRIS_ADAPTER_VAR}="):
                value = line[len(f"{CIRIS_ADAPTER_VAR}=") :]
                # Remove surrounding quotes
                if (value.startswith("'") and value.endswith("'")) or (value.startswith('"') and value.endswith('"')):
                    value = value[1:-1]
                if value:
                    return [a.strip() for a in value.split(",") if a.strip()]
        return []
    except Exception as e:
        logger.warning(f"Failed to read enabled adapters from env: {e}")
        return []


def write_enabled_adapters_to_env(adapters: list[str]) -> bool:
    """Write enabled adapter list to CIRIS_ADAPTER env var.

    Args:
        adapters: List of adapter names to enable

    Returns:
        True if successfully written
    """
    env_path = _get_env_path()
    if not env_path:
        logger.warning("Cannot write adapters - .env path unknown")
        return False

    try:
        if env_path.exists():
            content = env_path.read_text(encoding="utf-8")
            lines = content.splitlines()
        else:
            lines = []

        # Remove existing CIRIS_ADAPTER line
        new_lines = [line for line in lines if not line.strip().startswith(f"{CIRIS_ADAPTER_VAR}=")]

        # Add new line
        adapters_str = ",".join(adapters)
        new_lines.append(f"{CIRIS_ADAPTER_VAR}={adapters_str}")

        write_env_file(env_path, "\n".join(new_lines) + "\n")
        logger.info(f"Wrote {len(adapters)} adapters to {CIRIS_ADAPTER_VAR}")
        return True

    except Exception as e:
        logger.warning(f"Failed to write adapters to env: {e}")
        return False


def disable_adapter_in_env(adapter_name: str) -> bool:
    """Remove an adapter from the enabled list in .env.

    Args:
        adapter_name: Name of adapter to disable

    Returns:
        True if successfully disabled
    """
    adapters = read_enabled_adapters_from_env()

    if adapter_name not in adapters:
        # %r escapes newlines / CR / non-printables so a crafted adapter
        # name cannot forge log lines (CWE-117 / Sonar S5145).
        logger.info("Adapter %r already disabled", adapter_name)
        return True

    adapters.remove(adapter_name)
    result = write_enabled_adapters_to_env(adapters)

    if result:
        logger.info(f"Disabled adapter '{adapter_name}' in env")
    return result


def enable_adapter_in_env(adapter_name: str) -> bool:
    """Add an adapter to the enabled list in .env.

    Args:
        adapter_name: Name of adapter to enable

    Returns:
        True if successfully enabled
    """
    adapters = read_enabled_adapters_from_env()

    if adapter_name in adapters:
        logger.info(f"Adapter '{adapter_name}' already enabled")
        return True

    adapters.append(adapter_name)
    result = write_enabled_adapters_to_env(adapters)

    if result:
        logger.info(f"Enabled adapter '{adapter_name}' in env")
    return result
