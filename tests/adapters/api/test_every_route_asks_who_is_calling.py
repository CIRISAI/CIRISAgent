"""Every route of the agent's API asks who is calling, and for an admin, or stands here with the reason why it does not.

`POST /v1/setup/location` wrote the settings file for anybody from 2.4.3 to 3.1.2, and no test could have said so: each
route is tested for what it does with a session. This one walks all of them.
"""

import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.api import APIRole

#: What refuses a call without a session. The `setup` ones let the first run in, when nobody has a session yet.
GUARDS = {
    "get_auth_context",
    "get_current_user",
    "require_setup_mode",
    "_require_setup_or_admin",
    "require_setup_or_admin",
}

#: Open to anybody, and why. A route that changes something needs a reason of its own.
OPEN: Dict[str, str] = {
    "GET /": "what this address is",
    "GET /health": "is it up",
    "GET /v1/system/health": "is it up; says more to a session",
    "GET /v1/system/startup-status": "how far the start is; the app shows it before anybody can sign in",
    "GET /v1/identity": "the node's public name and keys",
    "GET /v1/agent/verify-status": "the node's public key and what holds it",
    "GET /v1/system/verify-status": "the same, under its other name",
    "GET /v1/setup/status": "does this home need setup; asked before anybody can sign in",
    "GET /v1/setup/free-tools": "which tools need no key and whom they ask; the setup shows their switches",
    "GET /v1/setup/config": "asks inside: a session once setup is done",
    "GET /v1/setup/countries": "a list that comes with the agent",
    "GET /v1/setup/location-search": "a list that comes with the agent",
    "GET /v1/setup/adapters/available": "a list that comes with the agent",
    "GET /v1/setup/attestation-status": "the integrity level, shown before sign-in",
    "GET /v1/setup/verify-status": "the integrity level, shown before sign-in",
    "GET /v1/setup/app-attest/nonce": "a random number for Apple's check, before sign-in",
    "GET /v1/setup/play-integrity/nonce": "a random number for Google's check, before sign-in",
    "POST /v1/setup/app-attest/verify": "Apple's own signed answer is the proof",
    "POST /v1/setup/play-integrity/verify": "Google's own signed answer is the proof",
    "POST /v1/setup/play-integrity/failed": "can only lower the integrity level that is shown",
    "GET /v1/consent/categories": "a fixed list",
    "GET /v1/consent/streams": "a fixed list",
    "POST /v1/dsar": "anybody may ask about their data; without a session it is only written down (test_dsar_who_asks)",
    "GET /v1/dsar/{ticket_id}": "the ticket's number is the proof",
    "GET /v1/dsar/{ticket_id}/deletion-status": "the ticket's number is the proof",
    "POST /v1/verification/deletion": "checks a signature and changes nothing",
    "POST /v1/verification/verify-signature": "checks a signature and changes nothing",
    "GET /v1/verification/keys/current": "a public key",
    "GET /v1/verification/keys/{key_id}.pub": "a public key",
    "GET /v1/verification/public/{deletion_id}": "a public page",
    "GET /v1/transparency/feed": "a public page",
    "GET /v1/transparency/policy": "a public page",
    "GET /v1/transparency/status": "a public page",
    "GET /v1/transparency/traces": "a public page",
    "GET /v1/transparency/traces/latest": "a public page",
    "GET /v1/system/adapters/oauth/callback": "a sign-in provider comes back here; the state it brings is the proof",
    "GET /v1/system/adapters/configure/{session_id}/oauth/callback": "the same",
    "GET /v1/system/adapters/configure/{session_id}/status": "the session's random id is the proof",
    "POST /emergency/shutdown": "the signature in the call is the proof",
    "POST /emergency/resume": "the signature in the call is the proof",
    "POST /v1/emergency/shutdown": "the signature in the call is the proof",
    "POST /v1/emergency/resume": "the signature in the call is the proof",
    "POST /v1/system/local-shutdown": "only from a program on this device; a web page is refused",
}

