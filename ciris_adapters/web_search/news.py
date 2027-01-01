"""The latest headlines, from public broadcasters, in the person's own language.

Two voices where there are two. They are read as a feed reader reads them: unchanged, with the name of who says it and
the link to the whole story.
"""

import asyncio
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel

from ciris_engine.logic.utils.open_services import NotAnswered, ask, credit_of
from ciris_engine.logic.utils.places import plain

logger = logging.getLogger(__name__)

_BBC = {
    "am": "amharic", "ar": "arabic", "bn": "bengali", "en": "news/world", "es": "mundo", "fa": "persian", "fr": "afrique",
    "ha": "hausa", "hi": "hindi", "id": "indonesia", "ja": "japanese", "ko": "korean", "mr": "marathi", "my": "burmese",
    "pa": "punjabi", "pt": "portuguese", "ru": "russian", "sw": "swahili", "ta": "tamil", "te": "telugu", "th": "thai",
    "tr": "turkce", "uk": "ukrainian", "ur": "urdu", "vi": "vietnamese", "yo": "yoruba", "zh": "zhongwen/simp",
}  # fmt: skip
_DW = {
    "ar": "ar", "bn": "ben", "de": "de", "en": "en", "es": "sp", "fa": "per", "id": "ind", "ru": "ru", "sw": "kis",
    "tr": "tur", "uk": "ukr", "ur": "urd", "zh": "chi",
}  # fmt: skip
_DC_DATE = "{http://purl.org/dc/elements/1.1/}date"


class Headline(BaseModel):
    title: str
    text: str = ""
    url: str
    time: str = ""
    says: str


def feeds(language: str) -> List[Tuple[str, str]]:
    """Who has news in that language: a service and where it keeps them."""
    found = []
    if language == "de":
        found.append(("tagesschau", "/index~rss2.xml"))
    if language == "it":
        found.append(("ansa", "/sito/ansait_rss.xml"))
    if language in _BBC:
        found.append(("bbc_news", f"/{_BBC[language]}/rss.xml"))
    if language in _DW:
        found.append(("dw", f"/xml/rss-{_DW[language]}-all"))
    return found


def _words(text: Optional[str], most: int) -> str:
    bare = " ".join(unescape(re.sub(r"<[^>]+>", " ", text or "")).split())
    return bare if len(bare) <= most else bare[: most - 1].rsplit(" ", 1)[0] + "…"


def _when(text: Optional[str]) -> Optional[datetime]:
    for read in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            when = read((text or "").replace("Z", "+00:00") if read is not parsedate_to_datetime else text or "")
            return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, IndexError):
            continue
    return None


async def _of(service: str, path: str) -> List[Tuple[datetime, Headline]]:
    answer = await ask(service, path, accept="application/rss+xml, application/xml")
    found = []
    for item in answer.xml().iter("item"):
        title, link = _words(item.findtext("title"), 220), (item.findtext("link") or "").strip()
        if not title or not link.startswith("https://"):
            continue
        when = _when(item.findtext("pubDate") or item.findtext(_DC_DATE))
        found.append(
            (
                when or datetime.min.replace(tzinfo=timezone.utc),
                Headline(
                    title=title,
                    text=_words(item.findtext("description"), 280),
                    url=link,
                    time=f"{when.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC" if when else "",
                    says=credit_of(service),
                ),
            )
        )
    return found


async def _voices(asked: List[Tuple[str, str]]) -> Tuple[List[List[Headline]], List[str]]:
    """Each feed's headlines, the newest first, and who gave no answer."""
    said = await asyncio.gather(*(_of(service, path) for service, path in asked), return_exceptions=True)
    refusals: List[str] = []
    voices: List[List[Headline]] = []
    for (service, _), result in zip(asked, said):
        if isinstance(result, BaseException):
            if not isinstance(result, (NotAnswered, ValueError, SyntaxError)):
                raise result
            refusals.append(str(result) if isinstance(result, NotAnswered) else f"{credit_of(service)} can't be read")
            continue
        voices.append([h for _, h in sorted(result, key=lambda pair: pair[0], reverse=True)])
    return voices, refusals


async def headlines(language: str, about: str = "", most: int = 12) -> Tuple[List[Headline], List[str]]:
    """The latest ones, those of each voice in turn, and who gave no answer.

    ``about``: only those in which one of these words stands.
    """
    voices, refusals = await _voices(feeds(language))
    wanted = [word for word in re.split(r"\W+", plain(about)) if len(word) > 2]
    if wanted:
        voices = [[h for h in voice if any(w in plain(f"{h.title} {h.text}") for w in wanted)] for voice in voices]
    in_turn: Dict[str, Headline] = {}
    for i in range(max(map(len, voices), default=0)):
        for voice in voices:
            if i < len(voice):
                in_turn.setdefault(voice[i].url, voice[i])
    return list(in_turn.values())[:most], refusals


__all__ = ["Headline", "feeds", "headlines"]
