"""
Tool message bus - handles all tool service operations
"""

import inspect
import logging
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, cast

from ciris_engine.logic.utils.halt_latch import bus_backstop
from ciris_engine.logic.utils.jsondict_helpers import get_int, get_list, get_str
from ciris_engine.protocols.services import ToolService
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus, ToolInfo
from ciris_engine.schemas.infrastructure.base import BusMetrics
from ciris_engine.schemas.runtime.accord_halt import BusBackstopCall
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.task_envelope import ToolInvocationSubject
from ciris_engine.schemas.types import JSONDict

from .base_bus import BaseBus, BusMessage

if TYPE_CHECKING:
    from ciris_engine.logic.registries.base import ServiceRegistry

logger = logging.getLogger(__name__)


class ToolBus(BaseBus[ToolService]):
    """
    Message bus for all tool operations.

    Handles:
    - execute_tool (returns ToolExecutionResult)
    - get_available_tools
    - get_tool_result (returns ToolExecutionResult)
    - get_tool_info
    - get_all_tool_info
    - validate_parameters
    """

    def __init__(
        self,
        service_registry: "ServiceRegistry",
        time_service: TimeServiceProtocol,
        telemetry_service: Optional[Any] = None,
    ):
        super().__init__(service_type=ServiceType.TOOL, service_registry=service_registry)
        self._time_service = time_service
        self._start_time = time_service.now() if time_service else None

        # Metrics tracking
        self._executions_count = 0
        self._errors_count = 0
        self._denials_count = 0  # Phase 2 gate refusals (CIRISAgent#1366 item 19)
        self._cached_tools_count = 0  # Updated by collect_telemetry when available

        # Tool aliases: maps alias -> canonical tool name
        # Enables imported skills to be invoked by their skillKey (e.g., "todoist" -> "skill:todoist-cli")
        self._tool_aliases: Dict[str, str] = {}

        # Identity-less execute_tool calls warn once per caller, not per call —
        # a per-call warning on a hot path gets muted, and a muted warning is
        # the silent permissive path CIRISAgent#938 is about.
        self._identityless_callers: Set[str] = set()

        # This bus is the deployment's tool registry, so it is the resolution
        # source for the enabled-tool set a TaskEnvelope enumerates at issuance
        # (CIRISAgent#938). Registration only; nothing here enforces anything.
        try:
            from ciris_engine.logic.infrastructure.authorization.enabled_tools import register_tool_name_source

            register_tool_name_source(self)
        except Exception as exc:  # pragma: no cover - defensive, never fatal
            logger.debug("ToolBus: could not register as enabled-tool source: %s", exc)

    def register_tool_alias(self, alias: str, canonical_name: str) -> None:
        """Register a tool alias so the tool can be invoked by an alternative name.

        Args:
            alias: The alias name (e.g., "todoist")
            canonical_name: The real tool name (e.g., "skill:todoist-cli")
        """
        self._tool_aliases[alias] = canonical_name
        logger.info(f"Registered tool alias: '{alias}' -> '{canonical_name}'")

    def resolve_tool_name(self, tool_name: str) -> str:
        """Resolve a tool name through aliases.

        Args:
            tool_name: The requested tool name (may be an alias)

        Returns:
            The canonical tool name
        """
        return self._tool_aliases.get(tool_name, tool_name)

    def _note_subject(self, tool_name: str, handler_name: str, subject: Optional[ToolInvocationSubject]) -> None:
        """Record who is asking, and complain loudly when nobody says.

        CIRISAgent#938: the enforcement point could not previously see the
        subject it would need to authorize. ``subject`` is that subject. The
        gate (``dispatch_gate``) denies an identity-less call; this names the
        caller once so the denial is attributable.
        """
        if subject is not None:
            logger.debug("[TOOL_BUS] execute_tool '%s' subject: %s", tool_name, subject.describe())
            return
        if handler_name not in self._identityless_callers:
            self._identityless_callers.add(handler_name)
            logger.warning(
                "[TOOL_BUS] execute_tool('%s') called by %r with NO ToolInvocationSubject. "
                "The Phase 2 tool gate DENIES it (CIRISAgent#938, #1366 item 19). "
                "Pass ToolInvocationSubject.for_task(...) or .for_component(...).",
                tool_name,
                handler_name,
            )

    async def execute_tool(
        self,
        tool_name: str,
        parameters: JSONDict,
        handler_name: str = "default",
        subject: Optional[ToolInvocationSubject] = None,
    ) -> ToolExecutionResult:
        """Execute a tool and return the result.

        Args:
            tool_name: Tool to execute (aliases resolved).
            parameters: Validated tool parameters.
            handler_name: Calling handler, used for provider lookup.
            subject: Who this call is on behalf of — task/thought identity and
                the resolved :class:`TaskEnvelope` for a task-bound call, or a
                named component for an operator/governance call. Optional in
                Phase 1 so no adapter breaks; an omitted subject logs a loud
                warning naming the caller. Nothing here authorizes anything —
                see ``FSD/TASK_ENVELOPE.md``.
        """
        # Resolve aliases before lookup
        tool_name = self.resolve_tool_name(tool_name)
        # The names of the parameters only: a value can be a key that was filled in for this call.
        logger.debug(f"execute_tool called with tool_name={tool_name}, parameters={sorted(parameters)}")

        # Step 1: Get ALL tool services to find which ones support this tool
        all_tool_services = []
        try:
            # Access the registry's internal services dict to get all tool services
            from ciris_engine.schemas.runtime.enums import ServiceType

            # Use reflection to access the registry's internal structure
            # This is a temporary solution until we add a proper method
            if hasattr(self.service_registry, "_services"):
                tool_providers = self.service_registry._services.get(ServiceType.TOOL, [])
                for provider in tool_providers:
                    if hasattr(provider, "instance") and hasattr(provider.instance, "get_available_tools"):
                        all_tool_services.append(provider.instance)

            logger.debug(f"Found {len(all_tool_services)} tool services")
        except Exception as e:
            logger.error(f"Failed to get all tool services: {e}")

        # If we couldn't get all services, fall back to getting at least one
        if not all_tool_services:
            service = await self.get_service(handler_name=handler_name, required_capabilities=["execute_tool"])
            if service:
                all_tool_services = [service]

        # Step 2: Find which services support this specific tool
        supporting_services = []
        for service in all_tool_services:
            try:
                # No None guard needed: both paths that populate all_tool_services
                # already exclude it — the registry loop appends only providers
                # passing hasattr checks, and the fallback appends only under
                # `if service`. An assert here was worse than nothing: the
                # `except Exception` below catches AssertionError, so it could
                # never fail anything, and `python -O` strips it outright.
                available_tools = await service.get_available_tools()
                logger.debug(f"Service {type(service).__name__} supports tools: {available_tools}")
                if tool_name in available_tools:
                    supporting_services.append(service)
            except Exception as e:
                logger.warning(f"Failed to get tools from {type(service).__name__}: {e}")

        # Step 3: If no service supports this tool, return NOT_FOUND
        if not supporting_services:
            logger.error(f"No service supports tool: {tool_name}")
            # No provider is reached, so dispatch_to_provider never runs — record
            # the subject here so an identity-less caller is still named.
            self._note_subject(tool_name, handler_name, subject)

            # Track error metrics
            self._executions_count += 1
            self._errors_count += 1

            return ToolExecutionResult(
                tool_name=tool_name,
                status=ToolExecutionStatus.NOT_FOUND,
                success=False,
                data=None,
                error=f"No service supports tool: {tool_name}",
                correlation_id=str(uuid.uuid4()),
            )

        # Step 4: Select the appropriate service
        selected_service = None

        if len(supporting_services) == 1:
            # Only one service supports this tool
            selected_service = supporting_services[0]
            logger.debug(f"Using {type(selected_service).__name__} (only service with this tool)")
        else:
            # Multiple services support this tool - use context-based routing
            # Extract channel_id/guild_id from parameters to route to Discord adapter when present
            channel_id = get_str(parameters, "channel_id") or get_str(parameters, "context.channel_id")
            guild_id = get_str(parameters, "guild_id") or get_str(parameters, "context.guild_id")

            if channel_id or guild_id:
                # Route to Discord-based tool service if context indicates Discord origin
                for service in supporting_services:
                    service_name = type(service).__name__
                    if "Discord" in service_name:
                        selected_service = service
                        logger.debug(f"Routing to {service_name} based on channel_id/guild_id context")
                        break

            # Fall back to preferring APIToolService over SecretsToolService for general tools
            if not selected_service:
                for service in supporting_services:
                    if "APIToolService" in type(service).__name__:
                        selected_service = service
                        break

            if not selected_service:
                selected_service = supporting_services[0]

            logger.debug(f"Selected {type(selected_service).__name__} from {len(supporting_services)} options")

        # Step 5: Execute the tool through the single dispatch point.
        assert selected_service is not None, "Selected service must not be None"
        return await self.dispatch_to_provider(
            selected_service, tool_name, parameters, handler_name=handler_name, subject=subject
        )

    async def dispatch_to_provider(
        self,
        service: Any,
        tool_name: str,
        parameters: JSONDict,
        *,
        handler_name: str = "default",
        subject: Optional[ToolInvocationSubject] = None,
    ) -> ToolExecutionResult:
        """The single point at which a tool provider is actually invoked.

        Every bus-mediated execution ends here, whichever way the provider was
        resolved: :meth:`execute_tool` resolves by tool name and delegates, and
        the context-enrichment path (which resolves adapter-scoped, and runs on
        every thought) calls this directly instead of reaching into the registry
        and invoking the instance itself.

        That matters for CIRISAgent#938: a gate placed only in
        :meth:`execute_tool` would miss the enrichment path entirely — the path
        that executes *more often* than the intended one. **Phase 2's gate
        belongs here**, so both paths inherit it from one place.

        It is a dispatch point, not a resolver: provider selection stays with
        the caller, so adapter-scoped enrichment routing is preserved exactly.

        **The Phase 2 gate is ENFORCING here** (CIRISAgent#1366 item 19):
        ``dispatch_gate.authorize_dispatch`` denies, fail-closed and typed, a
        call with no subject or envelope, a tool outside the grant, or a
        model-selected call that is not an admitted reviewed fingerprint. A
        denial never reaches the provider; it returns UNAUTHORIZED with the
        refusal reason id.
        """
        from ciris_engine.logic.infrastructure.authorization.dispatch_gate import authorize_dispatch, gated_dispatch

        self._note_subject(tool_name, handler_name, subject)
        # Code admission (rc21 CC 2.7.11): a tool served by a unit loaded beyond the
        # attested build runs only if every capability it exercises is admitted by
        # a live admission:unit row, held by the unit that started it, and (for an
        # effect) not under a latched halt. Built-in providers return None here.
        from ciris_engine.logic.infrastructure.authorization.unit_admission import (
            check_unit_tool_call,
            held_for,
            unit_scope,
        )

        unit_decision = await check_unit_tool_call(service, tool_name)
        if unit_decision is not None and not unit_decision.admitted:
            self._executions_count += 1
            self._errors_count += 1
            self._denials_count += 1
            return ToolExecutionResult(
                tool_name=tool_name,
                status=ToolExecutionStatus.UNAUTHORIZED,
                success=False,
                data=None,
                error=unit_decision.message(),
                correlation_id=str(uuid.uuid4()),
            )
        # CC 4.2.1.1 backstop, here so both paths inherit it: no tool runs for
        # the reasoning loop under a halt — the enrichment tools included.
        halt = await bus_backstop(BusBackstopCall.TOOL_EXECUTE)
        if halt is not None:
            return ToolExecutionResult(
                tool_name=tool_name,
                status=ToolExecutionStatus.UNAUTHORIZED,
                success=False,
                data=None,
                error=halt.refusal_reason(),
                correlation_id=str(uuid.uuid4()),
            )
        refusal = await authorize_dispatch(service, tool_name, parameters, subject)
        if refusal is not None:
            self._executions_count += 1
            self._errors_count += 1
            self._denials_count += 1
            return ToolExecutionResult(
                tool_name=tool_name,
                status=ToolExecutionStatus.UNAUTHORIZED,
                success=False,
                data=None,
                error=refusal.message(),
                correlation_id=str(uuid.uuid4()),
            )
        try:
            logger.debug(f"Executing tool '{tool_name}' with {type(service).__name__}")
            # Providers are async per ToolServiceProtocol, but the
            # context-enrichment path historically tolerated sync ones
            # (_call_async_or_sync_method). Keep tolerating them: routing that
            # path through here must not break a provider it used to accept.
            with gated_dispatch(tool_name, subject):
                if unit_decision is not None:
                    # Units this one starts hold at most what it holds (attenuation).
                    with unit_scope(held_for(unit_decision)):
                        raw = service.execute_tool(tool_name, parameters)
                        result: ToolExecutionResult = await raw if inspect.isawaitable(raw) else raw
                else:
                    raw = service.execute_tool(tool_name, parameters)
                    result = await raw if inspect.isawaitable(raw) else raw

            # Track metrics
            self._executions_count += 1
            if not result.success:
                self._errors_count += 1

            return result
        except Exception as e:
            logger.error(f"Failed to execute tool {tool_name}: {e}", exc_info=True)

            # Track error metrics
            self._executions_count += 1
            self._errors_count += 1

            return ToolExecutionResult(
                tool_name=tool_name,
                status=ToolExecutionStatus.FAILED,
                success=False,
                data=None,
                error=str(e),
                correlation_id=str(uuid.uuid4()),
            )

    async def get_available_tools(self, handler_name: str = "default") -> List[str]:
        """Get list of available tool names"""
        service = await self.get_service(handler_name=handler_name, required_capabilities=["get_available_tools"])

        if not service:
            logger.error(f"No tool service available for {handler_name}")
            return []

        try:
            # Cast to Any to handle dynamic method access
            service_any = cast(Any, service)
            result: List[str] = await service_any.get_available_tools()
            return result
        except Exception as e:
            logger.error(f"Error getting available tools: {e}", exc_info=True)
            return []

    async def get_tool_result(
        self, correlation_id: str, timeout: float = 30.0, handler_name: str = "default"
    ) -> Optional[ToolExecutionResult]:
        """Get result of an async tool execution by correlation ID"""
        service = await self.get_service(handler_name=handler_name, required_capabilities=["get_tool_result"])

        if not service:
            logger.error(f"No tool service available for {handler_name}")
            return None

        try:
            # Cast to Any to handle dynamic method access
            service_any = cast(Any, service)
            result: Optional[ToolExecutionResult] = await service_any.get_tool_result(correlation_id, timeout)
            return result
        except Exception as e:
            logger.error(f"Error getting tool result: {e}", exc_info=True)
            return None

    async def validate_parameters(self, tool_name: str, parameters: JSONDict, handler_name: str = "default") -> bool:
        """Validate parameters for a tool"""
        service = await self.get_service(handler_name=handler_name, required_capabilities=["validate_parameters"])

        if not service:
            logger.error(f"No tool service available for {handler_name}")
            return False

        try:
            # Cast to Any to handle dynamic method access
            service_any = cast(Any, service)
            result: bool = await service_any.validate_parameters(tool_name, parameters)
            return result
        except Exception as e:
            logger.error(f"Error validating parameters: {e}", exc_info=True)
            return False

    async def is_healthy(self, handler_name: str = "default") -> bool:
        """Check if tool service is healthy"""
        service = await self.get_service(handler_name=handler_name)
        if not service:
            return False
        try:
            return await service.is_healthy()
        except Exception as e:
            logger.error(f"Failed to check health: {e}")
            return False

    def _collect_tool_services(self) -> List[Any]:
        """Collect all tool services that support get_tool_info."""
        from ciris_engine.schemas.runtime.enums import ServiceType

        services: List[Any] = []
        if not hasattr(self.service_registry, "_services"):
            return services

        tool_providers = self.service_registry._services.get(ServiceType.TOOL, [])
        for provider in tool_providers:
            if hasattr(provider, "instance") and hasattr(provider.instance, "get_tool_info"):
                services.append(provider.instance)
        return services

    async def _search_services_for_tool(self, services: List[Any], tool_name: str) -> Optional[ToolInfo]:
        """Search through services to find tool info."""
        for service in services:
            try:
                result: Optional[ToolInfo] = await service.get_tool_info(tool_name)
                if result:
                    logger.debug(f"get_tool_info: Found '{tool_name}' in {type(service).__name__}")
                    return result
            except Exception as e:
                logger.debug(f"get_tool_info: Service {type(service).__name__} failed: {e}")
        return None

    async def _fallback_get_tool_info(self, tool_name: str, handler_name: str) -> Optional[ToolInfo]:
        """Fallback to single handler for tool info."""
        service = await self.get_service(handler_name=handler_name, required_capabilities=["get_tool_info"])
        if not service:
            return None
        try:
            result = await cast(Any, service).get_tool_info(tool_name)
            if result is not None:
                return cast(ToolInfo, result)
            return None
        except Exception as e:
            logger.error(f"get_tool_info: Error from fallback handler: {e}", exc_info=True)
            return None

    async def get_tool_info(self, tool_name: str, handler_name: str = "default") -> Optional[ToolInfo]:
        """Get detailed information about a specific tool.

        Searches ALL registered tool services to find the tool info,
        similar to how execute_tool searches for tools.
        """
        # Resolve aliases
        tool_name = self.resolve_tool_name(tool_name)
        # Collect all tool services
        try:
            all_services = self._collect_tool_services()
            logger.debug(f"get_tool_info: Found {len(all_services)} tool services to search")
        except Exception as e:
            logger.error(f"get_tool_info: Failed to get all tool services: {e}")
            all_services = []

        # Search all services for this tool
        result = await self._search_services_for_tool(all_services, tool_name)
        if result:
            return result

        # Fallback to single handler if no services found
        if not all_services:
            result = await self._fallback_get_tool_info(tool_name, handler_name)
            if result:
                return result

        logger.warning(f"get_tool_info: Tool '{tool_name}' not found in any service")
        return None

    async def get_all_tool_info(self, handler_name: str = "default") -> List[ToolInfo]:
        """Get detailed information about all available tools from ALL registered services.

        Aggregates tools from all tool services, not just one.
        """
        all_tools: List[ToolInfo] = []
        seen_names: set[str] = set()

        # Collect tools from all registered tool services
        try:
            all_services = self._collect_tool_services()
            logger.debug(f"get_all_tool_info: Collecting tools from {len(all_services)} services")
        except Exception as e:
            logger.error(f"get_all_tool_info: Failed to collect tool services: {e}")
            all_services = []

        for service in all_services:
            service_name = getattr(service, "adapter_name", type(service).__name__)
            try:
                if hasattr(service, "get_all_tool_info"):
                    tools = await service.get_all_tool_info()
                    for tool in tools:
                        if tool.name not in seen_names:
                            all_tools.append(tool)
                            seen_names.add(tool.name)
                    logger.debug(f"get_all_tool_info: {service_name} provided {len(tools)} tools")
                elif hasattr(service, "get_available_tools"):
                    # Fallback: build ToolInfo from available tools list
                    tool_names = await service.get_available_tools()
                    for name in tool_names:
                        if name not in seen_names:
                            info = await self._search_services_for_tool([service], name)
                            if info:
                                all_tools.append(info)
                                seen_names.add(name)
                    logger.debug(
                        f"get_all_tool_info: {service_name} provided {len(tool_names)} tools (via get_available_tools)"
                    )
            except Exception as e:
                logger.warning(f"get_all_tool_info: Error getting tools from {service_name}: {e}")

        logger.info(f"get_all_tool_info: Aggregated {len(all_tools)} tools from {len(all_services)} services")
        return all_tools

    async def get_capabilities(self, handler_name: str = "default") -> List[str]:
        """Get tool service capabilities"""
        service = await self.get_service(handler_name=handler_name)
        if not service:
            return []
        try:
            capabilities = service.get_capabilities()
            return capabilities.supports_operation_list if hasattr(capabilities, "supports_operation_list") else []
        except Exception as e:
            logger.error(f"Failed to get capabilities: {e}")
            return []

    async def _process_message(self, message: BusMessage) -> None:
        """Process a tool message - currently all tool operations are synchronous"""
        logger.warning(f"Tool operations should be synchronous, got queued message: {type(message)}")

    def _get_all_tool_services(self) -> List[Any]:
        """Get all tool services from the registry."""
        all_tool_services = []
        try:
            from ciris_engine.schemas.runtime.enums import ServiceType

            if hasattr(self.service_registry, "_services"):
                tool_providers = self.service_registry._services.get(ServiceType.TOOL, [])
                for provider in tool_providers:
                    if hasattr(provider, "instance"):
                        all_tool_services.append(provider.instance)
        except Exception as e:
            logger.error(f"Failed to get all tool services: {e}")

        return all_tool_services

    def _create_empty_tool_telemetry(self) -> dict[str, Any]:
        """Create empty telemetry response when no services available."""
        return {
            "service_name": "tool_bus",
            "healthy": False,
            "failed_count": 0,
            "processed_count": 0,
            "provider_count": 0,
            "total_tools": 0,
            "error": "No tool services available",
        }

    def _create_tool_telemetry_tasks(self, services: List[Any]) -> List[Any]:
        """Create telemetry collection tasks for all services."""
        import asyncio

        tasks = []
        for service in services:
            if hasattr(service, "get_telemetry"):
                tasks.append(asyncio.create_task(service.get_telemetry()))
        return tasks

    def _aggregate_tool_telemetry(self, telemetry: JSONDict, aggregated: JSONDict, unique_tools: Set[str]) -> None:
        """Aggregate a single telemetry result into the combined metrics."""
        if telemetry:
            service_name = get_str(telemetry, "service_name", "unknown")
            providers_list = aggregated["providers"]
            if isinstance(providers_list, list):
                providers_list.append(service_name)

            failed_count = aggregated["failed_count"]
            if isinstance(failed_count, int):
                aggregated["failed_count"] = failed_count + get_int(telemetry, "error_count", 0)

            processed_count = aggregated["processed_count"]
            if isinstance(processed_count, int):
                aggregated["processed_count"] = processed_count + get_int(telemetry, "tool_executions", 0)

            if "available_tools" in telemetry:
                # Use update() to add each tool from the list to the separate unique_tools set
                available_tools = get_list(telemetry, "available_tools", [])
                unique_tools.update(available_tools)

    def _collect_metrics(self) -> dict[str, float]:
        """Collect base metrics for the tool bus."""
        # Calculate uptime
        uptime_seconds = 0.0
        if hasattr(self, "_time_service") and self._time_service:
            if hasattr(self, "_start_time") and self._start_time:
                uptime_seconds = (self._time_service.now() - self._start_time).total_seconds()

        return {
            "tool_executions_total": float(self._executions_count),
            "tool_execution_errors": float(self._errors_count),
            "tool_gate_denials": float(getattr(self, "_denials_count", 0)),
            "tools_available": float(self._cached_tools_count),
            "tool_uptime_seconds": uptime_seconds,
        }

    def get_metrics(self) -> BusMetrics:
        """Get all tool bus metrics as typed BusMetrics schema."""
        # Get registered tools count
        if self._cached_tools_count > 0:
            registered_tools_count = self._cached_tools_count
        else:
            tool_services = self._get_all_tool_services()
            registered_tools_count = len(tool_services) * 5  # Conservative estimate

        # Calculate uptime
        uptime_seconds = 0.0
        if hasattr(self, "_time_service") and self._time_service:
            if hasattr(self, "_start_time") and self._start_time:
                uptime_seconds = (self._time_service.now() - self._start_time).total_seconds()

        # Map to BusMetrics schema
        return BusMetrics(
            messages_sent=self._executions_count,  # Total tool executions
            messages_received=self._executions_count,  # Synchronous
            messages_dropped=0,  # Not tracked yet
            average_latency_ms=0.0,  # Not tracked yet
            active_subscriptions=len(self._get_all_tool_services()),
            queue_depth=self.get_queue_size(),
            errors_last_hour=self._errors_count,  # Total errors (not windowed yet)
            busiest_service=None,  # Could track which tool gets used most
            additional_metrics={
                "tool_executions_total": self._executions_count,
                "tool_execution_errors": self._errors_count,
                "tools_available": registered_tools_count,
                "tool_uptime_seconds": uptime_seconds,
            },
        )

    async def collect_telemetry(self) -> JSONDict:
        """
        Collect telemetry from all tool providers in parallel.

        Returns aggregated metrics including:
        - failed_count: Total tool executions failed
        - processed_count: Total tool executions processed
        - provider_count: Number of active providers
        - total_tools: Total unique tools available
        """
        import asyncio

        all_tool_services = self._get_all_tool_services()

        if not all_tool_services:
            return self._create_empty_tool_telemetry()

        # Create tasks to collect telemetry from all providers
        tasks = self._create_tool_telemetry_tasks(all_tool_services)

        # Initialize aggregated metrics (separate set from dict)
        unique_tools: Set[str] = set()
        aggregated: JSONDict = {
            "service_name": "tool_bus",
            "healthy": True,
            "failed_count": 0,
            "processed_count": 0,
            "provider_count": len(all_tool_services),
            "total_tools": 0,
            "providers": [],
        }

        if not tasks:
            aggregated["total_tools"] = len(unique_tools)
            return aggregated

        # Collect results with timeout
        done, pending = await asyncio.wait(tasks, timeout=2.0, return_when=asyncio.ALL_COMPLETED)

        # Cancel timed-out tasks
        for task in pending:
            task.cancel()

        # Aggregate results
        for task in done:
            try:
                telemetry = task.result()
                self._aggregate_tool_telemetry(telemetry, aggregated, unique_tools)
            except Exception as e:
                logger.warning(f"Failed to collect telemetry from tool provider: {e}")

        # Count unique tools and add to aggregated
        aggregated["total_tools"] = len(unique_tools)

        # Cache the tools count for get_metrics()
        self._cached_tools_count = len(unique_tools)

        return aggregated

    def get_tools_by_metadata(self, metadata_filter: Dict[str, Any]) -> List[Any]:
        """Get tool services matching metadata filter.

        Enables discovery of data sources for DSAR coordination.

        Args:
            metadata_filter: Dict of metadata key-value pairs to match
                Example: {"data_source": True}
                Example: {"data_source": True, "data_source_type": "sql"}
                Example: {"gdpr_applicable": True}

        Returns:
            List of tool service instances matching the filter

        Example:
            # Get all data sources
            data_sources = tool_bus.get_tools_by_metadata({"data_source": True})

            # Get SQL data sources only
            sql_sources = tool_bus.get_tools_by_metadata({
                "data_source": True,
                "data_source_type": "sql"
            })

            # Get GDPR-applicable sources
            gdpr_sources = tool_bus.get_tools_by_metadata({"gdpr_applicable": True})
        """
        matching_services = []

        for provider in self._get_all_tool_services():
            # Get service metadata - skip providers that don't implement this method
            provider_name = getattr(provider, "__class__", type(provider)).__name__
            if not hasattr(provider, "get_service_metadata"):
                logger.warning(
                    f"[TOOL_BUS] Provider {provider_name} does not implement get_service_metadata() - "
                    "skipping for metadata-based discovery. This provider will not be discoverable by DSAR orchestrator."
                )
                continue
            try:
                metadata = provider.get_service_metadata()
            except Exception as e:
                logger.error(
                    f"[TOOL_BUS] Provider {provider_name} failed to return metadata: {e} - "
                    "skipping for metadata-based discovery"
                )
                continue

            # Check if all filter criteria match
            matches = all(metadata.get(key) == value for key, value in metadata_filter.items())

            if matches:
                matching_services.append(provider)

        return matching_services
