"""
Runtime Adapter Management

Provides dynamic adapter loading/unloading capabilities during runtime,
extending the existing processor control capabilities with adapter lifecycle management.
"""

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple, Union

import aiofiles

from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

from dataclasses import dataclass, field
from datetime import datetime

from ciris_engine.logic.adapters import load_adapter
from ciris_engine.logic.config import ConfigBootstrap
from ciris_engine.logic.infrastructure.authorization.enabled_tools import prime_enabled_tools
from ciris_engine.logic.registries.base import Priority, SelectionStrategy
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.adapters.registration import AdapterServiceRegistration
from ciris_engine.schemas.adapters.runtime_context import AdapterStartupContext
from ciris_engine.schemas.api.config_security import ConfigSecurity
from ciris_engine.schemas.infrastructure.base import ServiceRegistration
from ciris_engine.schemas.runtime.adapter_management import (
    AdapterConfig,
    AdapterMetrics,
    AdapterOperationResult,
    CommunicationAdapterInfo,
    CommunicationAdapterStatus,
    RuntimeAdapterStatus,
)
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.core.runtime import AdapterInfo, AdapterStatus

logger = logging.getLogger(__name__)

# Sensitive field patterns per adapter type for config sanitization
SENSITIVE_FIELDS_BY_ADAPTER_TYPE: Dict[str, List[str]] = {
    "discord": ["bot_token", "token", "api_key", "secret"],
    "api": ["api_key", "secret_key", "auth_token", "password"],
    "cli": ["password", "secret"],
}

# Default patterns when adapter type is not in the mapping
DEFAULT_SENSITIVE_PATTERNS: List[str] = ["token", "password", "secret", "api_key"]

# Mask value for sensitive fields
MASKED_VALUE = "***MASKED***"

#: How long an adapter whose start failed gets to stop. Its stop() was written for an adapter that runs; whether it
#: returns for one that came up halfway is not known for every type, and the load must answer either way.
FAILED_START_STOP_SECONDS = 15.0


def _should_mask_field(key: str, sensitive_patterns: List[str]) -> bool:
    """Check if a field key should be masked based on sensitive patterns.

    Args:
        key: The field key to check
        sensitive_patterns: List of substrings that indicate a sensitive field

    Returns:
        True if the key contains any sensitive pattern (case-insensitive)
    """
    key_lower = key.lower()
    return any(pattern in key_lower for pattern in sensitive_patterns) or ConfigSecurity.is_secret_member(key)


def _sanitize_dict(data: Dict[str, Any], sensitive_patterns: List[str]) -> Dict[str, Any]:
    """Sanitize a dictionary by masking sensitive fields.

    Args:
        data: Dictionary to sanitize
        sensitive_patterns: List of substrings that indicate a sensitive field

    Returns:
        New dictionary with sensitive values masked
    """
    sanitized: Dict[str, Any] = {}
    for key, value in data.items():
        if _should_mask_field(key, sensitive_patterns):
            sanitized[key] = MASKED_VALUE if value else None
        else:
            sanitized[key] = ConfigSecurity.without_url_password(value)
    return sanitized


