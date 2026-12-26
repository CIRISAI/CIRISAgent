"""
System route helpers - Common functions used across system endpoints.

This module consolidates helper functions to avoid code duplication
and improve testability.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.api.telemetry import ServiceMetrics
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.services.core.runtime import ProcessorStatus
from ciris_engine.schemas.types import JSONDict

from ...constants import ERROR_RUNTIME_CONTROL_SERVICE_NOT_AVAILABLE, ERROR_SHUTDOWN_SERVICE_NOT_AVAILABLE
from ...forwarded import came_by_the_node
from .schemas import RuntimeControlResponse, ServiceStatus

logger = logging.getLogger(__name__)

#: (service_type, provider class name) pairs already reported as having no
#: is_healthy(). Module-level because the defect is a property of the CLASS, not of
#: any request — the same provider is re-examined on every health poll, and a
#: per-request scope would report it every time (#935).
_REPORTED_UNHEALTHCHECKABLE: set[tuple[str, str]] = set()


# ============================================================================
# Time and Uptime Helpers
# ============================================================================


def get_system_uptime(request: Request) -> float:
    """Get system uptime in seconds."""
    time_service: Optional[TimeServiceProtocol] = getattr(request.app.state, "time_service", None)
    start_time = getattr(time_service, "_start_time", None) if time_service else None
    current_time = time_service.now() if time_service else datetime.now(timezone.utc)
    return (current_time - start_time).total_seconds() if start_time else 0.0


def get_current_time(request: Request) -> datetime:
    """Get current system time."""
    time_service: Optional[TimeServiceProtocol] = getattr(request.app.state, "time_service", None)
    return time_service.now() if time_service else datetime.now(timezone.utc)


# ============================================================================
# Cognitive State Helpers
# ============================================================================


def get_cognitive_state_safe(request: Request) -> Optional[str]:
    """Safely get cognitive state from agent processor.

    Returns "SETUP" during first-run mode (when agent_processor hasn't started).
    This allows mobile clients to detect first-run readiness.
    """
    from ciris_engine.logic.setup.first_run import is_first_run

    runtime = getattr(request.app.state, "runtime", None)
    if not (runtime and hasattr(runtime, "agent_processor") and runtime.agent_processor is not None):
        # First-run mode: agent_processor not started, return SETUP state
        if is_first_run():
            return "SETUP"
        return None

    try:
        state: str = runtime.agent_processor.get_current_state()
        return state
    except Exception as e:
        logger.warning(
            f"Failed to retrieve cognitive state: {type(e).__name__}: {str(e)} - Agent processor may not be initialized"
        )
        return None


def get_cognitive_state(request: Request) -> Optional[str]:
    """Get cognitive state from agent processor if available."""
    cognitive_state: Optional[str] = None
    runtime = getattr(request.app.state, "runtime", None)
    if runtime and hasattr(runtime, "agent_processor") and runtime.agent_processor is not None:
        try:
            cognitive_state = runtime.agent_processor.get_current_state()
        except Exception as e:
            logger.warning(
                f"Failed to retrieve cognitive state: {type(e).__name__}: {str(e)} - Agent processor may not be initialized"
            )
    return cognitive_state


# ============================================================================
# Initialization Helpers
# ============================================================================


def check_initialization_status(request: Request) -> bool:
    """Check if system initialization is complete.

    **Fails closed** (#943). No reachable initialization service means we cannot
    know, and "initializing" is the honest rendering of not knowing — it is the
    state that exists to describe exactly this. Returning True here made the
    unknown case indistinguishable from a finished boot, and worse than that:
    ``determine_overall_status`` short-circuits on ``init_complete``, so a True
    skipped the "initializing" branch entirely and fell through to the service
    ratio, where an empty registry satisfies ``healthy == total == 0`` and
    reported **"healthy"**.

    The window is not hypothetical: ``app.py`` sets
    ``app.state.initialization_service = None`` at app construction, so every
    request served between then and the service being attached took this path.
    """
    init_service = getattr(request.app.state, "initialization_service", None)
    if init_service and hasattr(init_service, "is_initialized"):
        result: bool = init_service.is_initialized()
        return result
    logger.debug("No initialization service reachable — reporting 'initializing' rather than assuming complete")
    return False


# ============================================================================
# Service Health Helpers
# ============================================================================


async def check_provider_health(provider: Any) -> Optional[bool]:
    """Check if a single provider is healthy.

    Tri-state (#943): True healthy, False unhealthy, **None unknown** — the
    provider exposes no ``is_healthy()`` and cannot be asked.

    That third case used to return True with the comment "Assume healthy if no
    method", which contradicted the very next branch: a provider that *raises*
    was counted unhealthy, while a provider that could not be asked at all was
    counted healthy. The exception path already had the right default.

    Unknown must not be silently promoted, because the aggregate test is
    ``healthy_services == total_services`` — one unaskable provider counted as
    healthy is one that can help manufacture a 100% score. Note this is not a
    routine case: ``is_healthy()`` lives on ``base_service.py`` and the runtime
    base protocol, so every real service inherits it. A provider without one is
    a registration defect, which is why the caller logs it at warning.
    """
    try:
        if hasattr(provider, "is_healthy"):
            if asyncio.iscoroutinefunction(provider.is_healthy):
                result: bool = await provider.is_healthy()
                return result
            else:
                result_sync: bool = provider.is_healthy()
                return result_sync
        return None
    except Exception:
        return False


#: The agent tier's own capability vocabulary, namespaced to mirror the fabric's
#: conferred scopes (`infra:serve`) without being mistakable for one.
#:
#: These describe what the BRAIN adds to a node. Nothing attests them — they are
#: read off the live service registry, not signed by the trust root — which is
#: exactly why they travel under `agent_capabilities` and never under
#: `capabilities`. CIRISServer refuses to launder a locally-detected capability
#: into its conferred list; this is the other half of that rule, kept on our side.
#:
#: Each entry is a service type that must be REGISTERED for the capability to
#: hold. `agent:reason` additionally requires a working LLM: a brain with a
#: registered-but-unusable provider cannot reason, and saying otherwise is the
#: permissive error the capability gate is explicitly not there to catch.
#: The folded node's read-API port (`ciris_engine/logic/runtime/node_fold.py`).
NODE_FOLD_PORT = 4243

AGENT_CAPABILITY_SERVICES: Dict[str, ServiceType] = {
    "agent:converse": ServiceType.COMMUNICATION,
    "agent:tools": ServiceType.TOOL,
    "agent:defer": ServiceType.WISE_AUTHORITY,
    "agent:remember": ServiceType.MEMORY,
}


def collect_node_fold_state() -> Optional[Dict[str, bool]]:
    """Is this agent's node folded in and serving?

    Mirrors the node's own `agent` block onto the AGENT's address so a client
    needs one base URL, not two. The client resolves AGENT vs NODE mode from
    exactly these booleans, and resolving NODE costs the user the LLM
    configuration screen — on the build that cannot run without an LLM.

    Read from the fold's own module state, NOT over HTTP. The first version of
    this asked the node for its health with a 3s timeout on every call, and
    /v1/system/health went to 6-11 seconds. The desktop client polls this
    endpoint.

    ``None`` = the fold is disabled, i.e. COULD NOT DETERMINE rather than
    ``{"folded": false}`` — the same distinct-zeroes rule the capability wire
    uses.
    """
    try:
        from ciris_engine.logic.runtime.node_fold import fold_status

        return fold_status()
    except Exception as e:
        logger.debug("Node fold state unavailable: %s: %s", type(e).__name__, e)
        return None


def collect_agent_capabilities(request: Request, has_working_llm: bool) -> Optional[List[str]]:
    """The agent tier's capabilities, or ``None`` when we cannot determine them.

    FOUR WIRE SHAPES, THREE OF WHICH THIS FUNCTION CAN PRODUCE. The reader on the
    other side (CIRISClient `CapabilityWire`) distinguishes:

    ==================  ==============  ===========================================
    wire                state           remedy
    ==================  ==============  ===========================================
    key absent          UNDECLARED      upgrade the agent (it predates this field)
    ``null``            UNDETERMINED    it could not read its own registry — retry
    ``[]``              ABSENT          it read, and the brain holds nothing
    ``[...]``           membership      the declared set
    ==================  ==============  ===========================================

    ``None`` HERE MEANS UNDETERMINED AND MUST REACH THE WIRE AS ``null``, never as
    an omitted key and never as ``[]``. CIRISServer's `conformance.rs` draws the
    same line on its own field and says why:

        `null` when this node could not read its own key record, which is NOT the
        same fact as `[]` — "no capabilities" and "could not determine" must not
        collapse into one answer, or a client renders a transient directory error
        as a node with no authority.

    The distinction is load-bearing in one direction in particular: a brain that
    is still initialising has no registry yet, and reporting `[]` there would tell
    an operator their agent can do nothing, permanently, on the strength of a
    condition that resolves in seconds.

    NOT A SECURITY BOUNDARY. `TRUST_ROOT_CAPABILITY_GATE.md` §5 — the server
    enforces the reality whether or not the client showed it. This decides what a
    client SHOWS.
    """
    registry = getattr(request.app.state, "service_registry", None)
    if registry is None:
        # We cannot read our own state. That is not "the brain holds nothing".
        return None

    try:
        held: List[str] = []
        for capability, service_type in AGENT_CAPABILITY_SERVICES.items():
            if registry.get_services_by_type(service_type):
                held.append(capability)

        # Reasoning is the one capability a registration does not establish. An
        # LLM provider can be registered and unusable (no key, dead endpoint),
        # and `degraded_mode` already tracks exactly that.
        if has_working_llm and registry.get_services_by_type(ServiceType.LLM):
            held.append("agent:reason")

        return sorted(held)
    except Exception as e:
        # A registry that raises is a registry we did not read. Same fact as
        # absent, same answer — not an empty set.
        logger.warning("Could not determine agent capabilities: %s: %s", type(e).__name__, e)
        return None


async def collect_service_health(request: Request) -> Dict[str, Dict[str, int]]:
    """Collect service health data from service registry."""
    services: Dict[str, Dict[str, int]] = {}
    if not (hasattr(request.app.state, "service_registry") and request.app.state.service_registry is not None):
        return services

    service_registry = request.app.state.service_registry
    try:
        for service_type in ServiceType:
            providers = service_registry.get_services_by_type(service_type)
            if providers:
                healthy_count = 0
                for provider in providers:
                    health = await check_provider_health(provider)
                    if health is True:
                        healthy_count += 1
                    elif health is False:
                        logger.debug(f"Service health check returned unhealthy for {service_type.value}")
                    else:
                        # Unknown stays in `available` but never in `healthy`, so it
                        # drags the ratio toward degraded instead of padding it (#943).
                        #
                        # WARNING, not debug: every service inheriting base_service has
                        # is_healthy(), so this is a registration defect and the operator
                        # should see it rather than read a quiet 100%.
                        #
                        # ONCE PER DEFECT, not once per poll (#935). Whether a class
                        # implements a method is STATIC — it cannot change between polls
                        # — but this runs on every /v1/system/health check. On datum that
                        # was 292 identical lines for `tool` and 146 for `wise_authority`
                        # in a 31-minute window, and the incident log rotated faster than
                        # the soak it exists to document. The defect identity is
                        # (service_type, provider class); anything beyond the first
                        # occurrence of that pair reports a fact already reported.
                        defect = (service_type.value, type(provider).__name__)
                        if defect not in _REPORTED_UNHEALTHCHECKABLE:
                            _REPORTED_UNHEALTHCHECKABLE.add(defect)
                            logger.warning(
                                "PROVIDER CANNOT BE HEALTH-CHECKED AND NEVER WILL BE — %s is registered "
                                "for %s but exposes no is_healthy(), so it is counted as NOT healthy on "
                                "every check and permanently drags this service's health ratio toward "
                                "degraded.\n"
                                "  WHY: every service inheriting base_service implements is_healthy(). A "
                                "provider without it was registered without going through that base, so "
                                "this is a registration defect, not a runtime condition.\n"
                                "  FIX: have %s inherit base_service (or implement is_healthy()), or stop "
                                "registering it as a %s provider.\n"
                                "  (Reported once per provider class: the answer is static, and this check "
                                "runs on every health poll. Repeats: debug.)",
                                type(provider).__name__,
                                service_type.value,
                                type(provider).__name__,
                                service_type.value,
                            )
                        else:
                            logger.debug(
                                "Provider %s for %s still exposes no is_healthy()",
                                type(provider).__name__,
                                service_type.value,
                            )
                services[service_type.value] = {"available": len(providers), "healthy": healthy_count}
    except Exception as e:
        logger.error(f"Error checking service health: {e}")

    return services


def check_processor_via_runtime(runtime: Any) -> Optional[bool]:
    """Check processor health via runtime's agent_processor directly.

    Returns True if healthy, False if unhealthy, None if cannot determine.
    """
    if not runtime:
        return None
    agent_processor = getattr(runtime, "agent_processor", None)
    if not agent_processor:
        return None
    # Agent processor exists - check if it's running
    is_running = getattr(agent_processor, "_running", False)
    if is_running:
        return True
    # Also check via _agent_task if available
    agent_task = getattr(runtime, "_agent_task", None)
    if agent_task and not agent_task.done():
        return True
    return None


def get_runtime_control_from_app(request: Request) -> Any:
    """Get RuntimeControlService from app state, trying multiple locations."""
    runtime_control = getattr(request.app.state, "main_runtime_control_service", None)
    if not runtime_control:
        runtime_control = getattr(request.app.state, "runtime_control_service", None)
    return runtime_control


async def check_health_via_runtime_control(runtime_control: Any) -> Optional[bool]:
    """Check processor health via RuntimeControlService.

    Returns True if healthy, False if unhealthy, None if cannot determine.
    """
    if not runtime_control:
        return None
    try:
        # Try get_processor_queue_status if available
        if hasattr(runtime_control, "get_processor_queue_status"):
            queue_status = await runtime_control.get_processor_queue_status()
            processor_healthy = queue_status.processor_name != "unknown"
            runtime_status = await runtime_control.get_runtime_status()
            return bool(processor_healthy and runtime_status.is_running)
        # Fallback: Check runtime status dict (APIRuntimeControlService)
        elif hasattr(runtime_control, "get_runtime_status"):
            status = runtime_control.get_runtime_status()
            if isinstance(status, dict):
                # APIRuntimeControlService returns dict, not paused = healthy
                return not status.get("paused", False)
    except Exception as e:
        logger.warning(f"Failed to check processor health via runtime_control: {e}")
    return None


async def check_processor_health(request: Request) -> bool:
    """Check if processor thread is healthy."""
    runtime = getattr(request.app.state, "runtime", None)

    # First try: Check the runtime's agent_processor directly
    runtime_result = check_processor_via_runtime(runtime)
    if runtime_result is True:
        return True

    # Second try: Use RuntimeControlService if available (for full API)
    runtime_control = get_runtime_control_from_app(request)
    control_result = await check_health_via_runtime_control(runtime_control)
    if control_result is not None:
        return control_result

    # If we have a runtime with agent_processor, consider healthy
    if runtime and getattr(runtime, "agent_processor", None) is not None:
        return True

    return False


class _EmptyRegistryNotice:
    """When the empty-registry answer is worth a WARNING.

    `/health` is polled (a phone's app polls it every second while it starts), so a WARNING on every
    empty-registry answer flooded the incidents log during a slow start: 52 identical lines on one
    iOS boot, which the harness's log gate rightly failed. Warn the FIRST time in a process; after
    that, DEBUG, until services have registered at least once. An empty registry AFTER services had
    registered is the real signal (#943/#965: services that were there are gone), so it warns again.
    The health answer itself is unchanged: 'critical' every time.
    """

    def __init__(self) -> None:
        self.warned = False
        self.seen_services = False

    def services_present(self) -> None:
        self.seen_services = True

    def empty(self) -> None:
        if not self.warned or self.seen_services:
            how = "after services had registered" if self.warned else "first time in this process"
            logger.warning(f"No services registered — reporting 'critical' rather than a vacuous 'healthy' ({how})")
            self.warned, self.seen_services = True, False
        else:
            logger.debug("No services registered — still reporting 'critical' (warned once already)")


_empty_registry_notice = _EmptyRegistryNotice()


def determine_overall_status(init_complete: bool, processor_healthy: bool, services: Dict[str, Dict[str, int]]) -> str:
    """Determine overall system status based on components."""
    total_services = sum(s.get("available", 0) for s in services.values())
    healthy_services = sum(s.get("healthy", 0) for s in services.values())
    if total_services > 0:
        _empty_registry_notice.services_present()

    if not init_complete:
        return "initializing"
    elif not processor_healthy:
        return "critical"  # Processor thread dead = critical
    elif total_services == 0:
        # An empty registry satisfies `healthy == total` vacuously, so the
        # equality test below used to report a system with NO services as
        # "healthy" (#943). Nothing has been verified in that case — it is the
        # same absence-reads-as-success shape, one level up from the provider
        # check. An agent with zero registered services is not well.
        _empty_registry_notice.empty()
        return "critical"
    elif healthy_services == total_services:
        return "healthy"
    elif healthy_services >= total_services * 0.8:
        return "degraded"
    else:
        return "critical"


# ============================================================================
# Runtime Control Helpers
# ============================================================================


def get_runtime_control_service(request: Request) -> Any:
    """Get runtime control service from request, trying main service first."""
    runtime_control = getattr(request.app.state, "main_runtime_control_service", None)
    if not runtime_control:
        runtime_control = getattr(request.app.state, "runtime_control_service", None)
    if not runtime_control:
        raise HTTPException(status_code=503, detail=ERROR_RUNTIME_CONTROL_SERVICE_NOT_AVAILABLE)
    return runtime_control


def validate_runtime_action(action: str) -> None:
    """Validate the runtime control action."""
    valid_actions = ["pause", "resume", "state"]
    if action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Invalid action. Must be one of: {', '.join(valid_actions)}")


async def execute_pause_action(runtime_control: Any, reason: Optional[str], actor: Optional[str] = None) -> bool:
    """Execute pause action and return success status.

    The main RuntimeControlService records the owner's pause (survives a restart,
    audited with the caller); the API fallback service only pauses in memory.
    """
    from ciris_engine.logic.adapters.api.api_runtime_control import APIRuntimeControlService

    if isinstance(runtime_control, APIRuntimeControlService):
        return await runtime_control.pause_processing(reason or "API request")
    control_response = await runtime_control.pause_processing(reason=reason, actor=actor)
    return bool(control_response.success)


def _get_pipeline_controller(request: Request) -> Optional[Any]:
    """Get pipeline controller from runtime if available."""
    runtime = getattr(request.app.state, "runtime", None)
    if not runtime:
        return None
    agent_processor = getattr(runtime, "agent_processor", None)
    if not agent_processor:
        return None
    return getattr(agent_processor, "_pipeline_controller", None)


def _extract_step_from_state(pipeline_controller: Any) -> tuple[Optional[str], Optional[JSONDict]]:
    """Extract current step and pipeline state from controller."""
    current_step: Optional[str] = None
    pipeline_state: Optional[JSONDict] = None
    try:
        pipeline_state_obj = pipeline_controller.get_current_state()
        if pipeline_state_obj:
            current_step = getattr(pipeline_state_obj, "current_step", None)
            pipeline_state = getattr(pipeline_state_obj, "pipeline_state", None)
    except Exception as e:
        logger.debug(f"Could not get current step from pipeline: {e}")
    return current_step, pipeline_state


def _build_step_schema(current_step: str) -> JSONDict:
    """Build step schema metadata for the current step."""
    return {
        "step_point": current_step,
        "description": f"System paused at step: {current_step}",
        "timestamp": datetime.now().isoformat(),
        "can_single_step": True,
        "next_actions": ["single_step", "resume"],
    }


def extract_pipeline_state_info(
    request: Request,
) -> tuple[Optional[str], Optional[JSONDict], Optional[JSONDict]]:
    """
    Extract pipeline state information for UI display.

    Returns:
        Tuple of (current_step, current_step_schema, pipeline_state)
    """
    try:
        pipeline_controller = _get_pipeline_controller(request)
        if not pipeline_controller:
            return None, None, None

        current_step, pipeline_state = _extract_step_from_state(pipeline_controller)
        current_step_schema = _build_step_schema(current_step) if current_step else None

        return current_step, current_step_schema, pipeline_state
    except Exception as e:
        logger.debug(f"Could not get pipeline information: {e}")
        return None, None, None


def create_pause_response(
    success: bool,
    current_step: Optional[str],
    current_step_schema: Optional[JSONDict],
    pipeline_state: Optional[JSONDict],
) -> RuntimeControlResponse:
    """Create pause action response."""
    # Create clear message based on success state
    if success:
        step_suffix = f" at step: {current_step}" if current_step else ""
        message = f"Processing paused{step_suffix}"
    else:
        message = "Already paused"

    result = RuntimeControlResponse(
        success=success,
        message=message,
        processor_state="paused" if success else "unknown",
        cognitive_state="UNKNOWN",
    )

    # Add current step information to response for UI
    if current_step:
        result.current_step = current_step
        result.current_step_schema = current_step_schema
        result.pipeline_state = pipeline_state

    return result


async def execute_resume_action(runtime_control: Any, actor: Optional[str] = None) -> RuntimeControlResponse:
    """Execute resume action."""
    from ciris_engine.logic.adapters.api.api_runtime_control import APIRuntimeControlService

    # Check if the service returns a control response or just boolean
    if isinstance(runtime_control, APIRuntimeControlService):
        resume_result = await runtime_control.resume_processing()
    else:
        resume_result = await runtime_control.resume_processing(actor=actor)
    if hasattr(resume_result, "success"):  # Main runtime control service
        success = resume_result.success
    else:  # API runtime control service
        success = resume_result

    return RuntimeControlResponse(
        success=success,
        message="Processing resumed" if success else "Not paused",
        processor_state="active" if success else "unknown",
        cognitive_state="UNKNOWN",
        queue_depth=0,
    )


async def execute_state_action(runtime_control: Any) -> RuntimeControlResponse:
    """Execute state query action."""
    # Get current state without changing it
    status = await runtime_control.get_runtime_status()
    # Get queue depth from the same source as queue endpoint
    queue_status = await runtime_control.get_processor_queue_status()
    actual_queue_depth = queue_status.queue_size if queue_status else 0

    from ciris_engine.logic.processors.core.step_decorators import next_waiting_step

    paused = status.processor_status == ProcessorStatus.PAUSED
    waiting = next_waiting_step() if paused else None
    step = waiting.step_point.value if waiting else None
    return RuntimeControlResponse(
        success=True,
        message="Current runtime state retrieved",
        processor_state="paused" if paused else "active",
        cognitive_state=status.cognitive_state or "UNKNOWN",
        queue_depth=actual_queue_depth,
        current_step=step,
        current_step_schema=_build_step_schema(step) if step else None,
        selected_action=waiting.selected_action if waiting else None,
    )


def create_final_response(
    base_result: RuntimeControlResponse, cognitive_state: Optional[str]
) -> RuntimeControlResponse:
    """Create final response with cognitive state and any enhanced fields."""
    response = RuntimeControlResponse(
        success=base_result.success,
        message=base_result.message,
        processor_state=base_result.processor_state,
        cognitive_state=cognitive_state or base_result.cognitive_state or "UNKNOWN",
        queue_depth=base_result.queue_depth,
    )

    # Copy enhanced fields if they exist
    if hasattr(base_result, "current_step"):
        response.current_step = base_result.current_step
    if hasattr(base_result, "current_step_schema"):
        response.current_step_schema = base_result.current_step_schema
    if hasattr(base_result, "pipeline_state"):
        response.pipeline_state = base_result.pipeline_state

    return response


# ============================================================================
# Service Status Helpers
# ============================================================================


def parse_direct_service_key(service_key: str) -> tuple[str, str]:
    """Parse direct service key and return service_type and display_name."""
    parts = service_key.split(".")
    if len(parts) >= 3:
        service_type = parts[1]  # 'graph', 'infrastructure', etc.
        service_name = parts[2]  # 'memory_service', 'time_service', etc.

        # Convert snake_case to PascalCase for display
        display_name = "".join(word.capitalize() for word in service_name.split("_"))
        return service_type, display_name
    return "unknown", service_key


def get_service_category(service_type_enum: str) -> str:
    """Get the service category based on the service type enum."""
    # Tool Services (need to check first due to SECRETS_TOOL containing SECRETS)
    if "TOOL" in service_type_enum:
        return "tool"

    # Adapter Services (Communication is adapter-specific)
    elif "COMMUNICATION" in service_type_enum:
        return "adapter"

    # Runtime Services (need to check RUNTIME_CONTROL before SECRETS in infrastructure)
    elif any(service in service_type_enum for service in ["LLM", "RUNTIME_CONTROL", "TASK_SCHEDULER"]):
        return "runtime"

    # Graph Services (6)
    elif any(
        service in service_type_enum
        for service in ["MEMORY", "CONFIG", "TELEMETRY", "AUDIT", "INCIDENT_MANAGEMENT", "TSDB_CONSOLIDATION"]
    ):
        return "graph"

    # Infrastructure Services (7)
    elif any(
        service in service_type_enum
        for service in [
            "TIME",
            "SECRETS",
            "AUTHENTICATION",
            "RESOURCE_MONITOR",
            "DATABASE_MAINTENANCE",
            "INITIALIZATION",
            "SHUTDOWN",
        ]
    ):
        return "infrastructure"

    # Governance Services (4)
    elif any(
        service in service_type_enum
        for service in ["WISE_AUTHORITY", "ADAPTIVE_FILTER", "VISIBILITY", "SELF_OBSERVATION"]
    ):
        return "governance"

    else:
        return "unknown"


def create_display_name(service_type_enum: str, service_name: str, adapter_prefix: str) -> str:
    """Create appropriate display name based on service type and adapter prefix."""
    if not adapter_prefix:
        return service_name

    if "COMMUNICATION" in service_type_enum:
        return f"{adapter_prefix}-COMM"
    elif "RUNTIME_CONTROL" in service_type_enum:
        return f"{adapter_prefix}-RUNTIME"
    elif "TOOL" in service_type_enum:
        return f"{adapter_prefix}-TOOL"
    elif "WISE_AUTHORITY" in service_type_enum:
        return f"{adapter_prefix}-WISE"
    else:
        return service_name


def map_service_type_enum(service_type_enum: str, service_name: str, adapter_prefix: str) -> tuple[str, str]:
    """Map ServiceType enum to category and create display name."""
    service_type = get_service_category(service_type_enum)
    display_name = create_display_name(service_type_enum, service_name, adapter_prefix)

    return service_type, display_name


def parse_registry_service_key(service_key: str) -> tuple[str, str]:
    """Parse registry service key and return service_type and display_name."""
    parts = service_key.split(".")
    logger.debug(f"Parsing registry key: {service_key}, parts: {parts}")

    # Handle both 3-part and 4-part keys
    if len(parts) >= 4 and parts[1] == "ServiceType":
        # Format: registry.ServiceType.ENUM.ServiceName_id
        service_type_enum = f"{parts[1]}.{parts[2]}"  # 'ServiceType.TOOL'
        service_name = parts[3]  # 'APIToolService_127803015745648'
        logger.debug(f"4-part key: {service_key}, service_name: {service_name}")
    else:
        # Fallback: registry.ENUM.ServiceName
        service_type_enum = parts[1]  # 'ServiceType.COMMUNICATION', etc.
        service_name = parts[2] if len(parts) > 2 else parts[1]  # Service name or enum value
        logger.debug(f"3-part key: {service_key}, service_name: {service_name}")

    # Clean up service name (remove instance ID)
    if "_" in service_name:
        service_name = service_name.split("_")[0]

    # Extract adapter type from service name
    adapter_prefix = ""
    if "Discord" in service_name:
        adapter_prefix = "DISCORD"
    elif "API" in service_name:
        adapter_prefix = "API"
    elif "CLI" in service_name:
        adapter_prefix = "CLI"

    # Map ServiceType enum to category and set display name
    service_type, display_name = map_service_type_enum(service_type_enum, service_name, adapter_prefix)

    return service_type, display_name


def parse_service_key(service_key: str) -> tuple[str, str]:
    """Parse any service key and return service_type and display_name."""
    parts = service_key.split(".")

    # Handle direct services (format: direct.service_type.service_name)
    if service_key.startswith("direct.") and len(parts) >= 3:
        return parse_direct_service_key(service_key)

    # Handle registry services (format: registry.ServiceType.ENUM.ServiceName_id)
    elif service_key.startswith("registry.") and len(parts) >= 3:
        return parse_registry_service_key(service_key)

    else:
        return "unknown", service_key


def create_service_status(service_key: str, details: JSONDict) -> ServiceStatus:
    """Create ServiceStatus from service key and details."""
    service_type, display_name = parse_service_key(service_key)

    return ServiceStatus(
        name=display_name,
        type=service_type,
        healthy=details.get("healthy", False),
        available=details.get("healthy", False),  # Use healthy as available
        uptime_seconds=None,  # Not available in simplified view
        metrics=ServiceMetrics(),
    )


def update_service_summary(service_summary: Dict[str, Dict[str, int]], service_type: str, is_healthy: bool) -> None:
    """Update service summary with service type and health status."""
    if service_type not in service_summary:
        service_summary[service_type] = {"total": 0, "healthy": 0}
    service_summary[service_type]["total"] += 1
    if is_healthy:
        service_summary[service_type]["healthy"] += 1


# ============================================================================
# Shutdown Helpers
# ============================================================================


def validate_shutdown_request(request_body: Any) -> None:
    """Validate shutdown request confirmation."""
    if not request_body.confirm:
        raise HTTPException(status_code=400, detail="Confirmation required (confirm=true)")


def get_shutdown_service(request: Request) -> tuple[Any, Any]:
    """Get shutdown service from runtime, raising HTTPException if not available."""
    runtime = getattr(request.app.state, "runtime", None)
    if not runtime:
        raise HTTPException(status_code=503, detail="Runtime not available")

    shutdown_service = getattr(runtime, "shutdown_service", None)
    if not shutdown_service:
        raise HTTPException(status_code=503, detail=ERROR_SHUTDOWN_SERVICE_NOT_AVAILABLE)

    return shutdown_service, runtime


def check_shutdown_already_requested(shutdown_service: Any) -> None:
    """Check if shutdown is already in progress."""
    if shutdown_service.is_shutdown_requested():
        existing_reason = shutdown_service.get_shutdown_reason()
        raise HTTPException(status_code=409, detail=f"Shutdown already requested: {existing_reason}")


def build_shutdown_reason(reason: str, force: bool, user_id: str) -> str:
    """Build and sanitize shutdown reason."""
    full_reason = f"{reason} (API shutdown by {user_id})"
    if force:
        full_reason += " [FORCED]"

    # Sanitize reason for logging to prevent log injection
    # Replace newlines and control characters with spaces
    safe_reason = "".join(c if c.isprintable() and c not in "\n\r\t" else " " for c in full_reason)

    return safe_reason


def create_audit_metadata(force: bool, role_value: str, request: Request) -> Dict[str, Any]:
    """Create metadata dict for shutdown audit event."""
    is_service_account = role_value == "SERVICE_ACCOUNT"
    return {
        "force": force,
        "is_service_account": is_service_account,
        "auth_role": role_value,
        "ip_address": request.client.host if request.client else "unknown",
        "user_agent": request.headers.get("user-agent", "unknown"),
        "request_path": str(request.url.path),
    }


async def audit_shutdown_request(
    request: Request, force: bool, user_id: str, role_value: str, severity: str, safe_reason: str
) -> None:  # NOSONAR - async required for create_task
    """Audit the shutdown request for security tracking."""
    audit_service = getattr(request.app.state, "audit_service", None)
    if not audit_service:
        return

    from ciris_engine.schemas.services.graph.audit import AuditEventData

    audit_event = AuditEventData(
        entity_id="system",
        actor=user_id,
        outcome="initiated",
        severity=severity,
        action="system_shutdown",
        resource="system",
        reason=safe_reason,
        metadata=create_audit_metadata(force, role_value, request),
    )

    # Store task reference to prevent garbage collection
    # Using _ prefix to indicate we're intentionally not awaiting
    _audit_task = asyncio.create_task(audit_service.log_event("system_shutdown_request", audit_event))


async def execute_shutdown(shutdown_service: Any, runtime: Any, force: bool, reason: str) -> None:
    """Execute the shutdown with appropriate method based on force flag."""
    if force:
        # Forced shutdown: no negotiation. Armed, not started: the caller's response
        # goes out first, and the stop starts by itself after the grace period.
        shutdown_service.arm_emergency_stop(reason, timeout_seconds=5)
    else:
        # Normal shutdown: allow thoughtful consideration via runtime
        # The runtime's request_shutdown will call the shutdown service AND set global flags
        runtime.request_shutdown(reason)


def is_localhost_request(request: Request) -> bool:
    """Whether a program on this device sends it, one that needs no session to stop the agent.

    A web page open in a browser on this device comes from localhost too. A browser names the page it asks for in
    `Origin`; the app and its services send no such header.

    What the node hands on comes from localhost as well, whoever asked the node. The node answers the app's own request
    to stop by itself and hands on none; one that arrives here has been spelled so that the node didn't know it.
    """
    if request.headers.get("origin") is not None or came_by_the_node(request.headers):
        return False
    client_host = request.client.host if request.client else None
    # Accept localhost variants: 127.0.0.1, ::1, localhost
    return client_host in ("127.0.0.1", "::1", "localhost", None)


# Constants for local shutdown
RESUME_TIMEOUT_SECONDS = 30.0


def get_server_state(runtime: Any) -> Dict[str, Any]:
    """Get server state info for logging and responses.

    Args:
        runtime: The runtime instance (may be None)

    Returns:
        Dict with server_state, uptime_seconds, resume_in_progress, resume_elapsed_seconds
    """
    if not runtime:
        return {
            "server_state": "STARTING",
            "uptime_seconds": 0,
            "resume_in_progress": False,
            "resume_elapsed_seconds": None,
        }

    uptime = time.time() - getattr(runtime, "_startup_time", time.time())
    resume_in_progress = getattr(runtime, "_resume_in_progress", False)
    resume_started = getattr(runtime, "_resume_started_at", None)
    resume_elapsed = (time.time() - resume_started) if resume_started else None
    shutdown_in_progress = getattr(runtime, "_shutdown_in_progress", False)

    state = determine_server_state(runtime, shutdown_in_progress, resume_in_progress)

    return {
        "server_state": state,
        "uptime_seconds": round(uptime, 2),
        "resume_in_progress": resume_in_progress,
        "resume_elapsed_seconds": round(resume_elapsed, 2) if resume_elapsed else None,
    }


def determine_server_state(runtime: Any, shutdown_in_progress: bool, resume_in_progress: bool) -> str:
    """Determine the current server state string.

    Args:
        runtime: The runtime instance
        shutdown_in_progress: Whether shutdown is in progress
        resume_in_progress: Whether resume is in progress

    Returns:
        State string: SHUTTING_DOWN, RESUMING, READY, or INITIALIZING
    """
    if shutdown_in_progress:
        return "SHUTTING_DOWN"
    if resume_in_progress:
        return "RESUMING"
    if runtime and getattr(runtime, "_initialized", False):
        return "READY"
    return "INITIALIZING"


def initiate_force_shutdown(runtime: Any, reason: str) -> Any:
    """Accept a local stop and return the shutdown service so the route can release it once it has answered.

    The runtime is stopped and its listeners closed without negotiation, the
    way an emergency stop does it, and then `run()` returns. Nothing here
    exits or signals the process: on a phone the process is the app's, not the
    agent's. An owned process (desktop, server) ends the way it does after any
    shutdown. No stopped record is written: the caller is about to start the
    runtime again.

    The stop starts on its own after the response grace if the route never
    releases it.
    """
    runtime._shutdown_in_progress = True
    shutdown_service = runtime.shutdown_service
    shutdown_service.arm_emergency_stop(reason)
    return shutdown_service


# ============================================================================
# Adapter Config Service Helper
# ============================================================================


def get_adapter_config_service(request: Request) -> Any:
    """Get AdapterConfigurationService from app state."""
    service = getattr(request.app.state, "adapter_configuration_service", None)
    if not service:
        raise HTTPException(status_code=503, detail="Adapter configuration service not available")
    return service
