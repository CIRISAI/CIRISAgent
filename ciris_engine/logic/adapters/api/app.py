"""
FastAPI application for CIRIS API v1.

This module creates and configures the FastAPI application with all routes.
"""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.setup.first_run import is_first_run

# Import rate limiting middleware
from .middleware.own_pages import OwnPagesOnly, listens_on_this_device_only
from .middleware.rate_limiter import RateLimitMiddleware

# Import all route modules from adapter
from .routes import (
    agent,
    audit,
    auth_proxy,
    billing,
    config,
    consent,
    dsar,
    emergency,
    memory,
    my_data,
    node_identity,
    node_proxy,
    partnership,
    scheduler,
    setup,
    system,
    system_extensions,
    telemetry,
    telemetry_export,
    tickets,
    tools,
    transparency,
    users,
    verification,
    verify_status,
    wa,
)

# Import auth service
from .services.auth_service import APIAuthService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application lifecycle."""
    # Startup
    print("Starting CIRIS API...")
    # Note: Founding partnership reconciliation is handled by config_migration.py
    # during runtime initialization (PARTNERSHIP_MIGRATION step).
    yield
    # Shutdown
    print("Shutting down CIRIS API...")


# ============================================================================
# Helper functions to reduce cognitive complexity (SonarCloud S3776)
# ============================================================================


def _configure_cors(app: FastAPI, adapter_config: Any) -> None:
    """Configure CORS middleware based on adapter config."""
    cors_enabled = bool(getattr(adapter_config, "cors_enabled", True))
    configured_origins = getattr(adapter_config, "cors_origins", None)
    cors_origins: list[str] = configured_origins if isinstance(configured_origins, list) else []
    cors_allow_credentials = bool(getattr(adapter_config, "cors_allow_credentials", False))

    if not cors_enabled or not cors_origins:
        return  # a browser lets no page from elsewhere send JSON here, or read an answer

    # Browsers reject wildcard origins with credentials; fail safe by disabling credentials
    if "*" in cors_origins and cors_allow_credentials:
        print("CORS warning: wildcard origins cannot use credentials. Disabling credentials.")
        cors_allow_credentials = False

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _configure_own_pages(app: FastAPI, adapter_config: Any) -> None:
    """Refuse web pages from elsewhere, before every other middleware, route and proxy."""
    if adapter_config is None:
        return
    configured = getattr(adapter_config, "cors_origins", None)
    origins: list[str] = configured if isinstance(configured, list) else []
    if "*" in origins:
        return
    host = str(getattr(adapter_config, "host", ""))
    app.add_middleware(
        OwnPagesOnly, origins=origins, this_device_only=listens_on_this_device_only(host), first_run=is_first_run
    )


def _configure_rate_limiting(app: FastAPI, adapter_config: Any) -> None:
    """Configure rate limiting middleware if enabled."""
    if not adapter_config or not getattr(adapter_config, "rate_limit_enabled", False):
        return

    rate_limit = getattr(adapter_config, "rate_limit_per_minute", 60)
    rate_limit_middleware = RateLimitMiddleware(requests_per_minute=rate_limit)

    @app.middleware("http")
    async def rate_limit_wrapper(request: Request, call_next: Callable[..., Any]) -> Response:
        return await rate_limit_middleware(request, call_next)

    print(f"Rate limiting enabled: {rate_limit} requests per minute")


def _initialize_app_state(app: FastAPI, runtime: Any) -> None:
    """Initialize app.state with runtime and service placeholders."""
    app.state.runtime = runtime
    app.state.auth_service = APIAuthService()

    # Graph Services (7)
    app.state.memory_service = None
    app.state.consent_manager = None
    app.state.config_service = None
    app.state.telemetry_service = None
    app.state.audit_service = None
    app.state.incident_management_service = None
    app.state.tsdb_consolidation_service = None

    # Infrastructure Services (7)
    app.state.time_service = None
    app.state.shutdown_service = None
    app.state.initialization_service = None
    app.state.authentication_service = None
    app.state.resource_monitor = None
    app.state.database_maintenance_service = None
    app.state.secrets_service = None

    # Governance Services (4)
    app.state.wise_authority_service = None
    app.state.wa_service = None
    app.state.adaptive_filter_service = None
    app.state.visibility_service = None
    app.state.self_observation_service = None

    # Runtime Services (3)
    app.state.llm_service = None
    app.state.runtime_control_service = None
    app.state.task_scheduler = None

    # Tool Services (1)
    app.state.secrets_tool_service = None

    # Infrastructure components
    app.state.service_registry = None
    app.state.agent_processor = None
    app.state.message_handler = None
    app.state.communication_service = None
    app.state.tool_service = None
    app.state.adapter_configuration_service = None
    app.state.tool_bus = None
    app.state.memory_bus = None


def _mount_gui_assets(app: FastAPI) -> None:
    """Mount GUI static assets or configure API-only mode.

    Priority order:
    1. WASM app (wasm_static/) - for HA addon and web deployments
    2. Android GUI (android_gui_static/) - for Android app
    3. Next.js dashboard (gui_static/) - for standalone deployments
    4. API-only mode - no GUI served
    """
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    from ciris_engine.logic.utils.path_resolution import is_android, is_managed

    package_root = Path(__file__).resolve().parent.parent.parent.parent
    android_gui_dir = package_root.parent / "android_gui_static"
    gui_static_dir = package_root / "gui_static"
    wasm_static_dir = package_root / "wasm_static"

    # Also check common Docker/HA addon locations
    alt_wasm_dirs = [
        Path("/app/wasm_static"),
        Path("/app/ciris_engine/wasm_static"),
        package_root.parent / "wasm_static",
    ]

    # Find WASM directory (priority for web/HA deployments)
    wasm_dir = None
    if wasm_static_dir.exists() and any(wasm_static_dir.iterdir()):
        wasm_dir = wasm_static_dir
    else:
        for alt_dir in alt_wasm_dirs:
            if alt_dir.exists() and any(alt_dir.iterdir()):
                wasm_dir = alt_dir
                break

    # Choose appropriate GUI directory
    if is_android() and android_gui_dir.exists() and any(android_gui_dir.iterdir()):
        gui_static_dir = android_gui_dir
        print(f" Using Android GUI static assets: {gui_static_dir}")

    # Skip GUI in managed/Docker mode (unless WASM is available)
    if is_managed() and not wasm_dir:
        print("[INFO] GUI disabled in managed mode (manager provides frontend)")
        _add_api_root_endpoint(app, "managed_mode", "Running in managed mode - GUI provided by CIRIS Manager")
    elif wasm_dir:
        # WASM app takes priority - mount at root for HA addon
        app.mount("/", StaticFiles(directory=str(wasm_dir), html=True), name="wasm_gui")
        print(f"[OK] WASM GUI enabled at / (static assets: {wasm_dir})")
    elif gui_static_dir.exists() and any(gui_static_dir.iterdir()):
        app.mount("/", StaticFiles(directory=str(gui_static_dir), html=True), name="gui")
        print(f"[OK] GUI enabled at / (static assets: {gui_static_dir})")
    else:
        _add_api_root_endpoint(app, "desktop_app", "Use CIRIS Desktop app to connect to this API server")
        print("[INFO] API-only mode - use CIRIS Desktop app to connect")


def _add_api_root_endpoint(app: FastAPI, gui_status: str, message: str) -> None:
    """Add a root endpoint for API-only mode."""
    from ciris_engine import __version__

    @app.get("/")
    def root() -> dict[str, str]:
        return {
            "name": "CIRIS API",
            "version": __version__,
            "docs": "/docs",
            "redoc": "/redoc",
            "openapi": "/openapi.json",
            "health": "/health",
            "gui": gui_status,
            "message": message,
        }

    @app.get("/health")
    def health() -> dict[str, Any]:
        """Root-level health check (no /v1 prefix needed).

        Surfaces the CIRISVerify storage descriptor when available
        (ciris-verify >= 1.8.0) so operators can confirm the identity-seed
        keyring is on a persistent volume rather than container ephemeral
        storage. See issue #708. Field is omitted (not null) when the
        loaded ciris-verify is older or the descriptor isn't yet exposed —
        keeps the health-check payload small for callers that don't care.
        """
        payload: dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "api": "running",
        }
        try:
            from ciris_engine.logic.services.infrastructure.authentication.verifier_singleton import (
                get_storage_descriptor,
            )

            descriptor = get_storage_descriptor()
            if descriptor is not None:
                payload["storage_descriptor"] = descriptor
        except Exception:
            # /health MUST NOT 500 because of an optional surfacing helper.
            pass
        return payload


def create_app(runtime: Any = None, adapter_config: Any = None) -> FastAPI:
    """
    Create and configure the FastAPI application.

    Args:
        runtime: Optional runtime instance for service access
        adapter_config: Optional APIAdapterConfig instance

    Returns:
        Configured FastAPI application
    """
    from ciris_engine.logic.runtime.startup_logging import set_api_status

    print("[STARTUP] Creating API application...")
    set_api_status("creating_api")

    # Determine root_path for reverse proxy support
    root_path = ""
    if adapter_config and hasattr(adapter_config, "proxy_path") and adapter_config.proxy_path:
        root_path = adapter_config.proxy_path
        print(f"Configuring FastAPI with root_path='{root_path}' for reverse proxy support")

    app = FastAPI(
        title="CIRIS API v1",
        description="What the agent serves. Chat, contacts and sign-in are the node's, on the same /v1.",
        version=CIRIS_VERSION,
        lifespan=lifespan,
        root_path=root_path or "",
        redirect_slashes=False,  # We strip trailing slashes in middleware
    )

    # Strip trailing slashes in-place so clients that append "/" don't get 404s.
    # FastAPI's redirect_slashes sends a 307 redirect, but some HTTP clients
    # (e.g. Ktor/Darwin on iOS) drop the Authorization header on redirect.
    @app.middleware("http")
    async def _strip_trailing_slash(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.url.path != "/" and request.url.path.endswith("/"):
            request.scope["path"] = request.url.path.rstrip("/")
        response = await call_next(request)
        if response.status_code == 404:
            import logging

            logging.getLogger("ciris.api").warning(
                "[404_DEBUG] path=%s method=%s auth=%s",
                request.url.path,
                request.method,
                "present" if request.headers.get("authorization") else "missing",
            )
        return response

    # The owner's emergency stop: an explicit allowlist of what is still served
    # (middleware/held_allowlist.py). Registered before the routes exist, so it
    # holds from the first request the listener accepts after a restart.
    from .middleware.held_allowlist import held_allowlist

    app.middleware("http")(held_allowlist)

    # Add cache-control headers for static files to prevent stale WASM cache
    # This fixes the "hard reload required" issue in Home Assistant ingress
    @app.middleware("http")
    async def _add_cache_control(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        path = request.url.path

        # For index.html and root path, always revalidate (no caching)
        if path == "/" or path.endswith("/index.html") or path.endswith(".html"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        # For JS and WASM files, use short cache with revalidation
        elif path.endswith(".js") or path.endswith(".wasm"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        # For other static assets (CSS, images), allow short caching
        elif any(path.endswith(ext) for ext in [".css", ".png", ".jpg", ".svg", ".ico", ".woff", ".woff2"]):
            response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"

        return response

    # Configure middleware
    print("[STARTUP] Configuring middleware...")
    set_api_status("configuring_middleware")
    _configure_cors(app, adapter_config)
    _configure_rate_limiting(app, adapter_config)
    _configure_own_pages(app, adapter_config)  # added last, so it is asked first

    # Initialize app state with runtime and service placeholders
    if runtime:
        print("[STARTUP] Initializing runtime state...")
        set_api_status("initializing_runtime")
        _initialize_app_state(app, runtime)

    # Mount v1 API routes
    print("[STARTUP] Registering API routes...")
    set_api_status("registering_routes")
    v1_routers = [
        setup.router,
        agent.router,
        billing.router,
        tools.router,
        memory.router,
        system_extensions.router,
        system.router,
        config.router,
        telemetry.router,
        telemetry_export.router,
        audit.router,
        wa.router,
        # One exact /v1/system path: the node's key and custody with the agent's attestation over it.
        verify_status.router,
        auth_proxy.router,
        users.router,
        consent.router,
        dsar.router,
        my_data.router,
        node_identity.router,
        tickets.router,
        scheduler.router,
        verification.router,
        partnership.router,
        transparency.router,
    ]

    for router in v1_routers:
        app.include_router(router, prefix="/v1")

    # LAST, deliberately. FastAPI matches in registration order, so every brain
    # route above still wins; this only catches /v1 paths the brain does not
    # serve and forwards them to the folded node. It makes the agent ONE surface:
    # /v1/setup is split across brain and node (list-models here, claim-remote
    # there) and no single address answered both, which is what broke desktop
    # BYOK. See routes/node_proxy.py.
    # The emergency routes under /v1 as well, BEFORE the catch-all: the folded
    # node forwards /v1/emergency/* to this listener unchanged.
    app.include_router(emergency.router, prefix="/v1")
    before_the_node = len(app.router.routes)
    app.include_router(node_proxy.router, prefix="/v1")
    app.state.catch_all = app.router.routes[
        before_the_node
    ]  # an adapter's routes go in front of it (adapter_routes.py)

    # Emergency shutdown at root level (no /v1 prefix): a seated-WA hybrid
    # signature is the authentication.
    app.include_router(emergency.router)

    print("[STARTUP] Routes registered successfully")
    set_api_status("routes_registered")

    # Mount GUI static assets (MUST be LAST for proper route priority)
    _mount_gui_assets(app)

    print("[STARTUP] API application ready")
    set_api_status("api_ready")
    _declare_held_refusal(app)
    return app


def _declare_held_refusal(app: FastAPI) -> None:
    """Put the owner's-stop refusal (423) into the OpenAPI of every route that can give it.

    The refusal comes from the ``held_allowlist`` middleware, not from the routes, so no route declares it. A
    client's route check reads the contract from the OpenAPI; this is where the contract says it.
    """
    from ciris_engine.schemas.runtime.agent_conditions import AgentConditionRefusal

    from .middleware.held_allowlist import HELD_HTTP_STATUS, served_while_stopped

    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        spec = generate()
        schemas = spec.setdefault("components", {}).setdefault("schemas", {})
        schemas.setdefault(
            "AgentConditionRefusal",
            AgentConditionRefusal.model_json_schema(ref_template="#/components/schemas/{model}"),
        )
        schemas.setdefault(
            "HeldRefusalBody",
            {
                "type": "object",
                "required": ["detail"],
                "properties": {"detail": {"$ref": "#/components/schemas/AgentConditionRefusal"}},
            },
        )
        held = {
            "description": "The agent is stopped by its owner (answered to a caller with a valid session only).",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HeldRefusalBody"}}},
        }
        for path, operations in spec.get("paths", {}).items():
            if served_while_stopped(path):
                continue
            for operation in operations.values():
                if isinstance(operation, dict) and "responses" in operation:
                    operation["responses"].setdefault(str(HELD_HTTP_STATUS), held)
        app.openapi_schema = spec
        return spec

    app.openapi = openapi  # type: ignore[method-assign]


# For running standalone (development)
if __name__ == "__main__":
    import os

    import uvicorn

    app = create_app()
    # Use environment variable or secure default (localhost only)
    host = os.environ.get("CIRIS_API_HOST", "127.0.0.1")
    port = int(os.environ.get("CIRIS_API_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
