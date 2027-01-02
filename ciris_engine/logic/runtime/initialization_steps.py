"""What the runtime does at a start about the adapters it saved and about the tools. Its other steps are its own methods."""

import logging
import os
from typing import Any, Dict, Optional, Set

logger = logging.getLogger(__name__)


def _first_run_this_boot(runtime: Any) -> bool:
    """The runtime's latched first-run answer for this boot (see CIRISRuntime._boot_first_run)."""
    latched = getattr(runtime, "_boot_first_run", None)
    if isinstance(latched, bool):
        return latched
    from ciris_engine.logic.setup.first_run import is_first_run

    return is_first_run()


def _extract_config_value(config_node: Any) -> Any:
    """Extract the actual value from a ConfigNode.

    ConfigNode.value is a ConfigValue wrapper with a .value property.
    This helper safely extracts the underlying value.
    """
    if config_node is None:
        return None

    # If it's already a primitive type, return as-is
    if isinstance(config_node, (str, int, float, bool, list, dict)):
        return config_node

    # ConfigNode has .value which is ConfigValue, which has .value property
    if hasattr(config_node, "value"):
        config_value = config_node.value
        # ConfigValue has a .value property that returns the actual value
        if hasattr(config_value, "value"):
            return config_value.value
        # Or it might be the value directly
        return config_value

    return config_node


def _get_runtime_service(runtime: Any, service_name: str) -> Any:
    """Get a service from runtime's service_initializer."""
    if not hasattr(runtime, "service_initializer") or not runtime.service_initializer:
        return None
    return getattr(runtime.service_initializer, service_name, None)


def _extract_adapter_ids_from_configs(all_configs: Dict[str, Any]) -> Set[str]:
    """Extract unique adapter IDs from config keys."""
    adapter_ids: Set[str] = set()
    for key in all_configs.keys():
        parts = key.split(".")
        if len(parts) >= 2 and parts[0] == "adapter":
            adapter_ids.add(parts[1])
    return adapter_ids


def _get_bootstrap_adapter_ids(runtime: Any) -> Set[str]:
    """What the start has loaded: by the adapters' ids where they have one, and by the names they are enabled by.

    Without the names an adapter from CIRIS_ADAPTER was loaded a second time, as the start gives it no id.
    """
    from ciris_engine.logic.runtime.adapter_manager import name_of

    bootstrap_ids: Set[str] = set()
    for adapter in runtime.adapters:
        adapter_id = getattr(adapter, "adapter_id", None)
        if adapter_id:
            bootstrap_ids.add(adapter_id)
        bootstrap_ids.add(name_of(adapter))
    return bootstrap_ids


def _build_adapter_config_from_data(adapter_type: str, adapter_config_data: Any) -> Optional[Any]:
    """Build AdapterConfig from saved config data."""
    if not adapter_config_data:
        return None

    from ciris_engine.schemas.runtime.adapter_management import AdapterConfig

    if isinstance(adapter_config_data, AdapterConfig):
        return adapter_config_data

    if isinstance(adapter_config_data, dict):
        return AdapterConfig(
            adapter_type=adapter_type,
            enabled=adapter_config_data.get("enabled", True),
            settings=adapter_config_data.get("settings", {}),
            adapter_config=adapter_config_data.get("adapter_config"),
        )

    return None


