"""What a person would read on a web page, as plain text.

Menus, footers, forms and scripts are left out, and what the page itself hides: words that no visitor sees are not for
the assistant either.
"""

import json
import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin

from pydantic import BaseModel, Field

_LEFT_OUT = frozenset(
    "script style noscript template svg canvas iframe object nav footer aside form button select dialog menu".split()
)
_NEVER_CLOSED = frozenset("area base br col embed hr img input link meta source track wbr".split())
#: Their end tag may be missing; the next of its kind closes them.
_CLOSED_BY_THE_NEXT = frozenset("p li dt dd tr td th option thead tbody tfoot".split())
_NEW_LINE = frozenset(
    "p div section article main header h1 h2 h3 h4 h5 h6 ul ol li dl dt dd table tr blockquote pre figure figcaption".split()
)
_HEADING = {f"h{n}": "#" * n + " " for n in range(1, 7)}
_HIDDEN = (
    re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I),
    re.compile(r"(?:font-size|opacity)\s*:\s*0(?![.\d])", re.I),
)


class Page(BaseModel):
    title: str = ""
    description: str = ""
    published: str = ""
    text: str = ""
    links: List[Tuple[str, str]] = Field(default_factory=list, description="Their words and where they lead")


class _Reader(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.everything: List[str] = []
        self.main: List[str] = []
        self.said: Dict[str, str] = {}
        self.links: List[Tuple[str, str]] = []
        self._out: Optional[str] = None  # the tag that is being left out, and how many of its kind are open
        self._depth = 0
        self._in_main = 0
        self._in_title = False
        self._link: Optional[Tuple[str, List[str]]] = None
        self._exactly = 0

    # --- What is left out

    def _starts_leaving_out(self, tag: str, attributes: Dict[str, Optional[str]]) -> bool:
        if tag in _NEVER_CLOSED:
            return False
        hidden = "hidden" in attributes or (attributes.get("aria-hidden") or "").lower() == "true"
        style = attributes.get("style") or ""
        return tag in _LEFT_OUT or hidden or any(way.search(style) for way in _HIDDEN)

    def _still_left_out(self, tag: str) -> bool:
        """Inside something that is left out. Not any more when the next of its kind closes it."""
        if self._out is None:
            return False
        if tag != self._out:
            return True
        if tag not in _CLOSED_BY_THE_NEXT:
            self._depth += 1
            return True
        self._out = None
        return False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attributes = dict(attrs)
        if self._still_left_out(tag):
            return
        if self._starts_leaving_out(tag, attributes):
            self._out, self._depth = tag, 1
            return
        self._opens(tag, attributes)
        if tag in _NEW_LINE:
            self._add("\n" + _HEADING.get(tag, "- " if tag == "li" else ""))
        elif tag in ("td", "th"):
            self._add(" | ")

    def _opens(self, tag: str, attributes: Dict[str, Optional[str]]) -> None:
        """What a tag that is read begins."""
        if tag == "meta":
            self._meta(attributes)
        elif tag == "title":
            self._in_title = True
        elif tag in ("main", "article"):
            self._in_main += 1
        elif tag == "br":
            self._add("\n")
        elif tag == "pre":
            self._exactly += 1
        elif tag == "time" and attributes.get("datetime"):
            self.said.setdefault("time", attributes["datetime"] or "")
        elif tag == "a" and attributes.get("href"):
            self._link = (urljoin(self.base, attributes["href"] or ""), [])

    def handle_endtag(self, tag: str) -> None:
        if self._out is not None:
            if tag == self._out:
                self._depth -= 1
                if self._depth <= 0:
                    self._out = None
            return
        if tag == "title":
            self._in_title = False
        elif tag in ("main", "article"):
            self._in_main = max(0, self._in_main - 1)
        elif tag == "pre":
            self._exactly = max(0, self._exactly - 1)
        elif tag == "a" and self._link is not None:
            words = " ".join("".join(self._link[1]).split())
            if len(words) > 2 and self._link[0].startswith(("http://", "https://")):
                self.links.append((words[:120], self._link[0]))
            self._link = None
        if tag in _NEW_LINE:
            self._add("\n")

    def handle_data(self, data: str) -> None:
        if self._out is not None:
            return
        if self._in_title:
            self.said["title"] = self.said.get("title", "") + data
            return
        if self._link is not None:
            self._link[1].append(data)
        self._add(data if self._exactly else re.sub(r"\s+", " ", data))

    def _add(self, text: str) -> None:
        self.everything.append(text)
        if self._in_main:
            self.main.append(text)

    def _meta(self, attributes: Dict[str, Optional[str]]) -> None:
        name = (attributes.get("property") or attributes.get("name") or "").lower()
        if name and attributes.get("content"):
            self.said.setdefault(name, attributes["content"] or "")


def _tidy(parts: List[str]) -> str:
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in "".join(parts).split("\n")]
    kept: List[str] = []
    for line in lines:
        bare = line.strip("-|# ")
        if bare:
            kept.append(line.strip("| ") if line.startswith("|") else line)
        elif kept and kept[-1] != "":
            kept.append("")
    return "\n".join(kept).strip()


def charset_of(body: bytes, said: str) -> str:
    """What the site says, else what the page says, else what nearly all use."""
    if not said:
        match = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
        said = match.group(1).decode("ascii", "replace") if match else "utf-8"
    try:
        "".encode(said)
        return said
    except LookupError:
        return "utf-8"


def read_page(body: bytes, charset: str, address: str) -> Page:
    """The words of a page. Its ``main`` part when it has one with something in it, else all of it."""
    reader = _Reader(address)
    reader.feed(body.decode(charset_of(body, charset), "replace"))
    reader.close()
    everything, main = _tidy(reader.everything), _tidy(reader.main)
    said = reader.said
    return Page(
        title=" ".join((said.get("og:title") or said.get("title") or "").split())[:300],
        description=" ".join((said.get("og:description") or said.get("description") or "").split())[:500],
        published=(said.get("article:published_time") or said.get("date") or said.get("time") or "")[:40],
        text=main if len(main) >= min(400, len(everything) // 4) else everything,
        links=list(dict.fromkeys(reader.links)),
    )


def read_plain(body: bytes, charset: str, kind: str) -> str:
    text = body.decode(charset_of(b"", charset), "replace")
    if kind.endswith("json"):
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, indent=1)
        except ValueError:
            return text
    return text


__all__ = ["Page", "charset_of", "read_page", "read_plain"]