def _is_primitive(value: Any) -> bool:
    """What AdapterConfig.settings may hold: str, int, float, bool, None or a list of strings."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def masked_adapter_config(adapter_type: str, config_params: Optional[AdapterConfig]) -> AdapterConfig:
    """An adapter's settings as they may be shown: secrets masked, `adapter_config` merged in for a flat display.

    For every adapter, whether it was loaded later or started with the agent. The second kind was handed out as it
    is until 3.1.2, a Discord bot's token among it.
    """
    if not config_params:
        return AdapterConfig(adapter_type=adapter_type, enabled=False)
    patterns = [*DEFAULT_SENSITIVE_PATTERNS, *SENSITIVE_FIELDS_BY_ADAPTER_TYPE.get(adapter_type, [])]
    settings = {
        **_sanitize_dict(config_params.settings or {}, patterns),
        **_sanitize_dict(config_params.adapter_config or {}, patterns),
    }
    return AdapterConfig(
        adapter_type=config_params.adapter_type,
        enabled=config_params.enabled,
        settings={k: v for k, v in settings.items() if _is_primitive(v)},
        adapter_config=None,  # Flattened into settings
    )


@dataclass
class AdapterInstance:
    """Information about a loaded adapter instance"""

    adapter_id: str
    adapter_type: str
    adapter: Any  # Actually Service but also needs BaseAdapterProtocol methods
    config_params: AdapterConfig  # Adapter-specific settings
    loaded_at: datetime
    is_running: bool = False
    services_registered: List[str] = field(default_factory=list)
    providers: List[Any] = field(default_factory=list)  # the services themselves, to take them off again
    lifecycle_task: Optional[asyncio.Task[Any]] = field(default=None, init=False)
    lifecycle_runner: Optional[asyncio.Task[Any]] = field(default=None, init=False)

    def __post_init__(self) -> None:
        # services_registered is now properly initialized with default_factory
        pass


def type_of(adapter: Any) -> str:
    """The name of an adapter that came with the start: what it says itself, else what its class is called."""
    said = getattr(type(adapter), "adapter_type", None)
    return (
        said if isinstance(said, str) else type(adapter).__name__.lower().replace("platform", "").replace("adapter", "")
    )


def name_of(adapter: Any) -> str:
    """The name an adapter is enabled by (CIRIS_ADAPTER): that of its folder."""
    parts = type(adapter).__module__.split(".")
    for folder in ("ciris_adapters", "adapters"):
        if folder in parts[:-1]:
            return parts[parts.index(folder) + 1]
    return type_of(adapter)


class AdapterManagerInterface:
    """Interface for runtime adapter management operations"""

    async def load_adapter(
        self, adapter_type: str, adapter_id: str, config_params: Optional[AdapterConfig] = None
    ) -> AdapterOperationResult:
        """Load and start a new adapter instance"""
        raise NotImplementedError("This is an interface method")

    async def unload_adapter(self, adapter_id: str) -> AdapterOperationResult:
        """Stop and unload an adapter instance"""
        raise NotImplementedError("This is an interface method")

    async def reload_adapter(
        self, adapter_id: str, config_params: Optional[AdapterConfig] = None
    ) -> AdapterOperationResult:
        """Reload an adapter with new configuration"""
        raise NotImplementedError("This is an interface method")

    async def list_adapters(self) -> List[RuntimeAdapterStatus]:
        """List all loaded adapter instances"""
        raise NotImplementedError("This is an interface method")

    async def get_adapter_status(self, adapter_id: str) -> Optional[RuntimeAdapterStatus]:
        """Get detailed status of a specific adapter"""
        raise NotImplementedError("This is an interface method")


class RuntimeAdapterManager(AdapterManagerInterface):
    """Manages runtime adapter lifecycle with configuration support"""

    def __init__(self, runtime: "CIRISRuntime", time_service: TimeServiceProtocol) -> None:
        self.runtime = runtime
        self.time_service = time_service
        self.loaded_adapters: Dict[str, AdapterInstance] = {}
        self._adapter_counter = 0
        self._config_listener_registered = False
        # Set to hold background tasks and prevent garbage collection
        self._background_tasks: Set[asyncio.Task[Any]] = set()
        # Register for config changes after initialization
        self._register_config_listener()

    async def load_adapter(
        self,
        adapter_type: str,
        adapter_id: str,
        config_params: Optional[AdapterConfig] = None,
        auto_start: bool = True,
    ) -> AdapterOperationResult:
        """Load a new adapter instance, starting it unless auto_start is False.

        Args:
            adapter_type: Adapter type (cli, discord, api, etc.)
            adapter_id: Unique ID for the adapter
            config_params: Optional configuration parameters
            auto_start: If True (default) start the adapter immediately. If
                False, register it without calling adapter.start() — used by
                the /v1/system/adapters API and the adapter_manifest QA probe,
                which must NOT bind network ports (e.g. the a2a adapter's
                uvicorn server) just to verify a manifest loads.

        Returns:
            Dict with success status and details
        """
        try:
            if adapter_id in self.loaded_adapters:
                logger.warning(f"Adapter with ID '{adapter_id}' already exists")
                return AdapterOperationResult(
                    success=False,
                    adapter_id=adapter_id,
                    adapter_type=adapter_type,
                    message=f"Adapter with ID '{adapter_id}' already exists",
                    error=f"Adapter with ID '{adapter_id}' already exists",
                    details={},
                )

            logger.info(f"Loading adapter: type={adapter_type}, id={adapter_id}")

            adapter_class = load_adapter(adapter_type)

            # Create AdapterStartupContext for the adapter
            from ciris_engine.schemas.config.essential import EssentialConfig

            # Get essential_config - it must exist
            essential_config = getattr(self.runtime, "essential_config", None)
            if not essential_config:
                # Create minimal essential config if not present (all fields have defaults)
                essential_config = EssentialConfig()

            startup_context = AdapterStartupContext(
                essential_config=essential_config,
                modules_to_load=getattr(self.runtime, "modules_to_load", []),
                startup_channel_id=getattr(self.runtime, "startup_channel_id", ""),
                debug=getattr(self.runtime, "debug", False),
                bus_manager=getattr(self.runtime, "bus_manager", None),
                time_service=self.time_service,
                service_registry=getattr(self.runtime, "service_registry", None),
            )

            # Build adapter kwargs from config
            # For complex adapters (MCP), use adapter_config for nested structures
            # For simple adapters, use settings for flat primitives
            adapter_kwargs: Dict[str, Any] = {}
            if config_params:
                # First add simple settings as kwargs
                if config_params.settings:
                    adapter_kwargs.update(config_params.settings)
                # For adapters that need nested configs (MCP), pass adapter_config
                if config_params.adapter_config:
                    adapter_kwargs["adapter_config"] = config_params.adapter_config

            # All adapters must support context - no fallback
            # Type ignore: adapter_class is dynamically loaded, mypy can't verify constructor signature
            adapter = adapter_class(self.runtime, context=startup_context, **adapter_kwargs)  # type: ignore[call-arg]

            # Restore environment variables from saved adapter config BEFORE start().
            # Configurable adapters (e.g. Home Assistant) store tokens/URLs in os.environ
            # via apply_config() during the wizard, but env vars are lost on restart.
            # Re-apply them so adapter.start() -> initialize() can find them.
            if config_params and config_params.adapter_config:
                self._restore_env_vars_from_config(adapter_id, config_params.adapter_config, adapter_type=adapter_type)

            instance = AdapterInstance(
                adapter_id=adapter_id,
                adapter_type=adapter_type,
                adapter=adapter,
                config_params=config_params or AdapterConfig(adapter_type=adapter_type, enabled=True),
                loaded_at=self.time_service.now(),
            )

            if auto_start:
                try:
                    await adapter.start()
                except Exception:
                    await self._stop_after_a_failed_start(adapter_id, adapter)
                    raise

                # For Discord adapters, we need to run the lifecycle to establish connection
                if adapter_type == "discord" and hasattr(adapter, "run_lifecycle"):
                    logger.info(f"Starting lifecycle for Discord adapter {adapter_id}")
                    # Create a task that the Discord adapter will wait on
                    # This mimics the behavior when running from main.py
                    agent_task = asyncio.create_task(asyncio.Event().wait())
                    instance.lifecycle_task = agent_task

                    # Store the lifecycle runner task
                    instance.lifecycle_runner = asyncio.create_task(
                        adapter.run_lifecycle(agent_task), name=f"discord_lifecycle_{adapter_id}"
                    )

                    # Don't wait here - let it run in the background
                    logger.info(f"Discord adapter {adapter_id} lifecycle started in background")
            else:
                logger.info(f"Adapter {adapter_id} loaded with auto_start=False — not started")

            instance.is_running = auto_start

            self._register_adapter_services(instance)
            # Whoever switches a tool on and asks for it at once was told "it is not one of the tools I may use here":
            # the list of granted tools was read again only when a request found it more than a minute old.
            await prime_enabled_tools(force=True)

            # Refresh context enrichment cache in background (non-blocking)
            # This ensures newly loaded adapter tools are cached immediately
            # Store task in set to prevent garbage collection (SonarCloud S5765)
            task = asyncio.create_task(
                self._refresh_enrichment_cache_for_adapter(instance),
                name=f"refresh_enrichment_cache_{adapter_id}",
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

            # Save adapter config to graph
            await self._save_adapter_config_to_graph(
                adapter_id, adapter_type, config_params or AdapterConfig(adapter_type=adapter_type, enabled=True)
            )

            # Don't add dynamically loaded adapters to runtime.adapters
            # to avoid duplicate bootstrap entries in control_service
            # self.runtime.adapters.append(adapter)
            self.loaded_adapters[adapter_id] = instance

            logger.info(
                f"Successfully loaded{' and started' if auto_start else ''} adapter {adapter_id} "
                f"(adapter_manager id: {id(self)})"
            )
            return AdapterOperationResult(
                success=True,
                adapter_id=adapter_id,
                adapter_type=adapter_type,
                message=f"Successfully loaded adapter with {len(instance.services_registered)} services",
                error=None,
                details={"loaded_at": instance.loaded_at.isoformat(), "services": len(instance.services_registered)},
            )

        except Exception as e:
            logger.error(f"Failed to load adapter {adapter_type} with ID {adapter_id}: {e}", exc_info=True)
            return AdapterOperationResult(
                success=False,
                adapter_id=adapter_id,
                adapter_type=adapter_type,
                message=f"Failed to load adapter: {str(e)}",
                error=str(e),
                details={},
            )

    async def _stop_after_a_failed_start(self, adapter_id: str, adapter: Any) -> None:
        """A start that failed halfway leaves what it had begun, and the adapter is on no list from which it could be
        unloaded (CIRISAgent#1579): services that run on, and for an API adapter the errors meant for the chat. Stop it.

        Bounded, and it never raises: what is reported is why the start failed.
        """
        try:
            await asyncio.wait_for(adapter.stop(), timeout=FAILED_START_STOP_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "Adapter %s did not stop within %.0fs after its start failed", adapter_id, FAILED_START_STOP_SECONDS
            )
        except Exception as stop_error:
            logger.warning("Adapter %s could not be stopped after its start failed: %s", adapter_id, stop_error)

    def _create_adapter_operation_result(
        self,
        success: bool,
        adapter_id: str,
        adapter_type: str,
        message: str,
        error: Optional[str] = None,
        details: Optional[JSONDict] = None,
    ) -> AdapterOperationResult:
        """Factory method for consistent AdapterOperationResult creation with strict typing."""
        return AdapterOperationResult(
            success=success,
            adapter_id=adapter_id,
            adapter_type=adapter_type,
            message=message,
            error=error,
            details=details or {},
        )

    def _validate_adapter_unload_eligibility(self, adapter_id: str) -> Optional[AdapterOperationResult]:
        """Check if adapter can be safely unloaded - fail fast if not eligible.

        Returns None if eligible, AdapterOperationResult with error if not eligible.
        """
        if adapter_id not in self.loaded_adapters:
            # NOT an error condition. Unload is a converge-to-absent operation:
            # if the adapter is already absent, the caller's intent is satisfied.
            # This is DELETE semantics, and it is reached routinely — a retry, a
            # double-unload during teardown, or two callers racing the same id.
            #
            # It was logged at WARNING here and re-logged at ERROR by the API
            # route, which made ordinary teardown emit incidents: a Staged QA run
            # with a 100% pass rate failed anyway because the incident gate
            # counted them (2026-08-02, sqlite leg; postgres passed the same
            # code, which is what gives the race away).
            #
            # `reason` lets the caller distinguish "already gone" from a genuine
            # unload failure, so real failures keep their ERROR and this one does
            # not. Downgraded to INFO rather than silenced — a stale adapter id
            # is still worth seeing, just not worth failing a run over.
            logger.info(
                "Adapter '%s' was not loaded; nothing to unload. Loaded: %s",
                adapter_id,
                list(self.loaded_adapters.keys()),
            )
            return self._create_adapter_operation_result(
                success=False,
                adapter_id=adapter_id,
                adapter_type="unknown",
                message=f"Adapter with ID '{adapter_id}' not found",
                error=f"Adapter with ID '{adapter_id}' not found",
                details={"reason": "not_loaded"},
            )

        instance = self.loaded_adapters[adapter_id]
        communication_adapter_types = {"discord", "api", "cli"}

        if instance.adapter_type not in communication_adapter_types:
            return None  # Non-communication adapters are always eligible

        # Count remaining communication adapters from dynamically loaded adapters
        remaining_comm_adapters = sum(
            1
            for aid, inst in self.loaded_adapters.items()
            if aid != adapter_id and inst.adapter_type in communication_adapter_types
        )

        # Also count bootstrap adapters from runtime.adapters (these are NOT in loaded_adapters)
        if hasattr(self.runtime, "adapters") and self.runtime.adapters:
            for bootstrap_adapter in self.runtime.adapters:
                adapter_type = getattr(bootstrap_adapter, "adapter_type", None)
                adapter_class = type(bootstrap_adapter).__name__
                logger.warning(f"Bootstrap adapter check: class={adapter_class}, adapter_type={adapter_type}")
                # Check both adapter_type attribute and class name patterns
                if adapter_type in communication_adapter_types:
                    remaining_comm_adapters += 1
                elif (
                    "api" in adapter_class.lower()
                    or "cli" in adapter_class.lower()
                    or "discord" in adapter_class.lower()
                ):
                    remaining_comm_adapters += 1
                    logger.warning(f"Counted bootstrap adapter {adapter_class} based on class name")

        logger.warning(
            f"Adapter unload eligibility check: adapter_id={adapter_id}, "
            f"remaining_comm_adapters={remaining_comm_adapters}"
        )

        if remaining_comm_adapters == 0:
            error_msg = f"Unable to unload last adapter providing COMM service: {adapter_id}"
            logger.error(error_msg)
            return self._create_adapter_operation_result(
                success=False,
                adapter_id=adapter_id,
                adapter_type=instance.adapter_type,
                message=error_msg,
                error=error_msg,
            )

        return None  # Eligible for unload

    def _take_over(self, adapter_id: str) -> None:
        """Make a tool that came with the start one that can be taken off.

        Such an adapter is not among the loaded ones, so switching it off said "already gone": it went on, and came back
        with every start. Only those with nothing but tools: a chat platform has a connection of its own to end.
        """
        if adapter_id in self.loaded_adapters or not adapter_id.endswith("_bootstrap"):
            return
        for adapter in getattr(self.runtime, "adapters", None) or []:
            if f"{type_of(adapter)}_bootstrap" != adapter_id or not hasattr(adapter, "get_services_to_register"):
                continue
            services = adapter.get_services_to_register()
            if services and all(self._get_service_type_value(service) == ServiceType.TOOL for service in services):
                name = name_of(adapter)
                instance = AdapterInstance(
                    adapter_id=adapter_id,
                    adapter_type=name,
                    adapter=adapter,
                    config_params=AdapterConfig(adapter_type=name, enabled=True),
                    loaded_at=self.time_service.now(),
                    is_running=True,
                )
                instance.providers = [getattr(service, "provider", adapter) for service in services]
                instance.services_registered = [self._build_service_key(service, instance) for service in services]
                self.loaded_adapters[adapter_id] = instance
            return

    async def _cancel_adapter_lifecycle_tasks(self, adapter_id: str, instance: AdapterInstance) -> None:
        """Cancel all lifecycle tasks for an adapter instance - no fallbacks, strict cancellation."""
        if hasattr(instance, "lifecycle_runner") and instance.lifecycle_runner is not None:
            logger.debug(f"Cancelling lifecycle runner for {adapter_id}")
            instance.lifecycle_runner.cancel()
            try:
                await instance.lifecycle_runner
            except asyncio.CancelledError:
                # Expected when we cancel the task - this is the only acceptable exception
                pass

        if hasattr(instance, "lifecycle_task") and instance.lifecycle_task is not None:
            logger.debug(f"Cancelling lifecycle task for {adapter_id}")
            instance.lifecycle_task.cancel()
            try:
                await instance.lifecycle_task
            except asyncio.CancelledError:
                # Expected when we cancel the task - this is the only acceptable exception
                pass

    async def _cleanup_adapter_from_runtime(self, adapter_id: str, instance: AdapterInstance) -> None:
        """Remove adapter from runtime.adapters list and clean up references - fail fast on issues."""
        from ciris_engine.logic.context.system_snapshot_helpers import get_enrichment_cache

        # Stop adapter if running
        if instance.is_running:
            await instance.adapter.stop()
            instance.is_running = False

        # Unregister services
        self._unregister_adapter_services(instance)
        await prime_enabled_tools(force=True)
        get_enrichment_cache().forget(instance.adapter_type)  # what a switched-off tool said is not of now

        # Remove from runtime adapters list (if present)
        if hasattr(self.runtime, "adapters"):
            for i, adapter in enumerate(self.runtime.adapters):
                if adapter is instance.adapter:
                    self.runtime.adapters.pop(i)
                    break

        # Off the list first: its configuration going is a change of the configuration too, and an adapter on the list is
        # loaded anew for that. So each one that was switched off came back in the same moment.
        del self.loaded_adapters[adapter_id]
        await self._remove_adapter_config_from_graph(adapter_id)

    async def unload_adapter(self, adapter_id: str) -> AdapterOperationResult:
        """Stop and unload an adapter instance using helper functions for reduced complexity.

        Args:
            adapter_id: Unique identifier of the adapter to unload

        Returns:
            AdapterOperationResult with success status and details
        """
        logger.warning(
            f"RuntimeAdapterManager.unload_adapter called: adapter_id={adapter_id}, "
            f"loaded_adapters={list(self.loaded_adapters.keys())}, "
            f"adapter_manager_id={id(self)}"
        )
        try:
            self._take_over(adapter_id)
            # Validate adapter eligibility - fail fast if not eligible
            eligibility_error = self._validate_adapter_unload_eligibility(adapter_id)
            if eligibility_error is not None:
                return eligibility_error

            # Get instance (guaranteed to exist after validation)
            instance = self.loaded_adapters[adapter_id]
            logger.info(f"Unloading adapter {adapter_id}")

            # Cancel lifecycle tasks
            await self._cancel_adapter_lifecycle_tasks(adapter_id, instance)

            # Clean up adapter from runtime
            await self._cleanup_adapter_from_runtime(adapter_id, instance)

            logger.info(f"Successfully unloaded adapter {adapter_id}")
            return self._create_adapter_operation_result(
                success=True,
                adapter_id=adapter_id,
                adapter_type=instance.adapter_type,
                message=f"Successfully unloaded adapter with {len(instance.services_registered)} services unregistered",
                details={"services_unregistered": len(instance.services_registered), "was_running": True},
            )

        except asyncio.CancelledError:
            # Re-raise CancelledError to properly propagate cancellation - no logging needed
            logger.debug(f"Adapter unload for {adapter_id} was cancelled")
            raise
        except Exception as e:
            logger.error(f"Failed to unload adapter {adapter_id}: {e}", exc_info=True)
            return self._create_adapter_operation_result(
                success=False,
                adapter_id=adapter_id,
                adapter_type="unknown",
                message=f"Failed to unload adapter: {str(e)}",
                error=str(e),
            )

    async def reload_adapter(
        self, adapter_id: str, config_params: Optional[AdapterConfig] = None
    ) -> AdapterOperationResult:
        """Reload an adapter with new configuration

        Args:
            adapter_id: Unique identifier of the adapter to reload
            config_params: New configuration parameters

        Returns:
            Dict with success status and details
        """
        try:
            if adapter_id not in self.loaded_adapters:
                return AdapterOperationResult(
                    success=False,
                    adapter_id=adapter_id,
                    adapter_type="unknown",
                    message=f"Adapter with ID '{adapter_id}' not found",
                    error=f"Adapter with ID '{adapter_id}' not found",
                    details={},
                )

            instance = self.loaded_adapters[adapter_id]
            adapter_type = instance.adapter_type

            logger.info(f"Reloading adapter {adapter_id} with new config")

            unload_result = await self.unload_adapter(adapter_id)
            if not unload_result.success:
                return unload_result

            load_result = await self.load_adapter(adapter_type, adapter_id, config_params)

            if load_result.success:
                logger.info(f"Successfully reloaded adapter {adapter_id}")

            return load_result

        except Exception as e:
            logger.error(f"Failed to reload adapter {adapter_id}: {e}", exc_info=True)
            return AdapterOperationResult(
                success=False,
                adapter_id=adapter_id,
                adapter_type="unknown",
                message=f"Failed to reload adapter: {str(e)}",
                error=str(e),
                details={},
            )

    async def list_adapters(self) -> List[RuntimeAdapterStatus]:
        """List all loaded adapter instances

        Returns:
            List of adapter information dictionaries
        """
        logger.debug(
            "[ADAPTER_MGR_LIST] Starting list_adapters, loaded_adapters has %d entries: %s",
            len(self.loaded_adapters),
            list(self.loaded_adapters.keys()),
        )
        try:
            adapters = []
            for adapter_id, instance in self.loaded_adapters.items():
                logger.info(
                    "[ADAPTER_MGR_LIST]   Processing %s: type=%s running=%s",
                    adapter_id,
                    instance.adapter_type,
                    instance.is_running,
                )
                try:
                    if hasattr(instance.adapter, "is_healthy"):
                        is_healthy = await instance.adapter.is_healthy()
                        health_status = "healthy" if is_healthy else "error"
                    elif instance.is_running:
                        health_status = "active"
                    else:
                        health_status = "stopped"
                except Exception:
                    health_status = "error"

                metrics: Optional[AdapterMetrics] = None
                if health_status == "healthy":
                    uptime_seconds = (self.time_service.now() - instance.loaded_at).total_seconds()
                    metrics = AdapterMetrics(
                        uptime_seconds=uptime_seconds,
                        messages_processed=0,  # Would need to track this
                        errors_count=0,  # Would need to track this
                    )

                # Get tools from adapter if it has a tool service
                tools = None
                try:
                    has_tool_service = hasattr(instance.adapter, "tool_service")
                    tool_service_value = getattr(instance.adapter, "tool_service", None) if has_tool_service else None
                    logger.debug(
                        f"[TOOL_DISCOVERY] Adapter {adapter_id}: has_tool_service={has_tool_service}, tool_service={type(tool_service_value).__name__ if tool_service_value else None}"
                    )

                    if has_tool_service and tool_service_value:
                        tool_service = tool_service_value
                        if hasattr(tool_service, "get_all_tool_info"):
                            logger.debug(f"[TOOL_DISCOVERY] Adapter {adapter_id}: calling get_all_tool_info()")
                            tool_infos = await tool_service.get_all_tool_info()
                            logger.debug(
                                f"[TOOL_DISCOVERY] Adapter {adapter_id}: got {len(tool_infos) if tool_infos else 0} tools"
                            )
                            tools = tool_infos  # Pass ToolInfo objects directly, not just names
                        elif hasattr(tool_service, "list_tools"):
                            logger.debug(f"[TOOL_DISCOVERY] Adapter {adapter_id}: calling list_tools()")
                            tool_names = await tool_service.list_tools()
                            logger.debug(
                                f"[TOOL_DISCOVERY] Adapter {adapter_id}: got {len(tool_names) if tool_names else 0} tool names"
                            )
                            # Convert string names to ToolInfo objects for schema compliance
                            from ciris_engine.schemas.adapters.tools import ToolInfo, ToolParameterSchema

                            tools = [
                                ToolInfo(
                                    name=name,
                                    description="",
                                    parameters=ToolParameterSchema(type="object", properties={}, required=[]),
                                )
                                for name in tool_names
                            ]
                        else:
                            logger.warning(
                                f"[TOOL_DISCOVERY] Adapter {adapter_id}: tool_service has no get_all_tool_info or list_tools"
                            )
                    else:
                        logger.debug(f"[TOOL_DISCOVERY] Adapter {adapter_id}: no tool_service available")
                except Exception as e:
                    logger.warning(f"Failed to get tools for adapter {adapter_id}: {e}", exc_info=True)

                # Safely sanitize config params - don't let validation errors crash the list
                try:
                    sanitized_config = self._sanitize_config_params(instance.adapter_type, instance.config_params)
                except Exception as config_err:
                    logger.warning(f"[ADAPTER_MGR_LIST] Failed to sanitize config for {adapter_id}: {config_err}")
                    # Create a minimal fallback config
                    sanitized_config = AdapterConfig(adapter_type=instance.adapter_type, enabled=instance.is_running)

                # Check if adapter needs re-authentication (e.g., OAuth token expired)
                needs_reauth = False
                reauth_reason = None
                try:
                    has_get_status = hasattr(instance.adapter, "get_status")
                    logger.info(f"[ADAPTER_MGR_LIST] {adapter_id}: has_get_status={has_get_status}")
                    if has_get_status:
                        adapter_status = instance.adapter.get_status()
                        logger.info(f"[ADAPTER_MGR_LIST] {adapter_id}: adapter_status type={type(adapter_status)}")
                        needs_reauth = getattr(adapter_status, "needs_reauth", False)
                        reauth_reason = getattr(adapter_status, "reauth_reason", None)
                        logger.info(
                            f"[ADAPTER_MGR_LIST] {adapter_id} get_status: needs_reauth={needs_reauth}, reason={reauth_reason}"
                        )
                except Exception as status_err:
                    logger.warning(
                        f"[ADAPTER_MGR_LIST] Failed to get status for {adapter_id}: {status_err}", exc_info=True
                    )

                # Get auth step info from manifest
                has_auth_step, auth_step_id = self._get_auth_step_info(instance.adapter_type)
                logger.info(
                    f"[ADAPTER_MGR_LIST] {adapter_id}: has_auth_step={has_auth_step}, auth_step_id={auth_step_id}"
                )

                adapters.append(
                    RuntimeAdapterStatus(
                        adapter_id=adapter_id,
                        adapter_type=instance.adapter_type,
                        is_running=instance.is_running,
                        loaded_at=instance.loaded_at,
                        services_registered=instance.services_registered,
                        config_params=sanitized_config,
                        metrics=metrics,
                        last_activity=None,
                        tools=tools,
                        needs_reauth=needs_reauth,
                        reauth_reason=reauth_reason,
                        has_auth_step=has_auth_step,
                        auth_step_id=auth_step_id,
                    )
                )

            return adapters

        except Exception as e:
            logger.error(f"Failed to list adapters: {e}", exc_info=True)
            return []

    async def _determine_adapter_health_status(self, instance: AdapterInstance) -> tuple[str, JSONDict]:
        """Determine adapter health status and details - fail fast on issues."""
        health_details: JSONDict = {}

        try:
            if hasattr(instance.adapter, "is_healthy"):
                is_healthy = await instance.adapter.is_healthy()
                health_status = "healthy" if is_healthy else "error"
            elif instance.is_running:
                health_status = "active"
            else:
                health_status = "stopped"
        except Exception as e:
            health_status = "error"
            health_details["error"] = str(e)

        return health_status, health_details

    def _extract_adapter_service_details(self, instance: AdapterInstance) -> List[JSONDict]:
        """Extract service registration details from adapter - fail fast on invalid data."""
        try:
            if not hasattr(instance.adapter, "get_services_to_register"):
                return [{"info": "Adapter does not provide service registration details"}]

            registrations = instance.adapter.get_services_to_register()
            service_details = []

            for reg in registrations:
                service_details.append(
                    {
                        "service_type": (
                            reg.service_type.value if hasattr(reg.service_type, "value") else str(reg.service_type)
                        ),
                        "priority": reg.priority.name if hasattr(reg.priority, "name") else str(reg.priority),
                        "handlers": reg.handlers,
                        "capabilities": reg.capabilities,
                    }
                )

            return service_details

        except Exception as e:
            return [{"error": f"Failed to get service registrations: {e}"}]

    async def _get_adapter_tools_info(self, adapter_id: str, instance: AdapterInstance) -> Optional[List[Any]]:
        """Get tool information from adapter if available - strict typing, no fallbacks.

        Checks multiple sources for tool services:
        1. adapter.tool_service (legacy pattern)
        2. Service registrations with service_type=TOOL
        """
        try:
            tool_services: List[Any] = []

            # Check legacy tool_service attribute
            if hasattr(instance.adapter, "tool_service") and instance.adapter.tool_service:
                tool_services.append(instance.adapter.tool_service)

            # Check service registrations for TOOL type providers
            if hasattr(instance.adapter, "get_services_to_register"):
                try:
                    registrations = instance.adapter.get_services_to_register()
                    for reg in registrations:
                        if hasattr(reg, "service_type"):
                            svc_type = str(getattr(reg.service_type, "value", reg.service_type)).lower()
                            if svc_type == "tool" and hasattr(reg, "provider") and reg.provider:
                                if reg.provider not in tool_services:
                                    tool_services.append(reg.provider)
                except Exception as e:
                    logger.debug(f"Error getting service registrations for tools: {e}")

            if not tool_services:
                return None

            # Collect tool info from all tool services
            all_tools: List[Any] = []
            from ciris_engine.schemas.adapters.tools import ToolInfo, ToolParameterSchema

            for tool_service in tool_services:
                if hasattr(tool_service, "get_all_tool_info"):
                    tool_infos = await tool_service.get_all_tool_info()
                    if tool_infos:
                        all_tools.extend(tool_infos)
                elif hasattr(tool_service, "list_tools"):
                    tool_names = await tool_service.list_tools()
                    all_tools.extend(
                        [
                            ToolInfo(
                                name=name,
                                description="",
                                parameters=ToolParameterSchema(type="object", properties={}, required=[]),
                            )
                            for name in tool_names
                        ]
                    )

            return all_tools if all_tools else None

        except Exception as e:
            logger.warning(f"Failed to get tools for adapter {adapter_id}: {e}")
            return None

    def _create_adapter_metrics(self, instance: AdapterInstance, health_status: str) -> Optional[AdapterMetrics]:
        """Create adapter metrics based on health status - strict typing."""
        if health_status != "healthy":
            return None

        uptime_seconds = (self.time_service.now() - instance.loaded_at).total_seconds()

        return AdapterMetrics(
            uptime_seconds=uptime_seconds,
            messages_processed=0,  # Would need to track this in real implementation
            errors_count=0,  # Would need to track this in real implementation
            last_error=None,
        )

    def _transform_services_for_display(self, instance: AdapterInstance) -> List[str]:
        """Transform services_registered to clean display names.

        Converts internal format like 'global:tool:WeatherToolService' to
        clean names like 'TOOL', and also includes capabilities from
        service registrations.
        """
        clean_services: List[str] = []

        # First, transform the registered service strings
        for svc_str in instance.services_registered:
            # Format: 'global:tool:WeatherToolService'
            # Extract the service type (middle part)
            parts = svc_str.split(":")
            if len(parts) >= 2:
                # parts[1] is the service type (e.g., 'tool')
                service_type = parts[1].upper()
                if service_type not in clean_services:
                    clean_services.append(service_type)
            else:
                # Fallback: use the whole string
                clean_services.append(svc_str.upper())

        # Then, add capabilities from service registrations
        if hasattr(instance.adapter, "get_services_to_register"):
            try:
                registrations = instance.adapter.get_services_to_register()
                for reg in registrations:
                    if hasattr(reg, "capabilities") and reg.capabilities:
                        for cap in reg.capabilities:
                            if cap not in clean_services:
                                clean_services.append(cap)
            except Exception as e:
                logger.debug(f"Error getting capabilities for display: {e}")

        return clean_services

    async def get_adapter_status(self, adapter_id: str) -> Optional[RuntimeAdapterStatus]:
        """Get detailed status of a specific adapter

        Args:
            adapter_id: Unique identifier of the adapter

        Returns:
            Dict with detailed adapter status information
        """
        if adapter_id not in self.loaded_adapters:
            return None

        try:
            instance = self.loaded_adapters[adapter_id]

            # Determine health status using helper
            health_status, _ = await self._determine_adapter_health_status(instance)

            # Extract service details using helper
            _ = self._extract_adapter_service_details(instance)

            # Get tools information using helper
            tools = await self._get_adapter_tools_info(adapter_id, instance)

            # Create metrics using helper
            metrics = self._create_adapter_metrics(instance, health_status)

            return RuntimeAdapterStatus(
                adapter_id=adapter_id,
                adapter_type=instance.adapter_type,
                is_running=instance.is_running,
                loaded_at=instance.loaded_at,
                services_registered=instance.services_registered,
                config_params=self._sanitize_config_params(instance.adapter_type, instance.config_params),
                metrics=metrics,
                last_activity=None,
                tools=tools,
            )

        except Exception as e:
            logger.error(f"Failed to get adapter status for {adapter_id}: {e}", exc_info=True)
            return None

    def _sanitize_config_params(self, adapter_type: str, config_params: Optional[AdapterConfig]) -> AdapterConfig:
        return masked_adapter_config(adapter_type, config_params)

    def _get_auth_step_info(self, adapter_type: str) -> Tuple[bool, Optional[str]]:
        """Get authentication step info from adapter's manifest.

        Checks the adapter's manifest.json for interactive_config.steps to find
        auth steps (oauth or device_auth).

        Args:
            adapter_type: Type of adapter to check

        Returns:
            Tuple of (has_auth_step, auth_step_id).
        """
        try:
            # Look in ciris_adapters directory for manifest
            # On Android, __file__ might be in Chaquopy's extracted location
            this_file = Path(__file__)
            adapters_dir = this_file.parent.parent.parent.parent / "ciris_adapters"
            manifest_path = adapters_dir / adapter_type / "manifest.json"
            # Diagnostic breadcrumbs only (path resolution on Android/Chaquopy).
            # DEBUG level — at WARNING these landed in incidents_latest.log
            # thousands of times per soak window (#935).
            logger.debug(
                f"[AUTH_STEP_INFO] {adapter_type}: __file__={this_file}, adapters_dir={adapters_dir}, manifest_path={manifest_path}"
            )
            logger.debug(f"[AUTH_STEP_INFO] {adapter_type}: manifest exists={manifest_path.exists()}")

            if not manifest_path.exists():
                logger.debug(f"[AUTH_STEP_INFO] {adapter_type}: manifest not found, returning False")
                return False, None

            with open(manifest_path, encoding="utf-8") as f:
                manifest_data = json.load(f)

            interactive_config = manifest_data.get("interactive_config")
            logger.debug(f"[AUTH_STEP_INFO] {adapter_type}: has interactive_config={interactive_config is not None}")
            if not interactive_config:
                return False, None

            steps = interactive_config.get("steps", [])
            logger.debug(f"[AUTH_STEP_INFO] {adapter_type}: found {len(steps)} steps")
            for step in steps:
                step_type = step.get("step_type", "")
                if step_type in ("oauth", "device_auth"):
                    step_id = step.get("step_id")
                    logger.debug(f"[AUTH_STEP_INFO] {adapter_type}: found auth step type={step_type}, id={step_id}")
                    return True, step_id

            return False, None
        except Exception as e:
            logger.debug(f"[ADAPTER_MGR] Failed to get auth step info for {adapter_type}: {e}")
            return False, None

    async def load_adapter_from_template(
        self, template_name: str, adapter_id: Optional[str] = None
    ) -> AdapterOperationResult:
        """Load adapter configuration from an agent template

        Args:
            template_name: Name of the agent template to load
            adapter_id: Optional unique ID for the adapter

        Returns:
            Dict with load results
        """
        try:
            from pathlib import Path

            import yaml

            template_overlay_path = Path("ciris_templates") / f"{template_name}.yaml"
            adapter_types = []

            if template_overlay_path.exists():
                try:
                    async with aiofiles.open(template_overlay_path, "r", encoding="utf-8") as f:
                        content = await f.read()
                        template_data = yaml.safe_load(content) or {}

                    if "discord_config" in template_data or template_data.get("discord_config"):
                        adapter_types.append("discord")
                    if "api_config" in template_data or template_data.get("api_config"):
                        adapter_types.append("api")
                    if "cli_config" in template_data or template_data.get("cli_config"):
                        adapter_types.append("cli")
                except Exception:
                    adapter_types = ["discord", "api", "cli"]

            # Load template configuration
            bootstrap = ConfigBootstrap()
            _config = await bootstrap.load_essential_config()

            # Templates are not part of essential config anymore
            # This functionality has been removed
            return AdapterOperationResult(
                success=False,
                adapter_id=adapter_id or "template",
                adapter_type="template",
                message="Template loading has been removed. Use direct adapter configuration instead.",
                error="Template loading has been removed. Use direct adapter configuration instead.",
                details={},
            )

        except Exception as e:
            logger.error(f"Failed to load adapters from template {template_name}: {e}", exc_info=True)
            return AdapterOperationResult(
                success=False,
                adapter_id=adapter_id or "template",
                adapter_type="template",  # Default to "template" since this is template loading
                message=f"Failed to load template: {str(e)}",
                error=str(e),
                details={},
            )

    def _get_service_type_value(self, reg: Any) -> ServiceType:
        """Extract ServiceType enum from registration."""
        if hasattr(reg, "service_type") and isinstance(reg.service_type, ServiceType):
            return reg.service_type
        return ServiceType(str(reg.service_type))

    def _build_service_key(self, reg: Any, instance: AdapterInstance) -> str:
        """Build service key from registration."""
        service_type_str = reg.service_type.value if hasattr(reg.service_type, "value") else str(reg.service_type)
        provider_name = (
            reg.provider.__class__.__name__ if hasattr(reg, "provider") else instance.adapter.__class__.__name__
        )
        return f"{service_type_str}:{provider_name}"

    def _register_single_service(self, reg: Any, instance: AdapterInstance) -> None:
        """Register a single service from registration."""
        if not self.runtime.service_registry:
            return

        service_key = self._build_service_key(reg, instance)
        provider = getattr(reg, "provider", instance.adapter)
        priority = getattr(reg, "priority", Priority.NORMAL)
        capabilities = getattr(reg, "capabilities", [])

        if not hasattr(provider, "adapter_id"):
            provider.adapter_id = instance.adapter_id

        self.runtime.service_registry.register_service(
            service_type=self._get_service_type_value(reg),
            provider=provider,
            priority=priority,
            capabilities=capabilities,
            priority_group=getattr(reg, "priority_group", 0),
            strategy=getattr(reg, "strategy", SelectionStrategy.FALLBACK),
        )
        instance.providers.append(provider)
        instance.services_registered.append(f"global:{service_key}")
        logger.info(f"Registered {service_key} from adapter {instance.adapter_id}")

    def _register_adapter_services(self, instance: AdapterInstance) -> None:
        """Register services for an adapter instance"""
        try:
            if not self.runtime.service_registry:
                logger.error("ServiceRegistry not initialized. Cannot register adapter services.")
                return

            if not hasattr(instance.adapter, "get_services_to_register"):
                logger.warning(f"Adapter {instance.adapter_id} does not provide services to register")
                return

            registrations = instance.adapter.get_services_to_register()
            for reg in registrations:
                if not isinstance(reg, (ServiceRegistration, AdapterServiceRegistration)):
                    logger.error(
                        f"Adapter {instance.adapter.__class__.__name__} provided invalid ServiceRegistration: {reg}"
                    )
                    continue
                self._register_single_service(reg, instance)

        except Exception as e:
            logger.error(f"Error registering services for adapter {instance.adapter_id}: {e}", exc_info=True)

    async def _refresh_enrichment_cache_for_adapter(self, instance: AdapterInstance) -> None:
        """Refresh context enrichment cache for a newly loaded adapter.

        This runs in the background after an adapter is loaded to ensure
        its context_enrichment tools are cached immediately, rather than
        waiting for the first thought to trigger cache population.
        """
        try:
            from ciris_engine.logic.context.system_snapshot_helpers import (
                _collect_available_tools,
                _collect_enrichment_tools,
                _run_context_enrichment_tools,
                enrichment_cache_subject,
                get_enrichment_cache,
            )

            # Give the adapter a moment to fully initialize
            await asyncio.sleep(0.5)

            # Collect tools from this adapter
            available_tools = await _collect_available_tools(self.runtime)
            if not available_tools:
                logger.debug(f"No tools found for adapter {instance.adapter_id}")
                return

            # Find enrichment tools
            enrichment_tools = _collect_enrichment_tools(available_tools)
            if not enrichment_tools:
                logger.debug(f"No context_enrichment tools in adapter {instance.adapter_id}")
                return

            # Through the dispatch gate, as the system: no task owns this warm (#1366 item 19).
            subject = enrichment_cache_subject(available_tools, f"adapter-load:{instance.adapter_id}")
            await _run_context_enrichment_tools(self.runtime, available_tools, subject=subject)

            logger.info(
                f"[ENRICHMENT_CACHE] Refreshed cache after loading {instance.adapter_id}, "
                f"stats: {get_enrichment_cache().stats}"
            )

        except Exception as e:
            # Non-critical - just log and continue
            logger.warning(f"Failed to refresh enrichment cache for {instance.adapter_id}: {e}")

    def _unregister_adapter_services(self, instance: AdapterInstance) -> None:
        """Unregister services for an adapter instance"""
        try:
            if not self.runtime.service_registry:
                logger.warning("ServiceRegistry not available. Cannot unregister adapter services.")
                return

            # They used to stay, "would unregister" said the log: a tool that was switched off went on until the next
            # start, and one that was loaded again was there twice.
            for provider in instance.providers:
                self.runtime.service_registry.unregister_instance(provider)
            logger.info(f"Took off {instance.services_registered} of adapter {instance.adapter_id}")
            instance.providers.clear()
            instance.services_registered.clear()

        except Exception as e:
            logger.error(f"Error unregistering services for adapter {instance.adapter_id}: {e}", exc_info=True)

    async def get_adapter_info(self, adapter_id: str) -> Optional[AdapterInfo]:
        """Get detailed information about a specific adapter.

        Returns the full AdapterInfo with all fields populated:
        - status: Current adapter status (running, stopped, error, etc.)
        - started_at: When the adapter was loaded
        - messages_processed: Total messages processed (if tracked)
        - error_count: Total errors (if tracked)
        - last_error: Last error message (if any)
        - tools: List of tools provided by the adapter
        - config_params: Sanitized adapter configuration
        - services_registered: List of services registered by the adapter
        """
        if adapter_id not in self.loaded_adapters:
            return None

        try:
            instance = self.loaded_adapters[adapter_id]
            logger.debug(f"Getting adapter info for {adapter_id}: type={instance.adapter_type}")

            # Determine adapter status
            health_status, _ = await self._determine_adapter_health_status(instance)
            if health_status == "healthy":
                status = AdapterStatus.RUNNING
            elif health_status == "active":
                status = AdapterStatus.ACTIVE
            elif health_status == "stopped":
                status = AdapterStatus.STOPPED
            else:
                status = AdapterStatus.ERROR

            # Get tools information
            tools = await self._get_adapter_tools_info(adapter_id, instance)

            # Get metrics
            metrics = self._create_adapter_metrics(instance, health_status)

            # Get config from adapter's get_config() if available (live config),
            # otherwise fall back to static instance.config_params (load-time config)
            config_to_use = instance.config_params
            if hasattr(instance.adapter, "get_config"):
                try:
                    live_config = instance.adapter.get_config()
                    if live_config:
                        config_to_use = live_config
                except Exception as e:
                    logger.debug(f"Could not get live config for {adapter_id}: {e}")

            # The adapter's live config reflects current settings/state but does
            # NOT carry the load-time `adapter_config` blob the operator passed
            # at load. Surface that from the manager's stored AdapterConfig —
            # otherwise adapter status silently drops it (the wholesale
            # live-config swap above discards it).
            if (
                instance.config_params
                and instance.config_params.adapter_config
                and isinstance(config_to_use, AdapterConfig)
                and not config_to_use.adapter_config
            ):
                config_to_use = config_to_use.model_copy(
                    update={"adapter_config": instance.config_params.adapter_config}
                )

            # Sanitize config params
            sanitized_config = self._sanitize_config_params(instance.adapter_type, config_to_use)

            # Transform services_registered to cleaner display names
            clean_services = self._transform_services_for_display(instance)

            result = AdapterInfo(
                adapter_id=adapter_id,
                adapter_type=instance.adapter_type,
                status=status,
                started_at=instance.loaded_at,
                messages_processed=metrics.messages_processed if metrics else 0,
                error_count=metrics.errors_count if metrics else 0,
                last_error=metrics.last_error if metrics else None,
                tools=tools,
                config_params=sanitized_config,
                services_registered=clean_services,
            )
            return result

        except Exception as e:
            logger.error(f"Failed to get adapter info for {adapter_id}: {e}", exc_info=True)
            return None

    def get_communication_adapter_status(self) -> CommunicationAdapterStatus:
        """Get status of communication adapters."""
        communication_adapter_types = {"discord", "api", "cli"}  # Known communication adapter types

        communication_adapters: List[CommunicationAdapterInfo] = []
        running_count = 0

        for adapter_id, instance in self.loaded_adapters.items():
            if instance.adapter_type in communication_adapter_types:
                communication_adapters.append(
                    CommunicationAdapterInfo(
                        adapter_id=adapter_id, adapter_type=instance.adapter_type, is_running=instance.is_running
                    )
                )
                if instance.is_running:
                    running_count += 1

        total_count = len(communication_adapters)
        safe_to_unload = total_count > 1  # Safe if more than one communication adapter

        warning_message = None
        if total_count == 1:
            warning_message = "Only one communication adapter remaining. Unloading it will disable communication."
        elif total_count == 0:
            warning_message = "No communication adapters are loaded."

        return CommunicationAdapterStatus(
            total_communication_adapters=total_count,
            running_communication_adapters=running_count,
            communication_adapters=communication_adapters,
            safe_to_unload=safe_to_unload,
            warning_message=warning_message,
        )

    # Default config-to-env mappings for adapters that don't provide their own.
    # Each adapter can define a _CONFIG_TO_ENV_MAP on their configurable class,
    # or specify 'env' fields in their manifest.json configuration section.
    _DEFAULT_CONFIG_TO_ENV_MAP: Dict[str, str] = {
        # Home Assistant mappings
        "access_token": "HOME_ASSISTANT_TOKEN",
        "refresh_token": "HOME_ASSISTANT_REFRESH_TOKEN",
        "client_id": "HOME_ASSISTANT_CLIENT_ID",
        "callback_base_url": "HOME_ASSISTANT_CLIENT_ID",  # HA OAuth uses callback URL as client_id
        "base_url": "HOME_ASSISTANT_URL",
    }

    # Adapter-specific env mappings (adapter_type -> {config_key: env_var})
    # These supplement default mappings for adapters with custom env vars
    _ADAPTER_SPECIFIC_ENV_MAPS: Dict[str, Dict[str, str]] = {
        "home_assistant": {
            "access_token": "HOME_ASSISTANT_TOKEN",
            "refresh_token": "HOME_ASSISTANT_REFRESH_TOKEN",
            "client_id": "HOME_ASSISTANT_CLIENT_ID",
            "callback_base_url": "HOME_ASSISTANT_CLIENT_ID",
            "base_url": "HOME_ASSISTANT_URL",
        },
        "ciris_accord_metrics": {
            "endpoint_url": "CIRIS_LENS_ENDPOINT",
            "trace_level": "CIRIS_ACCORD_METRICS_TRACE_LEVEL",
            "consent_given": "CIRIS_ACCORD_METRICS_CONSENT",
        },
        "weather": {
            "units": "CIRIS_WEATHER_UNITS",
        },
        "reddit": {
            "client_id": "REDDIT_CLIENT_ID",
            "client_secret": "REDDIT_CLIENT_SECRET",
            "username": "REDDIT_USERNAME",
            "password": "REDDIT_PASSWORD",
            "user_agent": "REDDIT_USER_AGENT",
        },
    }

    def _get_env_map_for_adapter(self, adapter_type: str) -> Dict[str, str]:
        """Get the config-to-env mapping for a specific adapter type.

        Looks up adapter-specific mappings first, then falls back to defaults.
        """
        if adapter_type in self._ADAPTER_SPECIFIC_ENV_MAPS:
            return self._ADAPTER_SPECIFIC_ENV_MAPS[adapter_type]
        return self._DEFAULT_CONFIG_TO_ENV_MAP

    def _restore_env_vars_from_config(self, adapter_id: str, config: Any, adapter_type: str = "") -> None:
        """Restore environment variables from saved adapter config.

        Supports multiple sources:
        1. Adapter-specific env mappings (if adapter_type known)
        2. env_vars dict saved in config (redundant storage)
        3. Default config-to-env mappings
        4. oauth_tokens nested dict for OAuth adapters
        """
        if not isinstance(config, dict):
            return

        restored: list[str] = []

        # Get the appropriate env map for this adapter
        env_map = self._get_env_map_for_adapter(adapter_type)

        # First, restore from saved env_vars dict if present (redundant storage). It holds what
        # _capture_env_vars_for_adapter put there, and a configuration can also come from outside: this adapter's own
        # settings, no others.
        saved_env_vars = config.get("_saved_env_vars", {})
        if isinstance(saved_env_vars, dict):
            for env_var, value in saved_env_vars.items():
                if value is not None and env_var in env_map.values():
                    if isinstance(value, bool):
                        os.environ[env_var] = "true" if value else "false"
                    else:
                        os.environ[env_var] = str(value)
                    restored.append(env_var)

        # Check top-level config keys
        for config_key, env_var in env_map.items():
            if env_var in restored:
                continue  # Already restored from saved env vars
            value = config.get(config_key)
            if value is not None:
                if isinstance(value, bool):
                    os.environ[env_var] = "true" if value else "false"
                elif isinstance(value, str) and value:
                    os.environ[env_var] = value
                    restored.append(env_var)

        # Also check nested settings dict (common pattern)
        settings = config.get("settings", {})
        if isinstance(settings, dict):
            for config_key, env_var in env_map.items():
                if env_var in restored:
                    continue
                value = settings.get(config_key)
                if value is not None:
                    if isinstance(value, bool):
                        os.environ[env_var] = "true" if value else "false"
                    elif isinstance(value, str) and value:
                        os.environ[env_var] = value
                        restored.append(env_var)

        # Also check nested oauth_tokens dict
        oauth_tokens = config.get("oauth_tokens", {})
        if isinstance(oauth_tokens, dict):
            for config_key, env_var in env_map.items():
                if env_var in restored:
                    continue
                if env_var not in os.environ or not os.environ.get(env_var):
                    value = oauth_tokens.get(config_key)
                    if value and isinstance(value, str):
                        os.environ[env_var] = value
                        restored.append(env_var)

        if restored:
            logger.info(f"Restored env vars for adapter {adapter_id}: {restored}")

        # Sync restored env vars to .env file for redundancy
        if restored:
            self._sync_env_vars_to_dotenv(restored)

    def _sync_env_vars_to_dotenv(self, env_vars: list[str]) -> None:
        """Sync environment variables to .env file for redundancy.

        This ensures env vars survive even if graph config is lost.
        """
        from pathlib import Path

        from ciris_engine.logic.utils.env_file import set_env_values

        try:
            ciris_home = os.environ.get("CIRIS_HOME")
            env_path = Path(ciris_home) / ".env" if ciris_home else Path.home() / ".ciris" / ".env"
            if not env_path.exists():
                logger.debug(f".env file not found at {env_path}, skipping sync")
                return
            values = {name: os.environ[name] for name in env_vars if os.environ.get(name)}
            if values:
                set_env_values(env_path, values)
                logger.info(f"Synced {len(values)} env vars to {env_path}")
        except Exception as e:
            logger.warning(f"Failed to sync env vars to .env: {e}")

    def _capture_env_vars_for_adapter(self, adapter_type: str) -> Dict[str, str]:
        """Capture current environment variable values for an adapter.

        Returns a dict of {env_var: value} for all relevant env vars.
        """
        env_map = self._get_env_map_for_adapter(adapter_type)
        captured: Dict[str, str] = {}

        for config_key, env_var in env_map.items():
            value = os.environ.get(env_var)
            if value:
                captured[env_var] = value

        return captured

    async def _save_adapter_config_to_graph(
        self, adapter_id: str, adapter_type: str, config_params: AdapterConfig
    ) -> None:
        """Save adapter configuration to graph config service.

        Only saves if config_params.persist is True. This ensures adapters are only
        auto-loaded on restart when explicitly requested.

        In multi-occurrence deployments, the occurrence_id is saved alongside the config
        so each occurrence can identify which adapters it loaded.

        Also captures current env vars for redundant storage.
        """
        from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

        # Check persist flag - only save if explicitly requested
        should_persist = False
        if isinstance(config_params, AdapterConfig):
            should_persist = config_params.persist
        elif isinstance(config_params, dict):
            should_persist = config_params.get("persist", False)

        if not should_persist:
            logger.debug(f"Adapter {adapter_id} not marked for persistence, skipping graph save")
            return

        try:
            # Get config service from runtime
            config_service = None
            if hasattr(self.runtime, "service_initializer") and self.runtime.service_initializer:
                config_service = getattr(self.runtime.service_initializer, "config_service", None)

            if not config_service:
                logger.warning(f"Cannot save adapter config for {adapter_id} - GraphConfigService not available")
                return

            # Get current occurrence ID for multi-occurrence support
            occurrence_id = get_current_occurrence_id()

            # Capture current env vars for this adapter for redundant storage
            captured_env_vars = self._capture_env_vars_for_adapter(adapter_type)
            if captured_env_vars:
                logger.debug(f"Captured env vars for {adapter_id}: {list(captured_env_vars.keys())}")

            # Store the full config object
            await config_service.set_config(
                key=f"adapter.{adapter_id}.config", value=config_params, updated_by="runtime_adapter_manager"
            )

            # Store adapter type separately for easy identification
            await config_service.set_config(
                key=f"adapter.{adapter_id}.type", value=adapter_type, updated_by="runtime_adapter_manager"
            )

            # Store occurrence_id to track which occurrence loaded this adapter
            await config_service.set_config(
                key=f"adapter.{adapter_id}.occurrence_id", value=occurrence_id, updated_by="runtime_adapter_manager"
            )

            # Store persist flag explicitly for restore logic
            await config_service.set_config(
                key=f"adapter.{adapter_id}.persist", value=True, updated_by="runtime_adapter_manager"
            )

            # Store captured env vars separately for redundant recovery
            if captured_env_vars:
                await config_service.set_config(
                    key=f"adapter.{adapter_id}.env_vars",
                    value=captured_env_vars,
                    updated_by="runtime_adapter_manager",
                )

            # Also sync env vars to .env file for redundancy
            if captured_env_vars:
                self._sync_env_vars_to_dotenv(list(captured_env_vars.keys()))

            logger.info(
                f"Persisted adapter config for {adapter_id} to graph "
                f"(occurrence={occurrence_id}, env_vars={len(captured_env_vars)})"
            )

        except Exception as e:
            logger.error(f"Failed to save adapter config for {adapter_id}: {e}")

    async def _remove_adapter_config_from_graph(self, adapter_id: str) -> None:
        """Remove adapter configuration from graph config service.

        IMPORTANT: Multi-occurrence safety - only removes configs belonging to the current occurrence.
        """
        try:
            # Get config service from runtime
            config_service = None
            if hasattr(self.runtime, "service_initializer") and self.runtime.service_initializer:
                config_service = getattr(self.runtime.service_initializer, "config_service", None)

            if not config_service:
                logger.warning(f"Cannot remove adapter config for {adapter_id} - GraphConfigService not available")
                return

            # MULTI-OCCURRENCE SAFETY: Check occurrence ownership before removal
            # This prevents one occurrence from corrupting another's adapter configs
            from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

            current_occurrence_id = get_current_occurrence_id()

            # Get the adapter's occurrence_id from the graph
            occurrence_key = f"adapter.{adapter_id}.occurrence_id"
            occurrence_entry = await config_service.get_config(occurrence_key)
            saved_occurrence_id = None
            if occurrence_entry and hasattr(occurrence_entry, "value"):
                value = occurrence_entry.value
                if hasattr(value, "str_value") and value.str_value:
                    saved_occurrence_id = value.str_value

            # If there's a saved occurrence_id and it doesn't match current, refuse to remove
            if saved_occurrence_id is not None and saved_occurrence_id != current_occurrence_id:
                logger.warning(
                    f"MULTI-OCCURRENCE SAFETY: Refusing to remove adapter config for {adapter_id} - "
                    f"adapter belongs to occurrence '{saved_occurrence_id}', current is '{current_occurrence_id}'. "
                    f"This prevents cross-contamination in shared database deployments."
                )
                return

            # List all configs with adapter prefix
            adapter_prefix = f"adapter.{adapter_id}."  # with the dot: "weather" is not "weather_2"
            all_configs = await config_service.list_configs(prefix=adapter_prefix)

            # Remove all config entries for this adapter by setting them to None
            # Note: GraphConfigService doesn't have delete, so we set to None to clear
            for config_key in all_configs.keys():
                await config_service.set_config(config_key, None, updated_by="adapter_manager")
                logger.debug(f"Removed config key: {config_key}")

            logger.info(f"Removed adapter config for {adapter_id} from graph (occurrence={current_occurrence_id})")

        except Exception as e:
            logger.error(f"Failed to remove adapter config for {adapter_id}: {e}")

    def _register_config_listener(self) -> None:
        """Register to listen for adapter config changes."""
        if self._config_listener_registered:
            return

        try:
            # Get config service from runtime
            if hasattr(self.runtime, "service_initializer") and self.runtime.service_initializer:
                config_service = self.runtime.service_initializer.config_service
                if config_service:
                    # Register for all adapter config changes
                    config_service.register_config_listener("adapter.*", self._on_adapter_config_change)
                    self._config_listener_registered = True
                    logger.info("RuntimeAdapterManager registered for adapter config changes")
                else:
                    logger.debug("Config service not available yet for adapter manager")
            else:
                logger.debug("Runtime service initializer not available yet")
        except Exception as e:
            logger.error(f"Failed to register config listener: {e}")

    async def _on_adapter_config_change(self, key: str, old_value: Any, new_value: Any) -> None:
        """Handle adapter configuration changes.

        This is called by the config service when adapter configs change.
        """
        # Extract adapter_id from key (e.g., "adapter.api_bootstrap.host" -> "api_bootstrap")
        parts = key.split(".")
        if len(parts) < 2 or parts[0] != "adapter":
            return

        adapter_id = parts[1]

        # Check if this adapter is loaded
        if adapter_id not in self.loaded_adapters:
            logger.debug(f"Config change for unloaded adapter {adapter_id}, ignoring")
            return
        if new_value is None:
            return  # taken away, which is nothing to load it anew with

        # Get the adapter instance
        instance = self.loaded_adapters[adapter_id]

        # If it's a full config update (adapter.X.config), reload the adapter
        if len(parts) == 3 and parts[2] == "config":
            logger.info(f"Full config update detected for adapter {adapter_id}, reloading adapter")
            # Convert dict to AdapterConfig if valid
            config_param = None
            if isinstance(new_value, dict):
                config_param = AdapterConfig(
                    adapter_type=instance.adapter_type,
                    enabled=new_value.get("enabled", True),
                    settings=new_value.get("settings", {}),
                )
            await self.reload_adapter(adapter_id, config_param)
            return

        # Extract the specific config key (e.g., "host" from "adapter.api_bootstrap.host")
        await self._update_one_setting(adapter_id, instance, parts[2] if len(parts) > 2 else None, new_value)

    async def _update_one_setting(
        self, adapter_id: str, instance: AdapterInstance, config_key: Optional[str], new_value: Any
    ) -> None:
        """One config value changed: hand it to the adapter, if it can take it while it runs."""
        if not hasattr(instance.adapter, "update_config"):
            logger.info(f"Adapter {adapter_id} doesn't support hot config updates, consider reloading")
            return
        try:
            if config_key:
                logger.info(f"Updating {config_key} for adapter {adapter_id}")
                await instance.adapter.update_config({config_key: new_value})
        except Exception as e:
            logger.error(f"Failed to update config for adapter {adapter_id}: {e}")

    def register_config_listener(self) -> None:
        """Register to listen for adapter config changes."""
        if self._config_listener_registered:
            return

        try:
            # Get config service from runtime
            config_service = None
            if hasattr(self.runtime, "service_initializer") and self.runtime.service_initializer:
                config_service = getattr(self.runtime.service_initializer, "config_service", None)

            if config_service:
                # Register to listen for all adapter config changes
                config_service.register_config_listener("adapter.*", self._on_adapter_config_change)
                self._config_listener_registered = True
                logger.info("Adapter manager registered for config change notifications")
            else:
                logger.warning("Cannot register for config changes - GraphConfigService not available")

        except Exception as e:
            logger.error(f"Failed to register config listener: {e}")
