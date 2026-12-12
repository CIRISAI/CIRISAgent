"""Read CIRISClient's CSD/5 tag export, and resolve a card's tag to what the build under test draws.

The export is written by CIRISClient ``packaging/check_csd5.py --export`` (schema 2; its ``schema_doc`` member is the
authority). A scenario names a tag by its card and the card's own tag name; this module answers with the tag the
BUILD draws (``drawn_as``), so no scenario holds a tag as a string literal of its own.

The rules, from the export's schema_doc:

- drive by ``drawn_as``; a step whose ``drawn_as`` is null fails (the card derives the tag, the build does not draw it);
- a tag with a ``$`` template or a ``<key>`` slot is matched by ``pattern`` (regex, fullmatch), never by equality;
- a state root's value is compared only when the build carries the state ``token``; for ``text`` only presence is
  checked.

    from tools.qa_runner.csd5.export import Csd5Export
    export = Csd5Export.load(path, client_version="0.6.4")
    export.tag("CSD-010", "btn_interact_attach")            # -> the tag to click
    export.tag("CSD-091", "btn_chat_attachment_open.<message>", key="m1")
    export.seen("CSD-091", "btn_chat_attachment_open.<message>", ui_tags)   # -> the drawn tags that match
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from pydantic import BaseModel, ConfigDict, Field

#: The export schema this reader understands. Another value is refused: a reader that guesses reads the wrong member.
SUPPORTED_SCHEMA = 2

_SLOT = re.compile(r"(\$\{[^}]*\}|\$[A-Za-z_]\w*|<[a-z_0-9]+>)")


class Csd5ExportError(Exception):
    """The export cannot be used as given (schema, version, an unknown card or tag)."""


class TagNotDrawn(Csd5ExportError):
    """The card derives the tag and the build under test does not draw it: the step fails."""


class ExportedTag(BaseModel):
    """One tag a card derives (cards.<id>.tags.<tag>); only the members this reader uses."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    drawn: bool = Field(False, description="The card's own tag is in the build")
    drawn_as: Optional[str] = Field(None, description="The tag the build draws; null when it draws none")
    keyed: bool = Field(False, description="A per-key tag (.<member>)")
    key: Optional[str] = Field(None, description="The key's name, for a keyed tag")
    template: bool = Field(False, description="Has a $ template or <key> slot: match by pattern")
    pattern: Optional[str] = Field(None, description="Regex for fullmatch, for a template tag")
    option: Optional[str] = Field(None, description="For a Choice option: the option's key")
    cards: List[str] = Field(default_factory=list, description="The cards that claim the tag")


class ExportedStateRoot(BaseModel):
    """One StateBlock root (cards.<id>.state_roots.<root>)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    states: List[str] = Field(default_factory=list, description="The states the card gives the block")
    value: str = Field("text", description="token: compare the value; text: presence only")

    @property
    def compare_value(self) -> bool:
        return self.value == "token"


class ExportedCard(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    tags: Dict[str, ExportedTag] = Field(default_factory=dict)
    state_roots: Dict[str, ExportedStateRoot] = Field(default_factory=dict)


class ExportDocument(BaseModel):
    """The export file's top level; `failing` and `not_gated` are kept so a refusal can say why a card is absent."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    schema_version: int = Field(..., alias="schema")
    client_version: str
    registry_pin: str
    cards: Dict[str, ExportedCard] = Field(default_factory=dict)
    failing: Dict[str, object] = Field(default_factory=dict)
    not_gated: List[str] = Field(default_factory=list)
    drafts: List[str] = Field(default_factory=list)