#: Open to anybody with a session, an OBSERVER's too: on a hosted agent that is any Google or Discord account. A route
#: is an admin's unless it stands here with the reason. "own" is what the caller's session proves to be theirs
#: (test_who_is_signed_in_sees_their_own, test_dsar_who_asks, test_a_room_of_ones_own hold it).
SIGNED_IN: Dict[str, str] = {
    "GET /v1/agent/attachments/policy": "a fixed list",
    "GET /v1/agent/channels": "own rooms, and the agent's home room",
    "GET /v1/agent/conditions": "what holds the agent; who and why only for the owner",
    "GET /v1/agent/history": "own room",
    "GET /v1/agent/identity": "the agent's name and purpose",
    "GET /v1/agent/status": "is it awake; the task it is at only for an admin",
    "POST /v1/agent/interact": "own room",
    "POST /v1/agent/message": "own room",
    "GET /v1/api/billing/credits": "own account; whether an answer is paid for",
    "GET /v1/api/billing/purchase/status/{payment_id}": "own purchase",
    "GET /v1/api/billing/transactions": "own account",
    "POST /v1/api/billing/google-play/verify": "own purchase, by the token sent along",
    "POST /v1/api/billing/purchase/initiate": "own purchase",
    "GET /v1/api/tools/available": "a fixed list",
    "GET /v1/api/tools/balance": "own account, by the token sent along",
    "GET /v1/api/tools/balance/{tool_name}": "own account, by the token sent along",
    "GET /v1/api/tools/check/{tool_name}": "own account, by the token sent along",
    "POST /v1/api/tools/purchase": "own purchase, by the token sent along",
    "GET /v1/consent/audit": "own",
    "GET /v1/consent/dsar/status/{request_id}": "own",
    "GET /v1/consent/impact": "own",
    "GET /v1/consent/partnership/status": "own",
    "GET /v1/consent/query": "own",
    "GET /v1/consent/status": "own",
    "POST /v1/consent/dsar/initiate": "own",
    "POST /v1/consent/grant": "own",
    "POST /v1/consent/revoke": "own",
    "POST /v1/dsar/multi-source": "own",
    "GET /v1/dsar/multi-source/{ticket_id}": "own",
    "GET /v1/dsar/multi-source/{ticket_id}/partial": "own",
    "DELETE /v1/dsar/multi-source/{ticket_id}": "own",
    "GET /v1/memory/stats": "how many there are of what",
    "GET /v1/memory/timeline": "own",
    "GET /v1/memory/visualize/graph": "own",
    "GET /v1/memory/{node_id}/edges": "own",
    "GET /v1/memory/recall/{node_id}": "own",
    "GET /v1/memory/{node_id:path}": "own",
    "POST /v1/memory/query": "own",
    "GET /v1/my-data/accord-settings": "how much detail traces hold, and how many went out",
    "GET /v1/my-data/capacity": "the agent's score",
    "GET /v1/my-data/lens-identifier": "under which number traces are kept, to ask for their deletion",
    "DELETE /v1/my-data/lens-traces": "changes nothing; says that it can't be done yet",
    "GET /v1/partnership/history/{user_id}": "empty since 3.1.3",
    "GET /v1/partnership/metrics": "empty since 3.1.3",
    "GET /v1/partnership/options": "empty since 3.1.3",
    "GET /v1/partnership/pending": "empty since 3.1.3",
    "GET /v1/scheduler/stats": "how many plans there are",
    "GET /v1/scheduler/tasks": "own",
    "GET /v1/system/adapters": "which run; their settings only for an admin",
    "GET /v1/system/adapters/{adapter_id}": "does it run; its settings only for an admin",
    "GET /v1/system/adapters/available": "a list that comes with the agent",
    "GET /v1/system/adapters/types": "a list that comes with the agent",
    "POST /v1/system/adapters/{adapter_name}/check-eligibility": "looks, changes nothing",
    "GET /v1/system/agent-mode": "which kind of device this is",
    "GET /v1/system/fabric": "versions",
    "GET /v1/system/federation": "the node's public name",
    "GET /v1/system/peers/federation-identity": "the node's public keys",
    "GET /v1/system/peers/my-node-code": "the node's public name",
    "GET /v1/system/processors": "a fixed list, and which state it is in",
    "GET /v1/system/resources": "memory and load",
    "GET /v1/system/runtime/queue": "how much there is to do",
    "GET /v1/system/runtime/reasoning-stream": "own room",
    "GET /v1/system/services": "do they run",
    "GET /v1/system/services/health": "do they run",
    "GET /v1/system/services/selection-logic": "a fixed text",
    "GET /v1/system/time": "the time",
    "GET /v1/system/tools": "a list that comes with the agent",
    "GET /v1/telemetry/metrics": "numbers",
    "GET /v1/telemetry/metrics/{metric_name}": "numbers",
    "GET /v1/telemetry/otlp/{signal}": "numbers; traces and logs only for an admin",
    "GET /v1/telemetry/overview": "numbers; the task it is at only for an admin",
    "GET /v1/telemetry/resources": "memory and load",
    "GET /v1/telemetry/resources/history": "memory and load",
    "GET /v1/telemetry/unified": "numbers",
    "GET /v1/tickets": "own",
    "GET /v1/tickets/stats": "own; a count of every ticket only for an admin",
    "GET /v1/tickets/sops": "a list that comes with the agent",
    "GET /v1/tickets/sops/{sop}": "a list that comes with the agent",
    "GET /v1/tickets/{ticket_id}": "own",
    "GET /v1/tickets/{ticket_id}/budget": "own",
    "POST /v1/tickets": "own",
    "PATCH /v1/tickets/{ticket_id}": "own; one that waits for a decision only by who may decide",
    "DELETE /v1/tickets/{ticket_id}": "own",
    "GET /v1/users/me/settings": "own",
    "PUT /v1/users/me/settings": "own; the agent's language only by an admin",
    "GET /v1/users/{user_id}/api-keys": "own",
    "PUT /v1/users/{user_id}/password": "own, with the present one",
    "DELETE /v1/users/{user_id}/oauth-links/{provider}/{external_id}": "own",
    "POST /v1/users/request-permissions": "own",
    "GET /v1/wa/deferrals": "own",
    "GET /v1/wa/permissions": "own",
    "GET /v1/wa/rows/{attestation_id}": "a signed row; its id is the proof",
    "GET /v1/wa/status": "how many wait",
}

