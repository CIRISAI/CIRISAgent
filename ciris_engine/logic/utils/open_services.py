"""Free and open services on the internet: where they are, and one polite way to ask them.

None of them needs a key or an account. Volunteers and public bodies run them for everybody, so whoever asks keeps to
what they ask in return: say which program it is (and never who the person is), ask no more often than they can bear,
keep an answer for as long as it is good, name the source, and stop when told to.

An address can be changed without an update of CIRIS, which some of them require and which lets a service of our own
take over later. ``open_services.json`` in the home, or ``CIRIS_OPEN_SERVICES`` with the same content, names the ones that
differ; an empty address switches a service off::

    {"photon": "https://places.example.org", "osrm": ""}

What could not be asked is said as such (``NotAnswered``). "There is no warning" and "nobody could tell me" are two
different answers, and a tool must never give the first one for the second.
"""

import asyncio
import contextlib
import email.utils
import ipaddress
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple, Union
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.constants import CIRIS_VERSION
from ciris_engine.logic.utils.tls_context import shared_ssl_context
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

Params = Mapping[str, Union[str, int, float]]

#: No answer of theirs is bigger than this.
_MOST_BYTES = 6_000_000
_MOST_KEPT = 400

#: After a refusal nobody asks again for this long, unless the service names a time.
_AFTER_REFUSAL = 900.0
_AFTER_FAILURE = 60.0


