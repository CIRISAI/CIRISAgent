"""Keys people write into a chat: found, hidden from the model, and handed only to the tool that needs them.

A key belongs to the person who wrote it (CIRISAgent#940). The model sees a reference in its place,
``{SECRET:<uuid>:<description>}``, and passes that to a tool; the value is filled in when the tool runs, and only in a
task of that same person. The store finds and keeps the keys (``SecretsService``); this module holds what works on text
alone, so that a message which is only read again (the history) is not stored again.
"""

import re
from typing import Callable, Dict, List, Optional, Pattern, Tuple

from ciris_engine.schemas.secrets.core import SecretPattern, SecretsDetectionConfig
from ciris_engine.schemas.types import JSONDict, JSONValue

#: The store's list holds these under this prefix; whatever else is in it was put there by a person and stays.
BUILT_IN = "built_in:"

#: A reference as the store writes it, or without its description, as a model may shorten it.
REFERENCE = re.compile(r"\{SECRET:([0-9a-fA-F-]{36})(?::([^{}]*))?\}")

BUILT_IN_PATTERNS: List[SecretPattern] = SecretsDetectionConfig().patterns
_COMPILED: List[Tuple[SecretPattern, Pattern[str]]] = [(p, re.compile(p.pattern, re.ASCII)) for p in BUILT_IN_PATTERNS]


def built_in_catalog() -> List[JSONDict]:
    """The built-in patterns in the form the store keeps them. Only a tool may ever get a value."""
    return [
        {
            "pattern_id": BUILT_IN + p.name,
            "regex": p.pattern.replace(r"\b", r"(?-u:\b)"),
            "description": p.description,
            "sensitivity": p.sensitivity.value.lower(),
            "auto_decapsulate_for_actions": ["tool"],
        }
        for p in BUILT_IN_PATTERNS
    ]


def holds_key(text: str) -> bool:
    return any(regex.search(text) for _, regex in _COMPILED)


def hide_keys(text: str) -> str:
    """Every key in the text replaced by what it is, without a reference: nobody can use it from here."""
    for pattern, regex in _COMPILED:
        text = regex.sub(f"[{pattern.description}, hidden]", text)
    return text


def texts_with_keys(value: JSONValue) -> List[str]:
    """Every text inside ``value`` that holds a key."""
    if isinstance(value, str):
        return [value] if holds_key(value) else []
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [text for item in items for text in texts_with_keys(item)]


def replace_texts(value: JSONValue, new: Dict[str, str]) -> JSONValue:
    if isinstance(value, str):
        return new.get(value, value)
    if isinstance(value, dict):
        return {key: replace_texts(item, new) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_texts(item, new) for item in value]
    return value


def for_people(text: str) -> str:
    """What the assistant says, with a reference shown as what it stands for."""
    return REFERENCE.sub(lambda m: f"[{m.group(2) or 'key'}, hidden]", text)


def refers_to_a_key(value: JSONValue) -> bool:
    if isinstance(value, str):
        return REFERENCE.search(value) is not None
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return any(refers_to_a_key(item) for item in items)


def named_only(value: JSONValue) -> JSONValue:
    """``value`` for a tool that writes down or passes on what it is given: a key in it is named and never filled in.

    A reference that stands alone stays: `recall_secret` is asked with one.
    """
    if isinstance(value, str):
        return value if REFERENCE.fullmatch(value.strip()) else for_people(value)
    if isinstance(value, dict):
        return {key: named_only(item) for key, item in value.items()}
    if isinstance(value, list):
        return [named_only(item) for item in value]
    return value


def for_the_model(messages: List[JSONDict]) -> List[JSONDict]:
    """The messages of a call to a language model without any key that got this far.

    A chat message has been through the store before, and has a reference in the place of its key. This is for whatever
    came another way: something remembered before 3.1.3, the words of a planned task, a store that can't lock a key.
    """
    new = {text: hide_keys(text) for message in messages for text in _written_in(message.get("content"))}
    changed = {text: hidden for text, hidden in new.items() if hidden != text}
    if not changed:
        return messages
    return [{**message, "content": replace_texts(message.get("content"), changed)} for message in messages]


def _written_in(content: JSONValue) -> List[str]:
    """The texts of a message; a picture in it is no text."""
    if isinstance(content, str):
        return [content]
    parts = content if isinstance(content, list) else []
    return [
        str(part["text"]) for part in parts if isinstance(part, dict) and part.get("type") == "text" and "text" in part
    ]


def bare_value(found: str, before: str) -> str:
    """The value a tool needs from what was found, which can hold a label ("api key: ...").

    ``before`` is the text in front of the reference. "Bearer" is part of a header's value, so it stays unless the model
    wrote it itself.
    """
    for pattern, regex in _COMPILED:
        match = regex.fullmatch(found)
        if match and match.groups() and match.group(1):
            if pattern.name == "bearer_token" and not re.search(r"(?i)bearer\s+$", before):
                return found.rstrip(".")
            return match.group(1).rstrip(".")  # "My key is abc123." ends the sentence, not the key
    return found


def fill_in(value: JSONValue, lookup: Callable[[str], Optional[str]]) -> JSONValue:
    """``value`` with each reference replaced by what ``lookup`` gives for it; one it gives nothing for stays."""
    if isinstance(value, str):

        def put(match: "re.Match[str]") -> str:
            found = lookup(match.group(1).lower())
            return match.group(0) if found is None else bare_value(found, match.string[: match.start()])

        return REFERENCE.sub(put, value)
    if isinstance(value, dict):
        return {key: fill_in(item, lookup) for key, item in value.items()}
    if isinstance(value, list):
        return [fill_in(item, lookup) for item in value]
    return value
