"""
LLM system endpoints - Exposes LLMBus runtime management capabilities.

These endpoints allow monitoring and control of the LLM service layer:
- Bus-level status and metrics
- Per-provider status with circuit breaker state
- Distribution strategy management
- Circuit breaker management (reset, config)
"""

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ciris_engine.logic.buses.llm_bus import DistributionStrategy as InternalDistributionStrategy
from ciris_engine.logic.buses.llm_bus import LLMBus
from ciris_engine.logic.config.llm_addresses import KEY_OWNERS, NoProviderAddress, address_for
from ciris_engine.logic.persistence.llm_providers import HOSTED_BESIDE_ANOTHER, HOSTED_MAIN_PROVIDER, LLMProviderConfig
from ciris_engine.logic.persistence.llm_providers import create_provider as persist_create_provider
from ciris_engine.logic.persistence.llm_providers import delete_provider as persist_delete_provider
from ciris_engine.logic.persistence.llm_providers import get_ciris_services_disabled, set_ciris_services_disabled
from ciris_engine.logic.registries.base import Priority as InternalPriority
from ciris_engine.logic.registries.base import ServiceProvider, ServiceRegistry, get_global_registry
from ciris_engine.logic.registries.circuit_breaker import CircuitBreaker, CircuitState
from ciris_engine.logic.runtime.llm_order import is_hosted, put_in_order, remember_rank
from ciris_engine.logic.services.runtime.llm_service.node_models import take_back_unused
from ciris_engine.schemas.api.responses import SuccessResponse
from ciris_engine.schemas.runtime.enums import ServiceType

from .llm_schemas import (
    AddProviderRequest,
    AddProviderResponse,
    CircuitBreakerConfig,
    CircuitBreakerConfigUpdateRequest,
    CircuitBreakerConfigUpdateResponse,
    CircuitBreakerResetRequest,
    CircuitBreakerResetResponse,
    CircuitBreakerState,
    CircuitBreakerStatus,
    CirisServicesStatusResponse,
    DistributionStrategy,
    DistributionStrategyUpdateRequest,
    DistributionStrategyUpdateResponse,
    LLMBusStatusResponse,
    LLMProvidersResponse,
    LLMProviderStatus,
    ProviderDeleteResponse,
    ProviderMetrics,
    ProviderPriority,
    ProviderPriorityUpdateRequest,
    ProviderPriorityUpdateResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/llm", tags=["LLM Management"])


# ============================================================================
# Auth Dependencies - Allow setup mode OR require admin auth
# ============================================================================


def _is_setup_allowed_without_auth() -> bool:
    """Check if we're in first-run setup mode (no auth required)."""
    from ciris_engine.logic.setup.first_run import is_first_run

    return is_first_run()


async def _require_setup_or_admin(request: Request) -> None:
    """Allow access during first-run OR with admin authentication.

    LLM management is admin-only - regular users cannot modify settings.
    """
    if _is_setup_allowed_without_auth():
        return

    from ciris_engine.schemas.api.auth import UserRole

    from ...dependencies.auth import get_auth_context, get_auth_service

    authorization = request.headers.get("Authorization")
    auth_service = get_auth_service(request)
    auth = await get_auth_context(request, authorization, auth_service)
    if auth is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required for LLM management",
        )
    if not auth.role.has_permission(UserRole.ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required for LLM management",
        )


SetupOrAdminDep = Depends(_require_setup_or_admin)


# ============================================================================
# Helpers
# ============================================================================


def get_llm_bus(request: Request) -> LLMBus:
    """Get LLMBus from runtime, raising HTTPException if not available."""
    runtime = getattr(request.app.state, "runtime", None)
    if not runtime:
        raise HTTPException(status_code=503, detail="Runtime not available")

    bus_manager = getattr(runtime, "bus_manager", None)
    if not bus_manager:
        raise HTTPException(status_code=503, detail="Bus manager not available")

    llm_bus: Optional[LLMBus] = getattr(bus_manager, "llm", None)
    if not llm_bus:
        raise HTTPException(status_code=503, detail="LLM bus not available")

    return llm_bus


def _sanitize_for_log(value: str, max_length: int = 64) -> str:
    """Sanitize user input for safe logging.

    Removes control characters, newlines, and truncates to prevent log injection.
    """
    import re

    # Remove control characters (includes \r\n which are \x0d\x0a)
    sanitized = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value)
    # Truncate to reasonable length
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return sanitized


def map_circuit_state(state: CircuitState) -> CircuitBreakerState:
    """Map internal CircuitState to API schema CircuitBreakerState."""
    mapping = {
        CircuitState.CLOSED: CircuitBreakerState.CLOSED,
        CircuitState.OPEN: CircuitBreakerState.OPEN,
        CircuitState.HALF_OPEN: CircuitBreakerState.HALF_OPEN,
    }
    return mapping.get(state, CircuitBreakerState.CLOSED)