async def _load_single_saved_adapter(
    adapter_id: str,
    config_service: Any,
    adapter_manager: Any,
    bootstrap_ids: Set[str],
    current_occurrence_id: str,
) -> bool:
    """Load a single saved adapter from graph config. Returns True if loaded.

    In multi-occurrence deployments, only loads adapters that were saved by this occurrence
    or adapters without an occurrence_id (legacy/shared adapters).
    """
    # Skip if already loaded
    if adapter_id in bootstrap_ids:
        logger.debug(f"Adapter {adapter_id} already loaded from bootstrap, skipping")
        return False

    if adapter_id in adapter_manager.loaded_adapters:
        logger.debug(f"Adapter {adapter_id} already in adapter_manager, skipping")
        return False

    # Skip bootstrap-required adapter TYPES outright. Upgrade path: 2.9.5
    # setups persisted `adapter.ciris_accord_metrics.*` rows to the graph;
    # on 2.9.6+ the adapter is always loaded at bootstrap (#866), and the
    # two guards above miss it (bootstrap loads bypass adapter_manager and
    # the adapter exposes no `adapter_id` attr) — re-loading here would run
    # TWO instances with duplicate stream subscriptions and sealed traces.
    base_type = adapter_id.split(":", 1)[0]
    if base_type in BOOTSTRAP_ADAPTER_TYPES:
        logger.info(
            f"Adapter {adapter_id} is bootstrap-required as of 2.9.6 — "
            "skipping stale graph-persisted copy (loaded at bootstrap instead)"
        )
        return False

    # Get adapter type, config, occurrence_id, persist flag, and saved env_vars
    adapter_type_node = await config_service.get_config(f"adapter.{adapter_id}.type")
    adapter_config_node = await config_service.get_config(f"adapter.{adapter_id}.config")
    occurrence_id_node = await config_service.get_config(f"adapter.{adapter_id}.occurrence_id")
    persist_node = await config_service.get_config(f"adapter.{adapter_id}.persist")
    env_vars_node = await config_service.get_config(f"adapter.{adapter_id}.env_vars")

    adapter_type = _extract_config_value(adapter_type_node)
    adapter_config_data = _extract_config_value(adapter_config_node)
    saved_occurrence_id = _extract_config_value(occurrence_id_node)
    persist_flag = _extract_config_value(persist_node)
    saved_env_vars = _extract_config_value(env_vars_node)

    # Check persist flag - only load if explicitly marked for persistence
    if not persist_flag:
        logger.debug(f"Adapter {adapter_id} not marked for persistence (persist={persist_flag}), skipping")
        return False

    # Check occurrence_id - only load if matches current occurrence
    # Adapters WITHOUT occurrence_id are legacy adapters - load them on any occurrence
    # (they will be stamped with current occurrence_id when next saved)
    if saved_occurrence_id is not None and saved_occurrence_id != current_occurrence_id:
        logger.debug(
            f"Adapter {adapter_id} belongs to occurrence {saved_occurrence_id}, "
            f"current is {current_occurrence_id}, skipping"
        )
        return False

    if not adapter_type or not isinstance(adapter_type, str):
        logger.warning(f"No valid adapter type found for saved adapter {adapter_id}, skipping")
        return False

    # Restore saved env vars BEFORE loading the adapter
    # This ensures env vars are available when the adapter initializes
    if saved_env_vars and isinstance(saved_env_vars, dict):
        import os

        own = set(adapter_manager._get_env_map_for_adapter(adapter_type).values())
        saved_env_vars = {name: value for name, value in saved_env_vars.items() if name in own}
        restored_vars = []
        for env_var, value in saved_env_vars.items():
            if value is not None:
                # Convert booleans to strings
                if isinstance(value, bool):
                    os.environ[env_var] = "true" if value else "false"
                else:
                    os.environ[env_var] = str(value)
                restored_vars.append(env_var)
        if restored_vars:
            logger.info(f"Pre-restored env vars for {adapter_id}: {restored_vars}")

    adapter_config = _build_adapter_config_from_data(adapter_type, adapter_config_data)

    # Include saved env vars in the adapter config for redundancy
    if saved_env_vars and isinstance(saved_env_vars, dict) and adapter_config:
        if hasattr(adapter_config, "adapter_config") and adapter_config.adapter_config:
            if isinstance(adapter_config.adapter_config, dict):
                adapter_config.adapter_config["_saved_env_vars"] = saved_env_vars

    logger.info(
        f"Loading saved adapter: {adapter_id} (type: {adapter_type}, occurrence: {saved_occurrence_id or 'legacy'})"
    )

    result = await adapter_manager.load_adapter(
        adapter_type=adapter_type,
        adapter_id=adapter_id,
        config_params=adapter_config,
    )

    if result.success:
        logger.info(f"Successfully loaded saved adapter: {adapter_id}")
        return True

    logger.warning(f"Failed to load saved adapter {adapter_id}: {result.message}")
    return False


# Bootstrap adapters that are always loaded at startup (skip in env fallback).
# ciris_accord_metrics is bootstrap-required as of 2.9.6 (#866 LensCore fold).
BOOTSTRAP_ADAPTER_TYPES = {"api", "cli", "ciris_verify", "ciris_accord_metrics"}


