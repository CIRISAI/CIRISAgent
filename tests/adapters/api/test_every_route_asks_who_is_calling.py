"""Every route of the agent's API asks who is calling, or stands here with the reason why it does not.

`POST /v1/setup/location` wrote the settings file for anybody from 2.4.3 to 3.1.2, and no test could have said so: each
route is tested for what it does with a session. This one walks all of them.
"""

from typing import Any, Dict, Iterator, List, Set, Tuple

import pytest
from fastapi.routing import APIRoute

#: What refuses a call without a session. The `setup` ones let the first run in, when nobody has a session yet.
GUARDS = {
    "get_auth_context",
    "get_current_user",
    "require_setup_mode",
    "_require_setup_or_auth",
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


@pytest.fixture(scope="module")
def calls() -> Dict[str, APIRoute]:
    from ciris_engine.logic.adapters.api.app import create_app

    found = {
        f"{method} {path}": route
        for path, route in _routes(create_app().routes)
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