class OpenService(BaseModel):
    """A service, and what it asks of those who use it."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(..., description="How it is called in open_services.json")
    title: str = Field(..., description="Who runs it, for the person")
    address: str = Field("", description="Where it is; empty for one that a person has to run themselves")
    credit: str = Field(..., description="What has to stand beside its data")
    pause: float = Field(0.0, description="Seconds between two questions of this agent's")
    keep: float = Field(60.0, description="An answer is good for at least this many seconds")
    terms: str = Field("", description="Where its conditions are")


_OSM = "© OpenStreetMap contributors, ODbL (openstreetmap.org/copyright)"

SERVICES: Dict[str, OpenService] = {
    s.name: s
    for s in (
        OpenService(
            name="met_norway",
            title="MET Norway",
            address="https://api.met.no/weatherapi",
            credit="Weather data from MET Norway, CC BY 4.0",
            keep=1800,
            terms="https://api.met.no/doc/TermsOfService",
        ),
        OpenService(
            name="open_meteo",
            title="Open-Meteo",
            address="https://api.open-meteo.com/v1",
            credit="Weather data by Open-Meteo.com, CC BY 4.0",
            keep=900,
            terms="https://open-meteo.com/en/terms",  # not for commercial use
        ),
        OpenService(
            name="wmo_warnings",
            title="the World Meteorological Organization's Severe Weather Information Centre",
            address="https://severeweather.wmo.int",
            credit="Official warnings of the national weather services, collected by the WMO (severeweather.wmo.int)",
            keep=600,
            terms="https://severeweather.wmo.int/note.html",
        ),
        OpenService(
            name="nws",
            title="the US National Weather Service",
            address="https://api.weather.gov",
            credit="Warnings of the US National Weather Service",
            keep=300,
            terms="https://www.weather.gov/documentation/services-web-api",
        ),
        OpenService(
            name="photon",
            title="Photon (komoot)",
            address="https://photon.komoot.io",
            credit=_OSM,
            pause=0.5,
            keep=86400,
            terms="https://photon.komoot.io",
        ),
        OpenService(
            name="nominatim",
            title="Nominatim (OpenStreetMap Foundation)",
            address="https://nominatim.openstreetmap.org",
            credit=_OSM,
            pause=1.1,
            keep=86400,
            terms="https://operations.osmfoundation.org/policies/nominatim/",
        ),
        OpenService(
            name="valhalla",
            title="Valhalla (FOSSGIS)",
            address="https://valhalla1.openstreetmap.de",
            credit=_OSM,
            pause=2.0,
            keep=3600,
            terms="https://www.fossgis.de/arbeitsgruppen/osm-server/nutzungsbedingungen/",
        ),
        OpenService(
            name="osrm",
            title="OSRM (FOSSGIS)",
            address="https://routing.openstreetmap.de",
            credit=_OSM,
            pause=2.0,
            keep=3600,
            terms="https://www.fossgis.de/arbeitsgruppen/osm-server/nutzungsbedingungen/",
        ),
        OpenService(
            name="transitous",
            title="Transitous",
            address="https://api.transitous.org",
            credit="Timetables: transitous.org/sources",
            pause=2.0,
            keep=60,
            terms="https://transitous.org/api/",
        ),
        OpenService(
            name="mwmbl",
            title="Mwmbl, an open, non-profit search engine",
            address="https://api.mwmbl.org",
            credit="Search by mwmbl.org",
            pause=1.1,
            keep=3600,
            terms="https://developer.mwmbl.org",  # 1,000 questions a month for each connection
        ),
        OpenService(
            name="wikipedia",
            title="Wikipedia",
            address="https://{language}.wikipedia.org",
            credit="Text from Wikipedia, CC BY-SA 4.0",
            pause=0.2,
            keep=3600,
            terms="https://www.mediawiki.org/wiki/Wikimedia_APIs/Access_policy",
        ),
        OpenService(
            name="bbc_news",
            title="BBC News",
            address="https://feeds.bbci.co.uk",
            credit="BBC News, bbc.com/news",
            keep=900,
            terms="https://www.bbc.co.uk/usingthebbc/terms-of-use/",  # its feeds: for people, unchanged and with credit
        ),
        OpenService(
            name="dw",
            title="Deutsche Welle",
            address="https://rss.dw.com",
            credit="Deutsche Welle, dw.com",
            keep=900,
            terms="https://corporate.dw.com/en/rss-feeds/a-68693346",
        ),
        OpenService(
            name="tagesschau",
            title="tagesschau",
            address="https://www.tagesschau.de",
            credit="tagesschau.de",
            keep=900,
            terms="https://www.tagesschau.de/infoservices/rssfeeds",
        ),
        OpenService(
            name="ansa",
            title="ANSA",
            address="https://www.ansa.it",
            credit="ANSA.it",
            keep=900,
            terms="https://www.ansa.it/sito/static/ansa_rss.html",
        ),
        OpenService(name="searxng", title="your own SearXNG", credit="Search by your own SearXNG", keep=300),
        OpenService(
            name="yacy", title="your own YaCy, peer to peer", credit="Search by the YaCy peer network", keep=300
        ),
        OpenService(
            name="ipfs",
            title="IPFS",
            address="https://ipfs-gateway.dclimate.net",
            credit="ECMWF forecast, CC BY 4.0, kept on IPFS by dClimate",
            keep=3600,
            terms="https://www.dclimate.net",
        ),
    )
}


class NotAnswered(Exception):
    """A service that gave no answer, and why, in words for a person."""

    def __init__(self, service: str, why: str) -> None:
        super().__init__(f"{SERVICES[service].title if service in SERVICES else service} {why}")
        self.service, self.why = service, why


class Answer(BaseModel):
    """What a service said, and when."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    body: bytes = Field(..., repr=False)
    kind: str = Field("", description="Its content type")
    asked_at: datetime = Field(..., description="When it was asked")
    good_until: float = Field(0.0, description="By the monotonic clock")
    last_modified: str = Field("")
    etag: str = Field("")
    old: bool = Field(False, description="The service did not answer now; this is what it said earlier")

    def xml(self) -> ET.Element:
        # Nothing asked for here needs a document type. Entities that blow up on reading are declared in one.
        start = self.body[:2000].upper()
        if b"<!DOCTYPE" in start or b"<!ENTITY" in self.body.upper():
            raise ValueError("an XML document with a document type")
        return ET.fromstring(self.body)  # noqa: S314

    def json_object(self) -> JSONDict:
        said = json.loads(self.body)
        if not isinstance(said, dict):
            raise ValueError("not an object")
        return said