def map_distribution_strategy(strategy: InternalDistributionStrategy) -> DistributionStrategy:
    """Map internal DistributionStrategy enum to API schema enum."""
    mapping = {
        InternalDistributionStrategy.ROUND_ROBIN: DistributionStrategy.ROUND_ROBIN,
        InternalDistributionStrategy.LATENCY_BASED: DistributionStrategy.LATENCY_BASED,
        InternalDistributionStrategy.RANDOM: DistributionStrategy.RANDOM,
        InternalDistributionStrategy.LEAST_LOADED: DistributionStrategy.LEAST_LOADED,
    }
    return mapping.get(strategy, DistributionStrategy.LATENCY_BASED)


def get_internal_strategy(strategy: DistributionStrategy) -> InternalDistributionStrategy:
    """Get internal DistributionStrategy enum from API schema enum."""
    mapping = {
        DistributionStrategy.ROUND_ROBIN: InternalDistributionStrategy.ROUND_ROBIN,
        DistributionStrategy.LATENCY_BASED: InternalDistributionStrategy.LATENCY_BASED,
        DistributionStrategy.RANDOM: InternalDistributionStrategy.RANDOM,
        DistributionStrategy.LEAST_LOADED: InternalDistributionStrategy.LEAST_LOADED,
    }
    return mapping.get(strategy, InternalDistributionStrategy.LATENCY_BASED)


def map_priority_to_api(priority: InternalPriority) -> ProviderPriority:
    """Map internal Priority enum to API schema ProviderPriority."""
    mapping = {
        InternalPriority.CRITICAL: ProviderPriority.CRITICAL,
        InternalPriority.HIGH: ProviderPriority.HIGH,
        InternalPriority.NORMAL: ProviderPriority.NORMAL,
        InternalPriority.LOW: ProviderPriority.LOW,
        InternalPriority.FALLBACK: ProviderPriority.FALLBACK,
    }
    return mapping.get(priority, ProviderPriority.NORMAL)


def get_internal_priority(priority: ProviderPriority) -> InternalPriority:
    """Get internal Priority enum from API schema ProviderPriority."""
    mapping = {
        ProviderPriority.CRITICAL: InternalPriority.CRITICAL,
        ProviderPriority.HIGH: InternalPriority.HIGH,
        ProviderPriority.NORMAL: InternalPriority.NORMAL,
        ProviderPriority.LOW: InternalPriority.LOW,
        ProviderPriority.FALLBACK: InternalPriority.FALLBACK,
    }
    return mapping.get(priority, InternalPriority.NORMAL)


def build_cb_status(cb: CircuitBreaker) -> CircuitBreakerStatus:
    """Build CircuitBreakerStatus from a CircuitBreaker instance."""
    # Calculate success rate
    total: int = cb.total_calls if hasattr(cb, "total_calls") else 0
    successes: int = cb.total_successes if hasattr(cb, "total_successes") else 0
    success_rate = successes / total if total > 0 else 1.0

    # Calculate last failure age
    last_failure_age: Optional[float] = None
    if hasattr(cb, "last_failure_time") and cb.last_failure_time:
        last_failure_age = time.monotonic() - cb.last_failure_time

    # Calculate time in open state
    time_in_open: float = getattr(cb, "time_in_open_state", 0.0)

    return CircuitBreakerStatus(
        state=map_circuit_state(cb.state),
        failure_count=getattr(cb, "failure_count", 0),
        success_count=getattr(cb, "success_count", 0),
        total_calls=total,
        total_failures=getattr(cb, "total_failures", 0),
        total_successes=successes,
        success_rate=success_rate,
        consecutive_failures=getattr(cb, "consecutive_failures", 0),
        recovery_attempts=getattr(cb, "recovery_attempts", 0),
        state_transitions=getattr(cb, "state_transitions", 0),
        time_in_open_state_seconds=time_in_open,
        last_failure_age_seconds=last_failure_age,
        config=CircuitBreakerConfig(
            failure_threshold=cb.config.failure_threshold,
            recovery_timeout_seconds=cb.config.recovery_timeout,
            success_threshold=cb.config.success_threshold,
            timeout_duration_seconds=cb.config.timeout_duration,
        ),
    )


def build_provider_metrics(metrics: Any) -> ProviderMetrics:
    """Build ProviderMetrics from service metrics."""
    return ProviderMetrics(
        total_requests=getattr(metrics, "total_requests", 0),
        failed_requests=getattr(metrics, "failed_requests", 0),
        failure_rate=getattr(metrics, "failure_rate", 0.0),
        average_latency_ms=getattr(metrics, "average_latency_ms", 0.0),
        consecutive_failures=getattr(metrics, "consecutive_failures", 0),
        last_request_time=getattr(metrics, "last_request_time", None),
        last_failure_time=getattr(metrics, "last_failure_time", None),
        is_rate_limited=False,
        rate_limit_cooldown_remaining_seconds=None,
    )


def _count_cb_state(
    cb: Optional[CircuitBreaker],
) -> tuple[bool, str]:
    """Count circuit breaker state and availability.

    Returns:
        (is_available, state_name) where state_name is 'closed', 'open', or 'half_open'
    """
    if cb is None:
        return True, "closed"
    if cb.state == CircuitState.CLOSED:
        return True, "closed"
    if cb.state == CircuitState.OPEN:
        return False, "open"
    if cb.state == CircuitState.HALF_OPEN:
        return True, "half_open"
    return True, "closed"