#: Asks for the role inside, not at the door, with a body that passes validation.
ADMIN_INSIDE: Dict[str, Any] = {
    "PUT /v1/config/{key:path}": {"value": 1},
    "GET /v1/connectors": None,
    "POST /v1/connectors/sql": {"connector_type": "sql", "config": {}},
    "POST /v1/connectors/{connector_id}/test": None,
    "PATCH /v1/connectors/{connector_id}": {"enabled": True},
    "DELETE /v1/connectors/{connector_id}": None,
    "GET /v1/dsar": None,
    "PUT /v1/dsar/{ticket_id}/status": None,
    "PUT /v1/my-data/accord-settings": {"trace_level": "generic"},
    "GET /v1/users": None,
    "POST /v1/users": {"username": "x", "password": "a-long-password-1", "api_role": "SYSTEM_ADMIN"},
    "GET /v1/users/permission-requests": None,
    "GET /v1/users/{user_id}": None,
    "PUT /v1/users/{user_id}": {"api_role": "SYSTEM_ADMIN"},
    "DELETE /v1/users/{user_id}": None,
    "POST /v1/users/{user_id}/oauth-links": {"provider": "google", "external_id": "1"},
    "PUT /v1/users/{user_id}/permissions": {"permissions": ["users.write"]},
}

#: The first run, when nobody has a session yet. Afterwards these refuse everybody.
FIRST_RUN_ONLY = "require_setup_mode"

#: Handed to the node unchanged, which decides for itself.
TO_THE_NODE = {"/v1/auth/{path:path}", "/v1/{path:path}"}


def _routes(routes: List[Any], prefix: str = "") -> Iterator[Tuple[str, APIRoute]]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
            continue
        inner = getattr(route, "original_router", None)  # FastAPI keeps an included router whole
        if inner is not None:
            yield from _routes(inner.routes, prefix + (getattr(route.include_context, "prefix", "") or ""))


def _asks(dependant: Any) -> Set[str]:
    found: Set[str] = set()
    for dependency in dependant.dependencies:
        found.add(getattr(dependency.call, "__name__", ""))
        found |= _asks(dependency)
    return found


def _whole_api() -> FastAPI:
    """The API with the routes that only an adapter brings (`external_data_sql`, off until somebody turns it on)."""
    from ciris_adapters.external_data_sql import connector_routes, data_request_routes
    from ciris_engine.logic.adapters.api.adapter_routes import serve
    from ciris_engine.logic.adapters.api.app import create_app

    app = create_app()
    serve(SimpleNamespace(adapters=[SimpleNamespace(app=app)]), connector_routes.router, data_request_routes.router)
    return app