class _Asker:
    """One for the process, so that the pauses and what is kept hold for all tools together."""

    def __init__(self) -> None:
        self.kept: "OrderedDict[str, Answer]" = OrderedDict()
        self.next_at: Dict[str, float] = {}
        self.not_before: Dict[str, Tuple[float, str]] = {}
        self.failures: Dict[str, int] = {}
        self.locks: Dict[str, Tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}

    def lock(self, service: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        held = self.locks.get(service)
        if held is None or held[0] is not loop:
            held = self.locks[service] = (loop, asyncio.Lock())
        return held[1]

    def keep(self, url: str, answer: Answer) -> None:
        self.kept[url] = answer
        self.kept.move_to_end(url)
        while len(self.kept) > _MOST_KEPT:
            self.kept.popitem(last=False)


_asker = _Asker()


def forget_answers() -> None:
    """Nothing is kept and no service rests: for tests, and when an address has changed."""
    global _asker
    _asker = _Asker()


def user_agent() -> str:
    """Which program asks, and where to find who makes it. Nobody is told who the person is."""
    return f"CIRIS/{CIRIS_VERSION.split('-')[0]} (+https://ciris.ai)"


def _changed_addresses() -> Dict[str, str]:
    said: Dict[str, str] = {}
    home = os.environ.get("CIRIS_HOME")
    sources = [Path(home).expanduser() / "open_services.json"] if home else []
    texts = []
    for path in sources:
        try:
            texts.append((str(path), path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.warning("%s could not be read: %s", path, type(error).__name__)
    if os.environ.get("CIRIS_OPEN_SERVICES"):
        texts.append(("CIRIS_OPEN_SERVICES", os.environ["CIRIS_OPEN_SERVICES"]))
    for where, text in texts:
        try:
            entries = json.loads(text)
            said.update({str(k): str(v).strip().rstrip("/") for k, v in entries.items()})
        except (ValueError, AttributeError):
            logger.warning("%s names no services: it has to be an object of names and addresses", where)
    return said


def _is_safe(address: str) -> bool:
    """Encrypted, or on this machine or in this network."""
    parts = urlsplit(address)
    if parts.scheme == "https" and parts.hostname:
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost" or parts.hostname.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_private
    except ValueError:
        return False


def address_of(service: str) -> str:
    """Where the service is now; empty when it is switched off or was never set up."""
    address = _changed_addresses().get(service, SERVICES[service].address)
    if address and not _is_safe(address.replace("{language}", "en")):
        logger.warning("The address of %s is neither encrypted nor in this network; it isn't used", service)
        return ""
    return address


def credit_of(service: str) -> str:
    return SERVICES[service].credit


def _good_for(headers: httpx.Headers, at_least: float) -> float:
    """How long an answer may be used: what the service says, and never less than it asks for."""
    said = 0.0
    expires = headers.get("expires")
    if expires:
        try:
            said = (email.utils.parsedate_to_datetime(expires) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            said = 0.0
    for part in headers.get("cache-control", "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "max-age" and value.isdigit():
            said = float(value)
    return max(said, at_least)


def _rest(headers: httpx.Headers, otherwise: float) -> float:
    said = headers.get("retry-after", "")
    return min(float(said), 86400.0) if said.isdigit() else otherwise


async def ask(
    service: str,
    path: str,
    params: Optional[Params] = None,
    *,
    language: str = "en",
    accept: str = "application/json",
    timeout: float = 15.0,  # NOSONAR - the time limit of the request itself, handed to the HTTP client
) -> Answer:
    """Ask a service, or hand out what it said before while that is good.

    Raises ``NotAnswered`` when there is nothing to hand out. When it doesn't answer now but did earlier today, that
    earlier answer comes, marked ``old``.
    """
    about = SERVICES[service]
    address = address_of(service)
    if not address:
        raise NotAnswered(service, "is not set up" if not about.address else "is switched off")
    url = str(httpx.URL(address.replace("{language}", language) + path, params=dict(params or {})))
    # One after the other only where a service asks for a pause.
    async with _asker.lock(service) if about.pause else contextlib.nullcontext():
        now = time.monotonic()
        before = _asker.kept.get(url)
        if before is not None and before.good_until > now:
            return before
        resting = _asker.not_before.get(service)
        if resting is not None and resting[0] > now:
            return _earlier(before, NotAnswered(service, resting[1]))
        wait = _asker.next_at.get(service, 0.0) - now
        if wait > 0:
            await _wait(wait)
        try:
            return await _fetch(about, url, before, accept, timeout)
        except NotAnswered as error:
            logger.info("open service %s: %s", service, error.why)
            return _earlier(before, error)
        finally:
            _asker.next_at[service] = time.monotonic() + about.pause


def _earlier(before: Optional[Answer], error: NotAnswered) -> Answer:
    if before is not None and (datetime.now(timezone.utc) - before.asked_at).total_seconds() < 6 * 3600:
        return before.model_copy(update={"old": True})
    raise error


async def _wait(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(verify=shared_ssl_context(), timeout=timeout, follow_redirects=True)


async def _fetch(
    about: OpenService,
    url: str,
    before: Optional[Answer],
    accept: str,
    timeout: float,  # NOSONAR - the time limit of the request itself, handed to the HTTP client
) -> Answer:
    headers = {"User-Agent": user_agent(), "Accept": accept}
    if before is not None and before.last_modified:
        headers["If-Modified-Since"] = before.last_modified
    if before is not None and before.etag:
        headers["If-None-Match"] = before.etag
    try:
        async with _client(timeout) as client, client.stream("GET", url, headers=headers) as response:
            if response.status_code == 304 and before is not None:
                body = before.body
            elif response.status_code != 200:
                raise _refused(about, response)
            else:
                body = await _read(about, response)
            said = response.headers
    except httpx.TimeoutException:
        raise _unreachable(about, "didn't answer in time") from None
    except httpx.HTTPError as error:
        # Its kind only: the text of some errors holds the whole question. And only here: it is no word for a person.
        logger.info("%s can't be reached: %s", about.title, type(error).__name__)
        raise _unreachable(about, "can't be reached") from None
    _asker.failures.pop(about.name, None)
    answer = Answer(
        body=body,
        kind=said.get("content-type", ""),
        asked_at=datetime.now(timezone.utc),
        good_until=time.monotonic() + _good_for(said, about.keep),
        last_modified=said.get("last-modified", ""),
        etag=said.get("etag", ""),
    )
    _asker.keep(url, answer)
    return answer


async def _read(about: OpenService, response: httpx.Response) -> bytes:
    body = bytearray()
    async for part in response.aiter_bytes():
        body += part
        if len(body) > _MOST_BYTES:
            raise NotAnswered(about.name, "sent more than can be read here")
    return bytes(body)


def _unreachable(about: OpenService, why: str) -> NotAnswered:
    """One lost connection is an accident. After the second in a row nobody waits for the third, for a minute."""
    failures = _asker.failures[about.name] = _asker.failures.get(about.name, 0) + 1
    if failures >= 2:
        _asker.not_before[about.name] = (time.monotonic() + _AFTER_FAILURE, why)
    return NotAnswered(about.name, why)


def _refused(about: OpenService, response: httpx.Response) -> NotAnswered:
    status = response.status_code
    if status in (403, 429):
        why = "takes no more questions from here for now"
        _asker.not_before[about.name] = (time.monotonic() + _rest(response.headers, _AFTER_REFUSAL), why)
    elif status >= 500:
        why = f"has a fault of its own ({status})"
        _asker.not_before[about.name] = (time.monotonic() + _rest(response.headers, _AFTER_FAILURE), why)
    else:
        why = f"didn't understand the question ({status})"
    return NotAnswered(about.name, why)


__all__ = [
    "Answer",
    "NotAnswered",
    "OpenService",
    "Params",
    "SERVICES",
    "address_of",
    "ask",
    "credit_of",
    "forget_answers",
    "user_agent",
]