def _aggregate_provider_stats(
    llm_bus: LLMBus, registered_providers: list[Any]
) -> tuple[int, int, int, int, int, int, int, float]:
    """Aggregate stats across all providers.

    Returns:
        (providers_available, providers_rate_limited, cb_closed, cb_open, cb_half_open,
         total_requests, failed_requests, total_latency)
    """
    providers_available = 0
    providers_rate_limited = 0
    cb_closed = 0
    cb_open = 0
    cb_half_open = 0
    total_requests = 0
    failed_requests = 0
    total_latency = 0.0

    for provider_info in registered_providers:
        name = provider_info.name
        cb = llm_bus.circuit_breakers.get(name)

        # Count circuit breaker state and availability
        is_available, state_name = _count_cb_state(cb)
        if is_available:
            providers_available += 1
        if state_name == "closed":
            cb_closed += 1
        elif state_name == "open":
            cb_open += 1
        elif state_name == "half_open":
            cb_half_open += 1

        # Check rate limiting
        rate_limited_until = llm_bus._rate_limited_until.get(name, 0)
        if rate_limited_until > time.time():
            providers_rate_limited += 1

        # Aggregate metrics from service_metrics
        if name in llm_bus.service_metrics:
            metrics = llm_bus.service_metrics[name]
            total_requests += metrics.total_requests
            failed_requests += metrics.failed_requests
            total_latency += metrics.total_latency_ms

    return (
        providers_available,
        providers_rate_limited,
        cb_closed,
        cb_open,
        cb_half_open,
        total_requests,
        failed_requests,
        total_latency,
    )


# ============================================================================
# GET /system/llm/status - Bus status and aggregate metrics
# ============================================================================


