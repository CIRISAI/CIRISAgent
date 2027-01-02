"""Searching the web without a key, an account or anybody who writes down who asked.

Somebody who runs a search engine of their own, SearXNG or a YaCy peer, names it in ``open_services.json``; it is asked
first then. Everybody else gets Mwmbl, an open, non-profit engine with an index of its own, and always the encyclopedia
in the person's language beside it.
"""

import asyncio
import html
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.open_services import NotAnswered, Params, address_of, ask, credit_of

logger = logging.getLogger(__name__)

_HTTPS = "https://"


class Found(BaseModel):
    title: str
    url: str
    text: str = ""


class Search(BaseModel):
    results: List[Found] = Field(default_factory=list)
    encyclopedia: List[Found] = Field(default_factory=list)
    credits: List[str] = Field(default_factory=list)
    refusals: List[str] = Field(default_factory=list, description="Who gave no answer, and why")
    answered: List[str] = Field(default_factory=list, description="Who did, though perhaps with nothing found")


class Told(BaseModel):
    """What the assistant is told of a search, in this order, whoever asked: this program or the node."""

    searched_for: str
    results: List[Found] = Field(default_factory=list)
    encyclopedia: List[Found] = Field(default_factory=list)
    result: str = ""
    left_out: List[str] = Field(default_factory=list)
    note: str
    source: str
    observations: List[str] = Field(default_factory=list, description="The rows the node signed for what it was told")


def _short(text: Any, most: int) -> str:
    words = " ".join(str(text or "").split())
    return words if len(words) <= most else words[: most - 1].rsplit(" ", 1)[0] + "…"


def _found(title: Any, url: Any, text: Any) -> Optional[Found]:
    address = str(url or "")
    if not address.startswith(("http://", _HTTPS)):
        return None
    return Found(title=_short(title, 160) or address, url=address, text=_short(text, 320))


def _one_each(found: List[Optional[Found]], most: int) -> List[Found]:
    """Each page once: engines list it with and without "www", with http and with https."""
    kept: Dict[str, Found] = {}
    for entry in found:
        if entry is None:
            continue
        parts = urlsplit(entry.url)
        same = re.sub(r"^(www|m)\.", "", parts.netloc.lower()) + parts.path.rstrip("/") + "?" + parts.query
        before = kept.get(same)
        if before is None:
            kept[same] = entry
        elif entry.url.startswith(_HTTPS) and not before.url.startswith(_HTTPS):
            before.url = entry.url
    return list(kept.values())[:most]


async def _searxng(query: str, language: str) -> List[Optional[Found]]:
    answer = await ask("searxng", "/search", {"q": query, "format": "json", "language": language})
    return [_found(r.get("title"), r.get("url"), r.get("content")) for r in _list(answer.json_object().get("results"))]


async def _yacy(query: str, language: str) -> List[Optional[Found]]:
    question: Params = {"query": query, "resource": "global", "maximumRecords": 10, "lr": f"lang_{language}"}
    answer = await ask("yacy", "/yacysearch.json", question, timeout=25)
    channels = _list(answer.json_object().get("channels"))
    items = _list(channels[0].get("items")) if channels else []
    # Its addresses are written as for XML, in JSON as well: "?a=1&amp;b=2" is another page.
    links = [html.unescape(str(i.get("link") or "")) for i in items]
    texts = [re.sub(r"<[^>]+>", "", str(i.get("description") or "")) for i in items]
    return [_found(i.get("title"), link, text) for i, link, text in zip(items, links, texts)]


async def _mwmbl(query: str, language: str) -> List[Optional[Found]]:
    answer = await ask("mwmbl", "/api/v2/search/", {"q": query})
    return [_found(r.get("title"), r.get("url"), r.get("content")) for r in _list(answer.json_object().get("results"))]


def _list(value: Any) -> List[Dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


_ENGINES = {"searxng": _searxng, "yacy": _yacy, "mwmbl": _mwmbl}


def engines() -> List[str]:
    """Those that can be asked, the person's own first."""
    return [name for name in _ENGINES if address_of(name)]


async def encyclopedia(query: str, language: str, most: int = 3) -> List[Found]:
    """The articles that fit best, each with its first sentences."""
    question: Params = {
        "action": "query", "format": "json", "formatversion": 2, "generator": "search", "gsrsearch": query,
        "gsrlimit": most, "prop": "extracts|info", "exintro": 1, "explaintext": 1, "exlimit": most, "exsentences": 3,
        "inprop": "url",
    }  # fmt: skip
    answer = await ask("wikipedia", "/w/api.php", question, language=language)
    pages = _list((answer.json_object().get("query") or {}).get("pages"))  # type: ignore[union-attr]
    pages.sort(key=lambda page: page.get("index", 99))
    found = [_found(page.get("title"), page.get("fullurl"), page.get("extract")) for page in pages]
    return [entry.model_copy(update={"text": _short(entry.text, 500)}) for entry in found if entry is not None]


async def article(title: str, language: str) -> Optional[str]:
    """A whole article of the encyclopedia as plain text."""
    question: Params = {
        "action": "query", "format": "json", "formatversion": 2, "prop": "extracts", "explaintext": 1, "redirects": 1,
        "titles": title,
    }  # fmt: skip
    answer = await ask("wikipedia", "/w/api.php", question, language=language)
    pages = _list((answer.json_object().get("query") or {}).get("pages"))  # type: ignore[union-attr]
    return str(pages[0].get("extract") or "") or None if pages else None


async def _the_web(found: Search, query: str, language: str, most: int) -> None:
    """The first engine that finds something; those before it are named as asked, or as refusing."""
    for name in engines():
        try:
            found.results = _one_each(await _ENGINES[name](query, language), most)
        except (NotAnswered, KeyError, ValueError, TypeError, AttributeError) as error:
            found.refusals.append(str(error) if isinstance(error, NotAnswered) else f"{name} can't be read")
            continue
        found.answered.append(name)
        if found.results:
            found.credits.append(credit_of(name))
            return


async def _the_encyclopedia(found: Search, query: str, language: str) -> None:
    try:
        found.encyclopedia = await encyclopedia(query, language)
        found.answered.append("wikipedia")
        if found.encyclopedia:
            found.credits.append(credit_of("wikipedia"))
    except (NotAnswered, KeyError, ValueError, TypeError, AttributeError) as error:
        found.refusals.append(str(error) if isinstance(error, NotAnswered) else "Wikipedia can't be read")


async def search(query: str, language: str, most: int = 8) -> Search:
    found = Search()
    await asyncio.gather(_the_web(found, query, language, most), _the_encyclopedia(found, query, language))
    listed = {entry.url for entry in found.encyclopedia}
    found.results = [entry for entry in found.results if entry.url not in listed]
    return found


__all__ = ["Found", "Search", "Told", "article", "encyclopedia", "engines", "search"]