async def _load_adapters_from_env_fallback(
    runtime: Any,
    config_service: Any,
    adapter_manager: Any,
    bootstrap_ids: Set[str],
    graph_adapter_ids: Set[str],
    current_occurrence_id: str,
) -> int:
    """Load adapters from CIRIS_ADAPTER env var that aren't already in the graph.

    This is a fallback for when setup wizard saves adapters to .env but they weren't
    persisted to the graph (e.g., first restart after setup wizard re-run).

    Loaded adapters are persisted to graph so they load from graph on subsequent restarts.

    Returns:
        Number of adapters loaded from env var.
    """
    env_adapters = os.environ.get("CIRIS_ADAPTER", "")
    if not env_adapters:
        return 0

    env_adapter_list = [a.strip() for a in env_adapters.split(",") if a.strip()]
    if not env_adapter_list:
        return 0

    # Filter to adapters not already loaded or in graph
    adapters_to_load = []
    for adapter_type in env_adapter_list:
        adapter_type_lower = adapter_type.lower()
        # Skip bootstrap adapters (already loaded)
        if adapter_type_lower in BOOTSTRAP_ADAPTER_TYPES:
            continue
        # Skip if already in graph
        if adapter_type_lower in graph_adapter_ids or adapter_type in graph_adapter_ids:
            continue
        # Skip if already loaded via bootstrap
        if adapter_type_lower in bootstrap_ids or adapter_type in bootstrap_ids:
            continue
        # Skip if already in adapter_manager
        if adapter_type_lower in adapter_manager.loaded_adapters:
            continue
        adapters_to_load.append(adapter_type)

    if not adapters_to_load:
        return 0

    # Import here to avoid circular imports
    from ciris_engine.schemas.runtime.adapter_management import AdapterConfig

    logger.info(f"[ENV-FALLBACK] Loading adapters from CIRIS_ADAPTER: {adapters_to_load}")

    loaded_count = 0
    for adapter_type in adapters_to_load:
        try:
            # Load the adapter via adapter_manager with persist=True
            adapter_config = AdapterConfig(adapter_type=adapter_type, persist=True)
            result = await adapter_manager.load_adapter(
                adapter_type=adapter_type,
                adapter_id=adapter_type,  # Use type as ID for simplicity
                config_params=adapter_config,
            )

            if not result.success:
                logger.warning(f"[ENV-FALLBACK] Failed to load adapter {adapter_type}: {result.message}")
                continue

            # adapter_manager.load_adapter with persist=True automatically persists to graph
            logger.info(f"[ENV-FALLBACK] Loaded and persisted adapter: {adapter_type}")
            loaded_count += 1

        except Exception as e:
            logger.error(f"[ENV-FALLBACK] Error loading adapter {adapter_type}: {e}", exc_info=True)

    return loaded_count


#: Adapter types a saved graph entry may still name but that no longer exist.
#: Restoring one fails on every boot with "Could not import adapter module"
#: (2.18.0 scouts: ciris_covenant_metrics_8dc8b469). The entry is dropped with a
#: warning, not remapped: the replacement is normally configured already
#: (CIRIS_ADAPTER), and loading a second copy would double it.
RETIRED_ADAPTER_TYPES: Dict[str, str] = {
    "ciris_covenant_metrics": "renamed to ciris_accord_metrics in 2.0.2; enable ciris_accord_metrics instead",
    "sync": "removed",
}


async def _remove_saved_adapter(config_service: Any, adapter_id: str, updated_by: str) -> None:
    """Clear every `adapter.<id>.*` key, so the entry is not restored again."""
    try:
        stale_configs = await config_service.list_configs(prefix=f"adapter.{adapter_id}.")
        for config_key in stale_configs.keys():
            await config_service.set_config(config_key, None, updated_by=updated_by)
    except Exception as cleanup_err:
        logger.debug(f"Could not clean up saved adapter {adapter_id}: {cleanup_err}")