@router.get(
    "/status",
    responses={
        503: {"description": "LLM bus not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def get_llm_status(
    request: Request,
) -> SuccessResponse[LLMBusStatusResponse]:
    """
    Get LLMBus status with aggregate metrics.

    Returns distribution strategy, aggregate request/failure counts,
    provider availability, and circuit breaker state summary.
    """
    llm_bus = get_llm_bus(request)
    registry = get_global_registry()

    # Get total providers from registry (not circuit_breakers which are lazy)
    registered_providers = registry._services.get(ServiceType.LLM, [])
    logger.info("[LLM_DEBUG] /status: registry has %d LLM providers", len(registered_providers))
    for p in registered_providers:
        logger.info("[LLM_DEBUG] /status:   - %s (priority=%s)", p.name, p.priority)
    providers_total = len(registered_providers)

    # Aggregate all stats using helper function
    (
        providers_available,
        providers_rate_limited,
        cb_closed,
        cb_open,
        cb_half_open,
        total_requests,
        failed_requests,
        total_latency,
    ) = _aggregate_provider_stats(llm_bus, registered_providers)

    # Calculate averages
    average_latency = total_latency / total_requests if total_requests > 0 else 0.0
    error_rate = failed_requests / total_requests if total_requests > 0 else 0.0

    # Calculate uptime
    uptime = 0.0
    start_time = getattr(llm_bus, "_start_time", None)
    if start_time:
        uptime = (datetime.now(timezone.utc) - start_time).total_seconds()

    return SuccessResponse(
        data=LLMBusStatusResponse(
            distribution_strategy=map_distribution_strategy(llm_bus.distribution_strategy),
            total_requests=total_requests,
            failed_requests=failed_requests,
            average_latency_ms=average_latency,
            error_rate=error_rate,
            providers_total=providers_total,
            providers_available=providers_available,
            providers_rate_limited=providers_rate_limited,
            circuit_breakers_closed=cb_closed,
            circuit_breakers_open=cb_open,
            circuit_breakers_half_open=cb_half_open,
            uptime_seconds=uptime,
            timestamp=datetime.now(timezone.utc),
        )
    )


# ============================================================================
# GET /system/llm/providers - List all providers with status
# ============================================================================


@router.get(
    "/providers",
    responses={
        503: {"description": "LLM bus not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def get_llm_providers(
    request: Request,
) -> SuccessResponse[LLMProvidersResponse]:
    """
    Get status of all LLM providers.

    Returns each provider's health, metrics, and circuit breaker status.
    Providers are read from ServiceRegistry (not circuit breakers which are lazy).
    """
    llm_bus = get_llm_bus(request)
    registry = get_global_registry()

    providers = []

    # Get all registered LLM providers from registry (not from circuit_breakers which are lazy)
    registered_providers = registry._services.get(ServiceType.LLM, [])
    logger.info(f"[LLM_DEBUG] /providers: registry has {len(registered_providers)} LLM providers")
    for p in registered_providers:
        logger.info(f"[LLM_DEBUG] /providers:   - {p.name} (priority={p.priority})")

    for provider_info in registered_providers:
        name = provider_info.name

        # Check if circuit breaker exists (created lazily on first use)
        cb = llm_bus.circuit_breakers.get(name)

        # Get service metrics (may not exist until first request)
        metrics = llm_bus.service_metrics.get(name)
        provider_metrics = build_provider_metrics(metrics) if metrics else ProviderMetrics()

        # Check rate limiting
        rate_limited_until = llm_bus._rate_limited_until.get(name, 0)
        current_time = time.time()
        if rate_limited_until > current_time:
            provider_metrics.is_rate_limited = True
            provider_metrics.rate_limit_cooldown_remaining_seconds = rate_limited_until - current_time

        # Determine health: if no CB yet, assume healthy; otherwise check CB state
        if cb is not None:
            healthy = cb.state != CircuitState.OPEN
            cb_status = build_cb_status(cb)
        else:
            healthy = True
            cb_status = CircuitBreakerStatus(
                state="closed",
                failure_count=0,
                success_count=0,
                last_failure_time=None,
            )

        # Get priority from provider_info
        priority = map_priority_to_api(provider_info.priority) if provider_info.priority else ProviderPriority.NORMAL

        providers.append(
            LLMProviderStatus(
                name=name,
                healthy=healthy,
                enabled=True,  # All registered providers are enabled
                priority=priority,
                hosted=is_hosted(provider_info),
                metrics=provider_metrics,
                circuit_breaker=cb_status,
            )
        )

    # The bus asks the best priority first and leaves out one that is resting after failures or a rate limit.
    ready = [
        (info.priority.value, status)
        for info, status in zip(registered_providers, providers)
        if status.healthy and not status.metrics.is_rate_limited and info.priority is not None
    ]
    best = min((rank for rank, _ in ready), default=None)
    for rank, status in ready:
        status.in_use = rank == best

    return SuccessResponse(
        data=LLMProvidersResponse(
            providers=providers,
            total_count=len(providers),
        )
    )


# ============================================================================
# PUT /system/llm/distribution - Update distribution strategy
# ============================================================================


@router.put(
    "/distribution",
    responses={
        503: {"description": "LLM bus not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def update_distribution_strategy(
    request: Request,
    body: DistributionStrategyUpdateRequest,
) -> SuccessResponse[DistributionStrategyUpdateResponse]:
    """
    Update the LLMBus distribution strategy.

    Changes how requests are distributed among providers:
    - round_robin: Cycle through providers sequentially
    - latency_based: Prefer lower-latency providers
    - random: Random selection
    - least_loaded: Prefer providers with fewer active requests
    """
    llm_bus = get_llm_bus(request)

    previous_strategy = map_distribution_strategy(llm_bus.distribution_strategy)
    new_internal_strategy = get_internal_strategy(body.strategy)

    llm_bus.distribution_strategy = new_internal_strategy

    logger.info(f"Distribution strategy changed from {previous_strategy} to {body.strategy}")

    return SuccessResponse(
        data=DistributionStrategyUpdateResponse(
            success=True,
            previous_strategy=previous_strategy,
            new_strategy=body.strategy,
            message=f"Distribution strategy updated to {body.strategy.value}",
        )
    )


# ============================================================================
# POST /system/llm/providers/{name}/circuit-breaker/reset - Reset CB
# ============================================================================


@router.post(
    "/providers/{name}/circuit-breaker/reset",
    responses={
        404: {"description": "Provider not found"},
        503: {"description": "LLM bus not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def reset_circuit_breaker(
    request: Request,
    name: str,
    body: Optional[CircuitBreakerResetRequest] = None,
) -> SuccessResponse[CircuitBreakerResetResponse]:
    """
    Reset a provider's circuit breaker.

    By default, only resets if CB is OPEN or HALF_OPEN.
    Use force=true to reset even if already CLOSED.
    """
    llm_bus = get_llm_bus(request)

    # Sanitize name for logging (prevent log injection)
    safe_name = name.replace("\n", "").replace("\r", "")[:100]

    if name not in llm_bus.circuit_breakers:
        raise HTTPException(status_code=404, detail=f"Provider '{safe_name}' not found")

    cb = llm_bus.circuit_breakers[name]
    previous_state = map_circuit_state(cb.state)
    force = body.force if body else False

    # Check if reset is needed
    if cb.state == CircuitState.CLOSED and not force:
        return SuccessResponse(
            data=CircuitBreakerResetResponse(
                success=True,
                provider_name=name,
                previous_state=previous_state,
                new_state=CircuitBreakerState.CLOSED,
                message="Circuit breaker already closed",
            )
        )

    # Perform reset
    cb.reset()
    new_state = map_circuit_state(cb.state)

    logger.info(f"Circuit breaker for '{safe_name}' reset: {previous_state} -> {new_state}")

    return SuccessResponse(
        data=CircuitBreakerResetResponse(
            success=True,
            provider_name=name,
            previous_state=previous_state,
            new_state=new_state,
            message=f"Circuit breaker reset from {previous_state.value} to {new_state.value}",
        )
    )


# ============================================================================
# PUT /system/llm/providers/{name}/circuit-breaker/config - Update CB config
# ============================================================================


@router.put(
    "/providers/{name}/circuit-breaker/config",
    responses={
        404: {"description": "Provider not found"},
        503: {"description": "LLM bus not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def update_circuit_breaker_config(
    request: Request,
    name: str,
    body: CircuitBreakerConfigUpdateRequest,
) -> SuccessResponse[CircuitBreakerConfigUpdateResponse]:
    """
    Update a provider's circuit breaker configuration.

    Only provided fields are updated; null fields are ignored.
    Changes take effect immediately.
    """
    llm_bus = get_llm_bus(request)

    # Sanitize name for logging (prevent log injection)
    safe_name = name.replace("\n", "").replace("\r", "")[:100]

    if name not in llm_bus.circuit_breakers:
        raise HTTPException(status_code=404, detail=f"Provider '{safe_name}' not found")

    cb = llm_bus.circuit_breakers[name]

    # Capture previous config
    previous_config = CircuitBreakerConfig(
        failure_threshold=cb.config.failure_threshold,
        recovery_timeout_seconds=cb.config.recovery_timeout,
        success_threshold=cb.config.success_threshold,
        timeout_duration_seconds=cb.config.timeout_duration,
    )

    # Update config fields that were provided
    if body.failure_threshold is not None:
        cb.config.failure_threshold = body.failure_threshold
    if body.recovery_timeout_seconds is not None:
        cb.config.recovery_timeout = body.recovery_timeout_seconds
    if body.success_threshold is not None:
        cb.config.success_threshold = body.success_threshold
    if body.timeout_duration_seconds is not None:
        cb.config.timeout_duration = body.timeout_duration_seconds

    # Build new config response
    new_config = CircuitBreakerConfig(
        failure_threshold=cb.config.failure_threshold,
        recovery_timeout_seconds=cb.config.recovery_timeout,
        success_threshold=cb.config.success_threshold,
        timeout_duration_seconds=cb.config.timeout_duration,
    )

    logger.info(f"Circuit breaker config for '{safe_name}' updated")

    return SuccessResponse(
        data=CircuitBreakerConfigUpdateResponse(
            success=True,
            provider_name=name,
            previous_config=previous_config,
            new_config=new_config,
            message="Circuit breaker configuration updated",
        )
    )


# ============================================================================
# PUT /system/llm/providers/{name}/priority - Update provider priority
# ============================================================================


@router.put(
    "/providers/{name}/priority",
    responses={
        404: {"description": "Provider not found"},
        503: {"description": "Service registry not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def update_provider_priority(
    request: Request,
    name: str,
    body: ProviderPriorityUpdateRequest,
) -> SuccessResponse[ProviderPriorityUpdateResponse]:
    """
    Update a provider's priority level.

    Changes where this provider falls in the selection order:
    - critical: Always try first
    - high: Primary providers
    - normal: Standard providers
    - low: Use when others unavailable
    - fallback: Last resort
    """
    from ciris_engine.logic.persistence.llm_providers import LLMProviderConfig, list_providers, update_provider

    registry = get_global_registry()

    # Find the provider to get current priority
    provider = registry.get_provider_by_name(name, ServiceType.LLM)
    if not provider:
        raise HTTPException(status_code=404, detail=f"Provider '{name}' not found")

    previous_priority = map_priority_to_api(provider.priority)
    new_internal_priority = get_internal_priority(body.priority)

    # Update the priority in registry (in-memory)
    success = registry.set_provider_priority(name, new_internal_priority, ServiceType.LLM)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to update priority for '{name}'")

    # Persist the priority change to survive restarts
    try:
        config_service = getattr(request.app.state, "config_service", None)
        if config_service:
            await remember_rank(config_service, name, new_internal_priority)
            await put_in_order(registry, config_service)
        providers = await list_providers(config_service)
        if name in providers:
            # Update the priority in the persisted config
            provider_config = providers[name]
            updated_config = LLMProviderConfig(
                provider_id=provider_config.provider_id,
                base_url=provider_config.base_url,
                model=provider_config.model,
                api_key=provider_config.api_key,
                priority=body.priority.value,
            )
            result = await update_provider(name, updated_config, config_service)
            if result.success:
                logger.info("Provider %r priority persisted: %s", name, body.priority.value)
            else:
                logger.warning("Provider %r priority updated but not persisted: %s", name, result.error)
    except Exception as e:
        logger.warning("Failed to persist priority for %r: %s", name, e)

    # %r escapes newlines / CR / non-printables in `name`, an unvalidated
    # FastAPI path param (PUT /providers/{name}/priority), so a crafted
    # provider name cannot forge log lines (CWE-117 / Sonar S5145).
    logger.info("Provider %r priority changed from %s to %s", name, previous_priority, body.priority)

    return SuccessResponse(
        data=ProviderPriorityUpdateResponse(
            success=True,
            provider_name=name,
            previous_priority=previous_priority,
            new_priority=body.priority,
            message=f"Priority updated from {previous_priority.value} to {body.priority.value}",
        )
    )


# ============================================================================
# DELETE /system/llm/providers/{name} - Unregister a provider
# ============================================================================


@router.delete(
    "/providers/{name}",
    responses={
        404: {"description": "Provider not found"},
        503: {"description": "Service registry not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def delete_provider(
    request: Request,
    name: str,
) -> SuccessResponse[ProviderDeleteResponse]:
    """
    Remove an LLM provider, for good: what the list shows after this is what the next start builds.

    CIRIS's hosted AI has a switch of its own (``/ciris-services/disable``), and removing it turns that switch off.
    """
    registry = get_global_registry()

    # Check if provider exists
    provider = registry.get_provider_by_name(name, ServiceType.LLM)
    if not provider:
        raise HTTPException(status_code=404, detail=f"Provider '{name}' not found")
    safe_name = _sanitize_for_log(name)
    built_at_start = not (getattr(provider, "metadata", None) or {}).get("added_at_runtime")

    if built_at_start and name in (HOSTED_MAIN_PROVIDER, HOSTED_BESIDE_ANOTHER):
        _turn_hosted_ai_off(registry)
        await take_back_unused(registry)
        return SuccessResponse(
            data=ProviderDeleteResponse(
                success=True,
                provider_name=name,
                message=f"Provider '{name}' has been removed: CIRIS services are off.",
            )
        )

    # Unregister, and with it the copies of itself it shares its load with (CIRIS_LLM_REPLICAS)
    success = registry.unregister(name)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to unregister '{name}'")
    for other in _llm_providers(registry):
        if (getattr(other, "metadata", None) or {}).get("replica_of") == name:
            registry.unregister(other.name)
    await take_back_unused(registry)
    logger.info("Provider '%s' unregistered", safe_name)

    # Remove from wherever a start would bring it back: the graph, or the settings file
    persist_result = await persist_delete_provider(
        name=name,
        config_service=getattr(request.app.state, "config_service", None),
        built_at_start=built_at_start,
        hosted_stays=any(other.name == HOSTED_BESIDE_ANOTHER for other in _llm_providers(registry)),
    )
    message = f"Provider '{name}' has been unregistered"
    if persist_result.success:
        logger.info(
            "Removed provider '%s' from persisted config (graph=%s, env=%s)",
            safe_name,
            persist_result.graph_persisted,
            persist_result.env_persisted,
        )
    elif persist_result.error and "not found" not in persist_result.error:
        # Only warn if it's not a "not found" error (provider might not have been persisted)
        safe_error = _sanitize_for_log(persist_result.error or "", max_length=128)
        logger.warning("Failed to remove provider '%s' from persisted config: %s", safe_name, safe_error)
        message = f"Provider '{name}' has been unregistered until the next start. {persist_result.error}."

    # A provider added later under the same name starts without this one's rank, and what is left is ranked anew.
    config_service = getattr(request.app.state, "config_service", None)
    if config_service:
        await remember_rank(config_service, name, None)
        await put_in_order(registry, config_service)

    return SuccessResponse(data=ProviderDeleteResponse(success=True, provider_name=name, message=message))


def _llm_providers(registry: ServiceRegistry) -> List[ServiceProvider[Any]]:
    """The LLM providers registered now, in a list of their own: it is walked while some are taken out."""
    return list(registry._services.get(ServiceType.LLM, []))


def _turn_hosted_ai_off(registry: ServiceRegistry) -> int:
    """Turn CIRIS's hosted AI off, for this process and every start after it. How many providers that took out."""
    if not set_ciris_services_disabled(True):
        raise HTTPException(status_code=500, detail="Failed to persist CIRIS_SERVICES_DISABLED to .env")
    os.environ["CIRIS_SERVICES_DISABLED"] = "true"

    hosted = [provider for provider in _llm_providers(registry) if is_hosted(provider)]
    for provider in hosted:
        registry.unregister(provider.name)
        logger.info(f"Unregistered CIRIS provider: {provider.name}")
    logger.info(f"CIRIS services disabled - {len(hosted)} providers unregistered")
    return len(hosted)


# ============================================================================
# POST /system/llm/providers - Add a new provider
# ============================================================================


@router.post(
    "/providers",
    responses={
        400: {"description": "Invalid provider configuration"},
        409: {"description": "A provider with that name is already registered"},
        503: {"description": "Required services not available"},
    },
    dependencies=[SetupOrAdminDep],
)
async def add_provider(
    request: Request,
    body: AddProviderRequest,
) -> SuccessResponse[AddProviderResponse]:
    """
    Add a new LLM provider to the bus.

    This endpoint allows registering discovered local inference servers
    or additional cloud providers at runtime. The provider will be
    immediately available for use.

    For local inference servers (Ollama, llama.cpp, vLLM, etc.):
    - api_key can be empty or omitted
    - base_url should point to the server (e.g., http://192.168.1.100:11434/v1)

    For cloud providers:
    - api_key is required
    - base_url is optional (uses provider defaults)
    """
    from ciris_engine.logic.services.runtime.llm_service.service import OpenAICompatibleClient, runtime_provider_config
    from ciris_engine.schemas.services.capabilities import LLMCapabilities

    registry = get_global_registry()

    # Get required services from app state
    telemetry_service = getattr(request.app.state, "telemetry_service", None)
    time_service = getattr(request.app.state, "time_service", None)

    # TELEMETRY IS OPTIONAL — DO NOT GATE ON IT (CIRISAgent#1074).
    #
    # This refused the request unless BOTH were present, and TelemetryService is
    # #9 of 22: it is deliberately NOT in the first-run minimal set (TimeService
    # … WiseAuthority, 10 services) that serves the setup wizard. So adding an
    # LLM provider during setup — the one thing setup exists to do — failed with
    #
    #     503 Required services (telemetry, time) not available
    #
    # while the agent was working exactly as designed.
    #
    # And it was never needed: OpenAICompatibleClient declares
    # `telemetry_service: Optional[...] = None` and guards every use of it. The
    # only genuinely required service here is time, which is #1 and always up.
    if not time_service:
        raise HTTPException(status_code=503, detail="Time service not available")

    # Where its key goes: the address in the request, else the provider's own, else nowhere.
    try:
        base_url = address_for(body.provider_id, body.base_url)
    except NoProviderAddress as no_address:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(no_address))
    not_theirs = KEY_OWNERS.refusal(base_url, body.api_key)
    if not_theirs:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=not_theirs)

    # Generate provider name if not provided
    provider_name = body.name
    if not provider_name:
        # Generate from provider_id and base_url (strip protocol for ID generation)
        # NOSONAR - string manipulation, not a connection; local servers commonly use HTTP
        url_part = base_url.replace("http://", "").replace("https://", "").replace("/", "_").replace(":", "_")
        provider_name = f"{body.provider_id}_{url_part}"

    # Check if provider already exists
    existing = registry.get_provider_by_name(provider_name, ServiceType.LLM)
    if existing:
        # NAME WHAT EXISTS AND HOW TO PROCEED (CIRISAgent#1065).
        #
        # A user adding Groq got "Add profile failed: 400 failed request" and no
        # way forward. He already had a Groq provider — but the UI was showing
        # his primary as `ciris_primary` (#1063), so nothing on screen told him
        # so, and the client discarded this `detail` anyway.
        #
        # Re-adding a provider almost always means "update it", so say which one
        # collides and what to do, rather than refusing anonymously.
        raise HTTPException(
            status_code=409,
            detail=(
                f"An LLM provider named '{provider_name}' is already registered. "
                "Remove it first, or add this one under a different name — "
                "pass `name` explicitly to keep both."
            ),
        )

    # Map API priority to internal priority
    priority_mapping = {
        ProviderPriority.CRITICAL: InternalPriority.CRITICAL,
        ProviderPriority.HIGH: InternalPriority.HIGH,
        ProviderPriority.NORMAL: InternalPriority.NORMAL,
        ProviderPriority.LOW: InternalPriority.LOW,
        ProviderPriority.FALLBACK: InternalPriority.FALLBACK,
    }
    internal_priority = priority_mapping.get(body.priority, InternalPriority.FALLBACK)

    # "default" IS NOT A MODEL (CIRISAgent#1078).
    #
    # This endpoint substituted the literal string "default" whenever the caller
    # omitted a model, then handed it to the provider as if it were real. Seen on
    # a Windows install running 2.9.24, five times per thought:
    #
    #   Error code: 404 - {'error': {'message': 'The model `default` does not
    #   exist or you do not have access to it.', 'code': 'model_not_found'}}
    #
    # Every DMA failed, the agent could not process a single message, and the
    # only clue was buried inside an instructor <failed_attempts> block.
    #
    # Same class as the cross-vendor `gpt-4o-mini` default removed in 2.9.27: an
    # invented placeholder standing in for "unknown", posted to a provider as
    # though the user had chosen it. A provider with no model cannot ever work,
    # so refusing at the door beats storing a value guaranteed to 404 — and the
    # refusal names the fix, which the 404 never did.
    if not (body.model or "").strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"No model specified for provider '{body.provider_id}'. A model name is required — "
                "there is no usable default, and storing one would fail at every call with "
                "'model_not_found'. Pick a model the provider actually serves; "
                "GET /v1/system/llm/models lists them."
            ),
        )

    try:
        # Same config the provider gets when restored after a restart: timeout
        # from the LLM budget profile for this provider (#1186), and a declared
        # local provider ("local", "local_inference", ...) needs no API key.
        llm_config = runtime_provider_config(body.provider_id, base_url, body.model or "", body.api_key)

        # Create and start service
        service = OpenAICompatibleClient(
            config=llm_config,
            telemetry_service=telemetry_service,
            time_service=time_service,
            service_name=provider_name,
        )
        await service.start()

        # Register with registry
        registry.register_service(
            service_type=ServiceType.LLM,
            provider=service,
            priority=internal_priority,
            capabilities=[LLMCapabilities.CALL_LLM_STRUCTURED],
            metadata={
                "provider": body.provider_id,
                "model": body.model,
                "base_url": base_url,
                "added_at_runtime": True,
            },
        )

        # A provider that points at the CIRIS proxy authenticates with the hour-lived ID token, like any
        # other proxy service: it must hear token_refreshed, or it is dead an hour after it is added.
        signal_bus = getattr(getattr(request.app.state, "resource_monitor", None), "signal_bus", None)
        if signal_bus is not None and service.listen_for_token_refresh(signal_bus):
            logger.info(f"LLM provider '{provider_name}' listens for token refreshes")

        logger.info(f"Added LLM provider '{provider_name}' with priority {body.priority.value}")

        # Persist provider configuration for restart survival (both graph AND .env)
        provider_config = LLMProviderConfig(
            provider_id=body.provider_id,
            base_url=base_url,
            model=body.model,
            api_key=body.api_key or "",
            priority=body.priority.value,
        )

        config_service = getattr(request.app.state, "config_service", None)
        persist_result = await persist_create_provider(
            name=provider_name,
            config=provider_config,
            config_service=config_service,
        )

        if persist_result.success:
            logger.info(
                f"Persisted LLM provider '{provider_name}' "
                f"(graph={persist_result.graph_persisted}, env={persist_result.env_persisted})"
            )
        else:
            logger.warning(f"Failed to persist provider '{provider_name}': {persist_result.error}")

        await put_in_order(registry, config_service)

        # Hot-reload: If agent processor wasn't initialized (no LLM at startup),
        # trigger component rebuild now that we have a provider
        runtime = getattr(request.app.state, "runtime", None)
        if runtime and not getattr(runtime, "agent_processor", None):
            logger.info(f"Hot-loading agent processor with new LLM provider '{provider_name}'")
            try:
                # Set the LLM service reference on service_initializer
                # Note: runtime.llm_service is a read-only property that delegates to service_initializer
                if hasattr(runtime, "service_initializer") and runtime.service_initializer:
                    runtime.service_initializer.llm_service = service
                # Builds the processor AND starts it: built alone, it answered nothing until a restart
                if await runtime.start_ai():
                    logger.info("Agent processor hot-loaded and started")
            except Exception as e:
                logger.warning(f"Failed to hot-load agent processor: {e}")

        return SuccessResponse(
            data=AddProviderResponse(
                success=True,
                provider_name=provider_name,
                provider_id=body.provider_id,
                base_url=base_url,
                priority=body.priority,
                message=f"Provider '{provider_name}' added successfully",
            )
        )

    except Exception as e:
        logger.error(f"Failed to add provider '{provider_name}': {e}")
        raise HTTPException(status_code=500, detail=f"Failed to add provider: {str(e)}")


# ============================================================================
# POST /system/llm/ciris-services/disable - Disable CIRIS hosted services
# ============================================================================


@router.post(
    "/ciris-services/disable",
    responses={
        500: {"description": "Failed to disable CIRIS services"},
    },
    dependencies=[SetupOrAdminDep],
)
async def disable_ciris_services(
    request: Request,
) -> SuccessResponse[CirisServicesStatusResponse]:
    """
    Disable CIRIS hosted services (LLM providers and tools).

    This sets CIRIS_SERVICES_DISABLED=true in the .env file, which:
    - Prevents CIRIS LLM providers from being created on startup
    - Disables CIRIS hosted tools
    - Takes effect immediately for new requests and persists across restarts
    """
    registry = get_global_registry()
    count = _turn_hosted_ai_off(registry)
    await take_back_unused(registry)

    return SuccessResponse(
        data=CirisServicesStatusResponse(
            disabled=True,
            message=f"CIRIS services disabled. {count} provider(s) unregistered.",
        )
    )


# ============================================================================
# POST /system/llm/ciris-services/enable - Re-enable CIRIS hosted services
# ============================================================================


@router.post(
    "/ciris-services/enable",
    responses={
        500: {"description": "Failed to enable CIRIS services"},
    },
    dependencies=[SetupOrAdminDep],
)
async def enable_ciris_services(
    request: Request,
) -> SuccessResponse[CirisServicesStatusResponse]:
    """
    Re-enable CIRIS hosted services.

    This sets CIRIS_SERVICES_DISABLED=false in the .env file.
    CIRIS providers will be registered on next restart.
    """
    # Set the flag in .env
    if not set_ciris_services_disabled(False):
        raise HTTPException(status_code=500, detail="Failed to persist CIRIS_SERVICES_DISABLED to .env")

    # Clear in current process environment
    os.environ.pop("CIRIS_SERVICES_DISABLED", None)

    logger.info("CIRIS services re-enabled (will take effect on next restart)")

    return SuccessResponse(
        data=CirisServicesStatusResponse(
            disabled=False,
            message="CIRIS services enabled. Providers will be registered on next restart.",
        )
    )


# ============================================================================
# GET /system/llm/ciris-services/status - Get CIRIS services status
# ============================================================================


@router.get(
    "/ciris-services/status",
    dependencies=[SetupOrAdminDep],
)
async def get_ciris_services_status(
    request: Request,
) -> SuccessResponse[CirisServicesStatusResponse]:
    """
    Get the current CIRIS services status.

    Returns whether CIRIS services are disabled.
    """
    disabled = get_ciris_services_disabled()

    return SuccessResponse(
        data=CirisServicesStatusResponse(
            disabled=disabled,
            message="CIRIS services are disabled" if disabled else "CIRIS services are enabled",
        )
    )