class Csd5Export:
    """A loaded export. Every lookup either answers or raises with the card, the tag and the reason."""

    def __init__(self, document: ExportDocument, source: str = "<memory>") -> None:
        self.document = document
        self.source = source

    @classmethod
    def load(cls, path: Path | str, client_version: Optional[str] = None) -> "Csd5Export":
        """Read an export file. With ``client_version``, refuse an export cut from another client build."""
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Csd5ExportError(f"{path}: not a readable CSD/5 export ({exc})") from exc
        schema = raw.get("schema") if isinstance(raw, dict) else None
        if schema != SUPPORTED_SCHEMA:
            raise Csd5ExportError(f"{path}: export schema {schema!r}; this reader understands {SUPPORTED_SCHEMA}")
        if isinstance(raw.get("failing"), list):  # an export written without --allow-failing has none
            raw["failing"] = {}
        document = ExportDocument.model_validate(raw)
        if client_version is not None and document.client_version != client_version:
            raise Csd5ExportError(
                f"{path}: the export is for client {document.client_version}, the client under test is "
                f"{client_version}; tags from another build are not evidence about this one"
            )
        return cls(document, str(path))

    @property
    def client_version(self) -> str:
        return self.document.client_version

    def card(self, card_id: str) -> ExportedCard:
        card = self.document.cards.get(card_id)
        if card is not None:
            return card
        if card_id in self.document.not_gated:
            why = "is not gated yet (no derived tags are exported for it)"
        elif card_id in self.document.drafts:
            why = "is a draft"
        else:
            why = "is not in the export"
        raise Csd5ExportError(f"{card_id} {why} ({self.source}, client {self.client_version})")

    def entry(self, card_id: str, tag: str) -> ExportedTag:
        entry = self.card(card_id).tags.get(tag)
        if entry is None:
            raise Csd5ExportError(f"{card_id} derives no tag {tag!r} ({self.source}, client {self.client_version})")
        return entry

    def tag(self, card_id: str, tag: str, key: Optional[str] = None) -> str:
        """The tag to drive. For a template tag, ``key`` fills its slot and the result must match the pattern."""
        entry = self.entry(card_id, tag)
        if entry.drawn_as is None:
            raise TagNotDrawn(
                f"{card_id} {tag}: the card derives this tag and client {self.client_version} does not draw it"
            )
        if not entry.template and not entry.keyed:
            if key is not None:
                raise Csd5ExportError(f"{card_id} {tag}: not a keyed or template tag; it takes no key")
            return entry.drawn_as
        if key is None:
            raise Csd5ExportError(f"{card_id} {tag}: a keyed or template tag needs a key (or use seen() to find it)")
        filled, slots = _SLOT.subn(lambda _: key, entry.drawn_as)
        if slots != 1:
            raise Csd5ExportError(f"{card_id} {tag}: drawn as {entry.drawn_as!r}, which has {slots} slots, not one")
        if entry.pattern and not re.fullmatch(entry.pattern, filled):
            raise Csd5ExportError(f"{card_id} {tag}: {filled!r} does not match the tag's pattern {entry.pattern!r}")
        return filled

    def seen(self, card_id: str, tag: str, ui_tags: Iterable[str]) -> List[str]:
        """The tags on screen that are this card tag: equality for a plain tag, pattern fullmatch for a template."""
        entry = self.entry(card_id, tag)
        if entry.drawn_as is None:
            raise TagNotDrawn(
                f"{card_id} {tag}: the card derives this tag and client {self.client_version} does not draw it"
            )
        if entry.template or entry.keyed:
            pattern = entry.pattern if entry.drawn_as == tag and entry.pattern else _pattern_of(entry.drawn_as)
            return [t for t in ui_tags if re.fullmatch(pattern, t)]
        return [t for t in ui_tags if t == entry.drawn_as]

    def state_root(self, card_id: str, root: str) -> ExportedStateRoot:
        found = self.card(card_id).state_roots.get(root)
        if found is None:
            raise Csd5ExportError(f"{card_id} has no state root {root!r} ({self.source})")
        return found

    def state_holds(self, card_id: str, root: str, expected: str, present: bool, value: Optional[str]) -> bool:
        """Whether the state root shows ``expected``. ``present``/``value`` are what the UI tree gave for the root.

        ``expected`` must be a state the card gives the block. A ``token`` root is compared by value; a ``text``
        root carries localized text, so only its presence is evidence.
        """
        found = self.state_root(card_id, root)
        if expected not in found.states:
            raise Csd5ExportError(f"{card_id} {root}: {expected!r} is not one of its states {found.states}")
        if not present:
            return False
        return value == expected if found.compare_value else True


def _pattern_of(tag: str) -> str:
    """A fullmatch regex for a tag with `$` templates or `<key>` slots (the checker's tag_pattern)."""
    return "".join(".+" if i % 2 else re.escape(part) for i, part in enumerate(_SLOT.split(tag)))


__all__ = ["Csd5Export", "Csd5ExportError", "ExportedCard", "ExportedStateRoot", "ExportedTag", "TagNotDrawn"]
