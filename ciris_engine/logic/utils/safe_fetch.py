"""Reading something from the internet whose address somebody else chose: a page, a picture, a document.

A link in a chat, in a search result or on another page may point anywhere, also at this device or at the router beside
it. So every address is looked at after its name is resolved and before anybody connects, each redirect again, and the
connection goes to the very address that was looked at: a name that says something else a moment later changes nothing.

What comes with a message is read before anybody has thought about the message, so nothing later can stop it (#941).

No cookie, no sign-in and nothing about the person goes along.
"""

import asyncio
import ipaddress
import logging
import socket
from typing import Dict, List, Mapping, Optional
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from multidict import CIMultiDict
from pydantic import BaseModel, Field

from ciris_engine.logic.utils.open_services import user_agent
from ciris_engine.logic.utils.tls_context import shared_ssl_context
from ciris_engine.schemas.types import JSONValue

logger = logging.getLogger(__name__)

_REDIRECTS = (301, 302, 303, 307, 308)
_MOST_REDIRECTS = 6
_IPV4_IN_IPV6 = ipaddress.ip_network("64:ff9b::/96")  # how a phone network without IPv4 reaches it


class NotFetched(Exception):
    """Why it could not be had, in words for a person."""


class _NotPublic(OSError):
    """A name that leads to this device or into its network."""


class Fetched(BaseModel):
    url: str = Field(..., description="Where it was found in the end")
    status: int = Field(200, description="What the site answered, as a number of HTTP")
    headers: Dict[str, str] = Field(default_factory=dict)
    kind: str = Field("", description="Content type without its parameters")
    charset: str = Field("")
    body: bytes = Field(..., repr=False)
    cut: bool = Field(False, description="There was more than is read here")

    @property
    def text(self) -> str:
        try:
            return self.body.decode(self.charset or "utf-8", "replace")
        except LookupError:  # a character set nobody knows
            return self.body.decode("utf-8", "replace")


def is_public(address: str) -> bool:
    """Whether an IP address is one of the open internet, not of this device, its network or its provider's."""
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in _IPV4_IN_IPV6:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not ip.is_multicast


class PublicOnly(AbstractResolver):
    """Resolves names, and refuses those that lead anywhere but the open internet."""

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_UNSPEC
    ) -> List[ResolveResult]:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM, family=family)
        if not all(is_public(str(entry[4][0])) for entry in found):
            raise _NotPublic("not an address of the open internet")
        return [
            ResolveResult(hostname=host, host=str(where[0]), port=int(where[1]), family=kind, proto=proto, flags=0)
            for kind, _, proto, _, where in found
        ]

    async def close(self) -> None:
        return None


def _checked(url: str) -> str:
    """The address, when a program may ask for it. One that is written as numbers never reaches the resolver."""
    try:
        parts = urlsplit(url.strip())
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise NotFetched("That isn't an address of a web page.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise NotFetched("That isn't an address of a web page: it has to begin with https:// or http://.")
    try:
        public = is_public(host)
    except ValueError:
        public = True  # a name; it is looked at when it is resolved
    if not public:
        raise NotFetched(_INSIDE)
    return url.strip()


_INSIDE = "That address lies on this device or in its own network, and pages are only read from the internet."


def _why(status: int) -> str:
    if status in (404, 410):
        return f"There is no such page any more ({status})."
    if status in (401, 402):
        return f"The page is only for people who have signed in or paid ({status})."
    if status in (403, 429, 451, 503):
        return f"The site doesn't give this page to programs ({status})."
    return f"The site answered with a fault ({status})."


async def fetch(
    url: str,
    *,
    accept: str = "*/*",
    language: str = "en",
    most_bytes: int = 3_000_000,
    timeout: float = 20.0,  # NOSONAR - the time limit of the request itself, handed to the HTTP client
) -> Fetched:
    """Read one page. Raises ``NotFetched`` with the reason, also when the site answered something else."""
    wanted = {"Accept": accept, "Accept-Language": f"{language}, en;q=0.6"}
    found = await ask("GET", url, headers=wanted, most_bytes=most_bytes, timeout=timeout)
    if found.status != 200:
        raise NotFetched(_why(found.status))
    return found


async def fetch_file(
    url: str,
    *,
    most_bytes: int,
    timeout: float = 20.0,  # NOSONAR - as above
) -> bytes:
    """A whole file, or ``NotFetched``: half a picture or half a document is of no use to anybody."""
    found = await fetch(url, most_bytes=most_bytes + 1, timeout=timeout)
    if found.cut:
        raise NotFetched(f"It is larger than {most_bytes} bytes, which is as much as is read here.")
    return found.body


async def ask(
    method: str,
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    json: JSONValue = None,
    text: Optional[str] = None,
    most_bytes: int = 3_000_000,
    timeout: float = 20.0,  # NOSONAR - as above
) -> Fetched:
    """Send one request and give back what the site answered, whatever it was. ``NotFetched`` when nobody answered."""
    sent = CIMultiDict({"User-Agent": user_agent()})
    sent.update(headers or {})
    connector = aiohttp.TCPConnector(resolver=PublicOnly(), ssl=shared_ssl_context(), use_dns_cache=False)
    limit = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(connector=connector, headers=sent, timeout=limit) as session:
            for _ in range(_MOST_REDIRECTS):
                url = _checked(url)
                async with session.request(method, url, json=json, data=text, allow_redirects=False) as response:
                    onward = response.headers.get("Location") if response.status in _REDIRECTS else None
                    if not onward:
                        return await _read(url, response, most_bytes)
                url = urljoin(url, onward)
                if _reads_on(method, response.status):
                    method, json, text = "GET", None, None
            raise NotFetched("The page only leads on to others, and never arrives.")
    except asyncio.TimeoutError:
        raise NotFetched("The site didn't answer in time.") from None
    except aiohttp.ClientConnectorError as error:
        # Not ClientConnectorDNSError: the aiohttp on the iPhone (3.10.5) doesn't have it yet.
        # And a wrong certificate has no `os_error` in any version, though it is one of these.
        cause = getattr(error, "os_error", None)
        if isinstance(cause, _NotPublic):
            raise NotFetched(_INSIDE) from None
        if isinstance(cause, socket.gaierror):
            raise NotFetched("There is no site of that name, or no network.") from None
        raise NotFetched(f"The site can't be reached ({type(error).__name__}).") from None
    except (aiohttp.ClientError, ValueError, OSError) as error:
        logger.info("a page could not be read: %s", type(error).__name__)
        raise NotFetched(f"The site can't be reached ({type(error).__name__}).") from None


def _reads_on(method: str, status: int) -> bool:
    """What was sent has arrived, and the address says where its answer is: so browsers understand it too."""
    return (status == 303 and method != "HEAD") or (status in (301, 302) and method == "POST")


async def _read(url: str, response: aiohttp.ClientResponse, most: int) -> Fetched:
    body = bytearray()
    async for part in response.content.iter_chunked(65536):
        body += part
        if len(body) >= most:
            break
    return Fetched(
        url=url,
        status=response.status,
        headers=dict(response.headers),
        kind=response.content_type.lower(),
        charset=response.charset or "",
        body=bytes(body[:most]),
        cut=len(body) >= most,
    )


__all__ = ["Fetched", "NotFetched", "PublicOnly", "ask", "fetch", "fetch_file", "is_public"]