@pytest.fixture(scope="module")
def calls() -> Dict[str, APIRoute]:
    found = {
        f"{method} {path}": route
        for path, route in _routes(_whole_api().routes)
        if path not in TO_THE_NODE
        for method in route.methods or ()
    }
    assert len(found) > 200, f"only {len(found)} routes found: the walk no longer sees the included routers"
    return found


def test_every_route_asks_who_is_calling_or_says_why_not(calls: Dict[str, APIRoute]) -> None:
    unguarded = {call for call, route in calls.items() if not _asks(route.dependant) & GUARDS}
    assert unguarded - set(OPEN) == set(), "these answer anybody: give them a guard, or a reason in OPEN"


def test_the_list_names_only_routes_there_are_and_that_are_open(calls: Dict[str, APIRoute]) -> None:
    stale = {call for call in OPEN if call not in calls or _asks(calls[call].dependant) & GUARDS}
    assert stale == set(), "take these out of OPEN: they are gone, or ask who is calling now"


def _least_role(dependant: Any) -> Optional[UserRole]:
    """The role a route asks for at the door, None when it asks for a session only."""
    found: List[UserRole] = []
    for dependency in dependant.dependencies:
        names = getattr(getattr(dependency.call, "__code__", None), "co_freevars", ())
        for name, cell in zip(names, getattr(dependency.call, "__closure__", None) or ()):
            if name == "minimum_role":
                found.append(cell.cell_contents)
        if (role := _least_role(dependency)) is not None:
            found.append(role)
    return max(found, key=lambda role: role.level, default=None)


def _lets_an_observer_in(route: APIRoute) -> bool:
    asks = _asks(route.dependant)
    if FIRST_RUN_ONLY in asks or {"_require_setup_or_admin", "require_setup_or_admin"} & asks:
        return False
    role = _least_role(route.dependant)
    return role is None or UserRole.OBSERVER.has_permission(role)


def test_what_an_observer_may_call_stands_here_with_a_reason(calls: Dict[str, APIRoute]) -> None:
    let_in = {call for call, route in calls.items() if call not in OPEN and _lets_an_observer_in(route)}
    assert (
        let_in - set(SIGNED_IN) - set(ADMIN_INSIDE) == set()
    ), "anybody signed in can call these: ask for an admin at the door, or say in SIGNED_IN why not"
    stale = (set(SIGNED_IN) | set(ADMIN_INSIDE)) - let_in
    assert stale == set(), "take these out: they are gone, or an admin's at the door now"
    assert len(let_in) < 125, "the walk no longer sees the roles"


@pytest.mark.parametrize("call", sorted(ADMIN_INSIDE))
def test_what_asks_inside_refuses_an_observer(call: str) -> None:
    from fastapi.testclient import TestClient

    from ciris_engine.logic.adapters.api import auth
    from ciris_engine.logic.adapters.api.dependencies.auth import get_auth_context, get_auth_service
    from ciris_engine.logic.adapters.api.models import TokenData
    from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService
    from ciris_engine.schemas.api.auth import ROLE_PERMISSIONS, AuthContext

    somebody = "wa-2026-01-01-ANA001"
    app = _whole_api()
    app.state.config_service = AsyncMock()
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        user_id=somebody,
        role=UserRole.OBSERVER,
        permissions=set(ROLE_PERMISSIONS[UserRole.OBSERVER]),
        authenticated_at=datetime.now(timezone.utc),
    )
    users = Mock()
    users.get_permissions_for_role = lambda role: APIAuthService.get_permissions_for_role(users, role)
    users.get_user.return_value = SimpleNamespace(
        wa_id=somebody, api_role=APIRole.OBSERVER, wa_role=None, custom_permissions=None
    )
    app.dependency_overrides[get_auth_service] = lambda: users
    app.dependency_overrides[auth.get_current_user] = lambda: TokenData(
        username="Ana", user_id=somebody, role="OBSERVER"
    )
    method, path = call.split(" ", 1)
    path = re.sub(r"\{[^}]+\}", "wa-2026-01-01-BEN001", path)
    extra = {"params": {"new_status": "completed"}} if path.endswith("/status") else {}
    answer = TestClient(app, raise_server_exceptions=False).request(method, path, json=ADMIN_INSIDE[call], **extra)
    assert answer.status_code == 403, (answer.status_code, answer.text[:200])
