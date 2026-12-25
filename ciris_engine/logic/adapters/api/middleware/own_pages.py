"""Which web pages may speak to this agent: its own, those of this device, and those somebody named.

A page open in a browser on a person's computer reaches 127.0.0.1 too, whatever address it came from. The agent gives
this device more than it gives the network: the first run asks for no session, and what it hands on to the node counts
there as this machine's own. That is meant for programs on the device, not for whatever page somebody has open.

A page gets here in three ways:

1. It asks http://127.0.0.1:8080 directly. The browser says in `Origin` where the page is from. Without leave (CORS) it
   lets the page read no answer, and send only what an HTML form could, but that it does send.
2. The same, by way of the node, which hands the request on with the page's `Origin` and says so.
3. The page has a name of its own that begins to point at 127.0.0.1 while it is open. Then the browser takes the agent
   for the page's own server and lets it send and read everything. The name is still in `Host`; by way of the node, which
   puts its own `Host` in, it is only in `Origin`, and the browser calls the page the node's own ("same-origin").

Not installed behind CIRIS Manager, where the web interface may have another name than the API (config.cors_origins).
"""

import json
from ipaddress import ip_address
from typing import Any, Callable, List, Optional, Sequence
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

REASON_ID = "api.page_from_elsewhere"
MESSAGE = (
    "This agent speaks to web pages of its own device only. If people are to reach it at another address, name that "
    'address in CIRIS_API_CORS_ORIGINS, a JSON list: ["https://agent.example"]'
)

#: The content types a browser sends for any page without asking the server first.
_FORM_TYPES = {"", "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"}


def _hostname(address: Optional[str]) -> Optional[str]:
    """The host in `host:port` or `scheme://host:port`, or None when there is none."""
    if not address:
        return None
    try:
        return urlsplit(address if "://" in address else f"//{address}").hostname
    except ValueError:
        return None


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _is_a_number(host: str) -> bool:
    """An address in numbers. No page can take one for itself: whoever asks there has been given it by us."""
    try:
        ip_address(host)
        return True
    except ValueError:
        return False


def _is_at_home(host: str) -> bool:
    """A number, or a name that only a network at home gives out: no page on the internet has one of those."""
    return _is_a_number(host) or "." not in host or host.endswith(".local")


def listens_on_this_device_only(host: str) -> bool:
    return _is_loopback(host)


class OwnPagesOnly:
    """Refuses, before any route or proxy, what only a web page from elsewhere sends."""

    def __init__(
        self, app: ASGIApp, origins: Sequence[str], this_device_only: bool, first_run: Callable[[], bool]
    ) -> None:
        self.app = app
        self.first_run = first_run
        self.origins = {origin.rstrip("/").lower() for origin in origins}
        self.names = {name for name in map(_hostname, self.origins) if name}
        self.this_device_only = this_device_only

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or self.welcome(scope):
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            await self._refuse(send)

    def welcome(self, scope: Scope) -> bool:
        headers = Headers(scope=scope)
        asked_at = headers.get("host")
        name = _hostname(asked_at)
        if self.this_device_only and name and not (_is_loopback(name) or _is_a_number(name) or name in self.names):
            return False  # a name that isn't ours points at this device
        origin = headers.get("origin")
        if origin is None or origin.lower() in self.origins:
            return True
        page = _hostname(origin)
        if page is not None and (_is_loopback(page) or origin.split("://", 1)[-1].lower() == (asked_at or "").lower()):
            return True
        at_home = page is not None and _is_at_home(page)
        by_the_node = headers.get("x-ciris-forwarded-by") is not None
        if self.this_device_only and page is not None and not at_home and self.first_run():
            return False  # the third way, with a `Host` put in on the way here; and no session is asked for yet
        if headers.get("sec-fetch-site") == "same-origin" and (at_home or not by_the_node):
            return True  # the browser's own word, behind a proxy that has changed `Host`
        if self.this_device_only and not by_the_node:
            return False
        return not self._sent_without_asking(scope, headers)

    @staticmethod
    def _sent_without_asking(scope: Scope, headers: Headers) -> bool:
        """What a browser sends for any page. For everything else it asks first, and is told no.

        Home Assistant puts its own headers on what it hands on, which no page can. A sign-in provider comes back with
        a form, and the state it brings is checked.
        """
        if scope.get("method") != "POST" or headers.get("authorization") or headers.get("x-ingress-path"):
            return False
        if str(scope.get("path", "")).rstrip("/").endswith("/callback"):
            return False
        return headers.get("content-type", "").split(";", 1)[0].strip().lower() in _FORM_TYPES

    @staticmethod
    async def _refuse(send: Send) -> None:
        body = json.dumps({"detail": {"reason_id": REASON_ID, "message": MESSAGE}}).encode()
        sent: List[Any] = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        await send({"type": "http.response.start", "status": 403, "headers": sent})
        await send({"type": "http.response.body", "body": body})
