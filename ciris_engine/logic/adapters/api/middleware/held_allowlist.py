"""What the API still serves while the owner's emergency stop stands.

An explicit ALLOWLIST: a route is refused unless it is named here. The agent
stays up so its owner can resume it and so anyone can see why it is not
answering; it does nothing else. Everything outside the list answers 423 with
``{"detail": {"kind": "stopped_by_owner", "message", "since"}}`` -- the same
``kind`` id `GET /v1/agent/conditions` reports, so a refused request and the
status read name the same thing.

THE HELP AND REPORT CHANNEL (CC 3.4) must survive an emergency stop. The agent
serves no such route today: crisis resources exist only as a schema and a
prompt formatter (model-mediated), and there is no report route, no minor or
age-band handling and no hard_case signal. `HELP_CHANNEL_PREFIXES` is the named
slot for those routes when they exist. Add a route here only if it is fixed
and model-free; nothing that reasons may be served while stopped.
"""

from __future__ import annotations

from typing import Awaitable, Callable, Tuple

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from ciris_engine.schemas.runtime.agent_conditions import AgentConditionKind, AgentConditionRefusal

#: Sign-in and session checks: the owner must be able to reach the agent.
AUTH_PREFIXES: Tuple[str, ...] = ("/v1/auth",)
#: Why it is not answering, and that it is alive.
#: `/v1/setup/status` is the client's first, sessionless read (is this agent set up?): it reads and changes nothing.
STATUS_PATHS: Tuple[str, ...] = ("/v1/system/health", "/v1/agent/conditions", "/v1/setup/status")
#: The stop and the resume themselves (the signature is the authentication), at the root and under /v1.
EMERGENCY_PREFIXES: Tuple[str, ...] = ("/emergency", "/v1/emergency")
#: A host replacing its own runtime: the next start reads the record and comes back held.
HOST_PATHS: Tuple[str, ...] = ("/v1/system/local-shutdown",)
#: CC 3.4 help and report channel routes. None exist yet (see the module docstring).
HELP_CHANNEL_PREFIXES: Tuple[str, ...] = ()

HELD_HTTP_STATUS = 423


def served_while_stopped(path: str) -> bool:
    """True when `path` is on the allowlist. Paths outside /v1 and /emergency are static files, not agent routes."""
    if path in STATUS_PATHS or path in HOST_PATHS:
        return True
    for prefix in AUTH_PREFIXES + EMERGENCY_PREFIXES + HELP_CHANNEL_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return not (path == "/v1" or path.startswith("/v1/"))


async def held_allowlist(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Refuse every route off the allowlist while the stopped record stands. One file `stat` per request."""
    from ciris_engine.logic.utils import emergency_stop
    from ciris_engine.logic.utils.agent_conditions import REFUSAL_MESSAGES, stopped_condition

    if request.method == "OPTIONS" or served_while_stopped(request.url.path) or not emergency_stop.stop_standing():
        return await call_next(request)
    condition = stopped_condition()
    if condition is None:  # resumed between the two reads
        return await call_next(request)
    # A path that is no route of this agent is answered as on any day (404, or 405 for a wrong method): no
    # handler runs for it, and a 401 or 423 there would tell a caller without a session that a stop stands.
    if not _is_a_route(request):
        return await call_next(request)
    # Only a signed-in party is told why (CC 7.5.5, CC's ruling 2026-12-04: "No route answers the question
    # without a session"). A caller with no valid session gets the refusal it would get on any day.
    unauthenticated = await _refusal_without_session(request)
    if unauthenticated is not None:
        # The node-proxy catch-all matches every `/v1` path the brain does not serve, an absent one included. Its
        # answer on any day is the node's own (404 for an absent path, the node's 401 for a node route without a
        # session), so that is the answer here too; a 401 from this gate would tell the caller a stop stands.
        if _matched_only_by_node_proxy(request):
            return await call_next(request)
        return unauthenticated
    body = AgentConditionRefusal(
        kind=AgentConditionKind.STOPPED_BY_OWNER,
        message=REFUSAL_MESSAGES[AgentConditionKind.STOPPED_BY_OWNER],
        since=condition.since,
    )
    return JSONResponse(status_code=HELD_HTTP_STATUS, content={"detail": body.model_dump(mode="json")})


async def _refusal_without_session(request: Request) -> "Response | None":
    """None when the caller holds a valid session; otherwise the ordinary authentication refusal (401/403/503)."""
    from fastapi import HTTPException

    from ..dependencies.auth import get_auth_context, get_auth_service

    try:
        await get_auth_context(request, request.headers.get("authorization"), get_auth_service(request))
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
    except Exception:  # noqa: BLE001 - an auth layer that cannot answer tells the caller nothing about the stop
        return JSONResponse(status_code=401, content={"detail": "Not authenticated"})
    return None


def _matched_only_by_node_proxy(request: Request) -> bool:
    """True when the first route that fully matches is the node-proxy catch-all (mounted last, so no agent route
    matched first). FastAPI either copies an included router's routes up (the endpoint is the proxy's) or keeps the
    router whole behind one wrapper (its ``original_router`` is the proxy's router)."""
    from starlette.routing import Match, Mount

    from ..routes import node_proxy

    for route in request.app.router.routes:
        if isinstance(route, Mount):
            continue
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return (
                getattr(route, "endpoint", None) is node_proxy.forward_to_node
                or getattr(route, "original_router", None) is node_proxy.router
            )
    return False


def _is_a_route(request: Request) -> bool:
    """True when the app has a route for this path AND method. Mounts (static files) are not agent routes."""
    from starlette.routing import Match, Mount

    for route in request.app.router.routes:
        if isinstance(route, Mount):
            continue
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return True
    return False