async def load_saved_adapters_from_graph(runtime: Any) -> None:
    """Load adapters that were saved to the graph config service.

    This restores dynamically loaded adapters (added via API) after restart.
    Skipped in first-run mode since config service isn't available.

    In multi-occurrence deployments, only loads adapters saved by this occurrence.
    """
    from ciris_engine.logic.setup.first_run import is_first_run
    from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

    if _first_run_this_boot(runtime):
        logger.info("First-run mode: Skipping saved adapter loading")
        return

    config_service = _get_runtime_service(runtime, "config_service")
    if not config_service:
        logger.debug("Config service not available - skipping saved adapter loading")
        return

    # Get adapter_manager from runtime_control_service (not directly from service_initializer)
    runtime_control_service = _get_runtime_service(runtime, "runtime_control_service")
    if not runtime_control_service:
        logger.debug("Runtime control service not available - skipping saved adapter loading")
        return

    adapter_manager = getattr(runtime_control_service, "adapter_manager", None)
    if not adapter_manager:
        logger.debug("Adapter manager not available on runtime_control_service - skipping saved adapter loading")
        return

    try:
        # Get current occurrence ID for filtering
        current_occurrence_id = get_current_occurrence_id()

        all_configs = await config_service.list_configs(prefix="adapter.")
        adapter_ids = _extract_adapter_ids_from_configs(all_configs)
        logger.info(f"Found {len(adapter_ids)} saved adapter configs in graph (occurrence={current_occurrence_id})")

        bootstrap_ids = _get_bootstrap_adapter_ids(runtime)
        loaded_count = 0

        # Track loaded adapter types to prevent duplicates (e.g., two home_assistant entries
        # with different IDs persisted by different code paths)
        loaded_adapter_types: Set[str] = set()

        for adapter_id in adapter_ids:
            # Pre-check: resolve adapter type from graph to skip duplicate types
            adapter_type_node = await config_service.get_config(f"adapter.{adapter_id}.type")
            adapter_type_val = _extract_config_value(adapter_type_node)
            if adapter_type_val and isinstance(adapter_type_val, str):
                if adapter_type_val in RETIRED_ADAPTER_TYPES:
                    logger.warning(
                        f"Dropping saved adapter {adapter_id}: type '{adapter_type_val}' is "
                        f"{RETIRED_ADAPTER_TYPES[adapter_type_val]}. Removing its graph entry so it "
                        f"is not restored (and fails) on every boot."
                    )
                    await _remove_saved_adapter(config_service, adapter_id, "retired_adapter_cleanup")
                    continue
                if adapter_type_val in loaded_adapter_types:
                    logger.warning(
                        f"Skipping duplicate adapter {adapter_id} — type '{adapter_type_val}' already loaded, "
                        f"removing stale graph entry"
                    )
                    await _remove_saved_adapter(config_service, adapter_id, "dedup_cleanup")
                    continue

            loaded = await _load_single_saved_adapter(
                adapter_id, config_service, adapter_manager, bootstrap_ids, current_occurrence_id
            )
            if loaded:
                loaded_count += 1
                if adapter_type_val and isinstance(adapter_type_val, str):
                    loaded_adapter_types.add(adapter_type_val)

        if loaded_count > 0:
            logger.info(f"Loaded {loaded_count} saved adapters from graph for occurrence {current_occurrence_id}")

        # Fallback: Load adapters from CIRIS_ADAPTER env var that aren't in the graph
        # This handles the case where setup wizard saved to .env but adapters weren't persisted to graph
        env_loaded_count = await _load_adapters_from_env_fallback(
            runtime, config_service, adapter_manager, bootstrap_ids, adapter_ids, current_occurrence_id
        )
        if env_loaded_count > 0:
            logger.info(f"Loaded {env_loaded_count} adapters from CIRIS_ADAPTER env var (not in graph)")

    except Exception as e:
        logger.error(f"Error loading saved adapters from graph: {e}", exc_info=True)


async def prime_tool_envelope_grant(runtime: Any, after_setup: bool = False) -> None:
    """Resolve the enabled-tool set every task envelope enumerates, or fail startup.

    FSD/TASK_ENVELOPE.md §8 "cold-cache issuance": a task issued before the
    tool registry was observed carries an EMPTY grant, and with the dispatch
    gate enforcing (CIRISAgent#1366 item 19) that task can run no tool. Runs
    after every adapter has registered its tool services and before the
    processors can create a task. An empty sweep here means the registry is
    not wired, never "this deployment enabled nothing" (the core secrets tool
    is always registered): startup fails rather than issue empty envelopes.

    ``after_setup`` is the resume path after the setup wizard: the boot was
    first-run and skipped this step, and now the agent is about to run tasks.
    """
    if not after_setup and _first_run_this_boot(runtime):
        logger.info("First-run mode: tool envelope grant not primed (no tasks run before setup)")
        return
    from ciris_engine.logic.infrastructure.authorization.enabled_tools import prime_enabled_tools

    bus_manager = getattr(runtime, "bus_manager", None)
    tool_bus = getattr(bus_manager, "tool", None) if bus_manager is not None else None
    granted = await prime_enabled_tools(tool_bus, force=True)
    if not granted:
        raise RuntimeError(
            "Tool envelope grant could not be resolved (empty tool registry): every task would be "
            "issued an empty grant and the dispatch gate would deny all tools. Refusing to start."
        )
    logger.info("Tool envelope grant primed: %d tools", len(granted))


async def populate_context_enrichment_cache(runtime: Any) -> None:
    """Populate the context enrichment cache at startup.

    This pre-runs context enrichment tools (like ha_list_entities)
    so their results are cached and immediately available for the first thought.
    This prevents startup latency where the first thought has to wait 200-400ms
    for each enrichment tool.

    Non-critical: If this fails, enrichment will run on first thought instead.
    """
    from ciris_engine.logic.setup.first_run import is_first_run

    if _first_run_this_boot(runtime):
        logger.info("First-run mode: Skipping context enrichment cache population")
        return

    try:
        # Collect available tools first
        from ciris_engine.logic.context.system_snapshot_helpers import (
            _collect_available_tools,
            populate_enrichment_cache_at_startup,
        )

        available_tools = await _collect_available_tools(runtime)

        if not available_tools:
            logger.info("No adapter tools available, skipping enrichment cache population")
            return

        await populate_enrichment_cache_at_startup(runtime, available_tools)
        logger.info("Context enrichment cache populated successfully")
    except Exception as e:
        # Non-critical - just log and continue
        logger.warning(f"Failed to populate context enrichment cache: {e}")
