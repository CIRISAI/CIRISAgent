"""Stands in for a node that asks models: the functions ``ciris_server`` has for its adapters.

No released server has them yet. This one keeps the rules of the node that matter to who has a model asked (CIRISServer,
``src/units/door.rs`` and ``src/units/model/``): it knows a model by the name it was told, asks with the key it holds for
it, and the same told again writes nothing. It lists what it was told, and it lists it while it is switched off as well.
"""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union

import pytest

from ciris_engine.logic.services.runtime.llm_service import node_models
from ciris_engine.logic.utils import node_units
from ciris_engine.schemas.types import JSONDict

_A_DIGEST = "-16:" + "ab" * 32

#: Stands in every setting the agent tells, and in none its owner makes at the node itself.
TOLD_BY_THE_AGENT: JSONDict = {"told_by": "agent"}


@dataclass
class Asked:
    """One question as it came, and what the node holds under the name in it."""

    name: str
    arguments: JSONDict
    asker: JSONDict
    patience_ms: int
    setting: JSONDict
    key: Optional[str]


Reply = Union[JSONDict, Callable[[Asked], JSONDict]]


def _captures(rows: Sequence[str]) -> List[JSONDict]:
    seen: JSONDict = {"kind": "llm", "call": _A_DIGEST, "unit": _A_DIGEST, "endpoint": "api.example.com/v1", "at_ms": 1}
    seen.update(request={"digest": _A_DIGEST, "size": 1}, response={"digest": _A_DIGEST, "size": 1}, status="answered")
    return [{**seen, "row": {"signed": row}} for row in rows]


def answer(
    text: str,
    *,
    finish: str = "stop",
    served_as: str = "served/model",
    served_by: Optional[str] = None,
    tokens: Tuple[int, int] = (11, 7),
    sent: Optional[JSONDict] = None,
    rows: Sequence[str] = ("cafe01",),
) -> JSONDict:
    """What the node says where a model answered ``text``. The object in it is the node's to find."""
    said: JSONDict = {
        "text": text,
        "finish": finish,
        "model": "a name",
        "served_as": served_as,
        "usage": {"asked": tokens[0], "answered": tokens[1]},
        "sent": {"form_in_words": True, **(sent or {})},
    }
    try:
        said["object"] = json.dumps(json.loads(text[text.index("{") : text.rindex("}") + 1]))
    except ValueError:
        pass
    if served_by is not None:
        said["served_by"] = served_by
    return {"answer": {"said": said, "captures": _captures(rows)}}


def refusal(whose: str, reason: str, text: str, *, rows: Sequence[str] = (), **more: Any) -> JSONDict:
    return {"refusal": {"whose": whose, "reason": reason, "text": text, "captures": _captures(rows), **more}}


class NodeWithModels:
    """``asks`` holds every question, ``models`` what the agent told, ``written`` each name as something new was kept."""

    def __init__(self) -> None:
        self.runs = True
        self.on = True
        self.tools = ["model.ask"]
        self.replies: List[Reply] = []
        self.models: Dict[str, Tuple[JSONDict, Optional[str]]] = {}
        #: What its owner has set at the node itself.
        self.owners: Dict[str, JSONDict] = {}
        self.asks: List[Asked] = []
        self.written: List[str] = []
        self.forgotten: List[str] = []
        self.refuses_settings: Optional[JSONDict] = None
        self.refuses_to_list: Optional[JSONDict] = None

    def units(self) -> str:
        self._is_there()
        if self.refuses_to_list is not None:
            return json.dumps(self.refuses_to_list)
        tools = [{"name": name, "what": "", "arguments": {}} for name in self.tools]
        told = {name: {**setting, **TOLD_BY_THE_AGENT} for name, (setting, _) in self.models.items()}
        settings = [{"name": name, "value": value} for name, value in {**self.owners, **told}.items()]
        unit = {"id": "model", "what": "", "sends": "", "kind": "llm", "digest": _A_DIGEST, "on": self.on}
        return json.dumps({"units": [{**unit, "tools": tools, "settings": settings}]})

    def unit_keep(self, unit: str, name: str, setting: str, secret: Optional[str] = None) -> str:
        self._is_there()
        assert unit == "model" and 1 <= len(name) <= 40 and set(name) <= set("abcdefghijklmnopqrstuvwxyz0123456789-_")
        if self.refuses_settings is not None:
            return json.dumps(self.refuses_settings)
        mark = {member: value for member, value in json.loads(setting).items() if member in TOLD_BY_THE_AGENT}
        assert mark == TOLD_BY_THE_AGENT
        told = ({member: value for member, value in json.loads(setting).items() if member not in mark}, secret)
        if self.models.get(name) != told:
            self.models[name] = told
            self.written.append(name)
        return json.dumps({"kept": None})

    def unit_forget(self, unit: str, name: str) -> str:
        self._is_there()
        assert unit == "model" and name in self.models, "what its owner set there is not the agent's to take away"
        del self.models[name]
        self.forgotten.append(name)
        return json.dumps({"forgotten": None})

    def unit_ask(self, ask: str) -> str:
        self._is_there()
        question = json.loads(ask)
        call = question["call"]
        assert (call["verb"], call["tool"], call["channel"]) == ("tool", "model.ask", "")
        name = call["arguments"].pop("model")
        if not self.on:
            return json.dumps(refusal("node", "units.switched_off", "This adapter is switched off on this device."))
        if name not in self.models:
            return json.dumps(refusal("node", "units.no_model", "There is no model of that name on this device."))
        asked = Asked(name, call["arguments"], question["asker"], question["patience_ms"], *self.models[name])
        self.asks.append(asked)
        reply = self.replies.pop(0)
        return json.dumps(reply(asked) if callable(reply) else reply)

    def _is_there(self) -> None:
        if not self.runs:
            raise RuntimeError("no node is running in this process")


@contextmanager
def node_in_this_process(node: Optional[NodeWithModels]) -> Iterator[None]:
    """``ciris_server`` has the functions of ``node``; for None it has none of them, as every released one."""
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    with pytest.MonkeyPatch.context() as patch:
        for name in ("units", "unit_ask", "unit_keep", "unit_forget"):
            if node is None:
                patch.delattr(ciris_server, name, raising=False)
            else:
                patch.setattr(ciris_server, name, getattr(node, name), raising=False)
        patch.setattr(node_models, "_HELD", {})
        node_units.read_again()
        try:
            yield
        finally:
            node_units.read_again()


__all__ = ["TOLD_BY_THE_AGENT", "Asked", "NodeWithModels", "answer", "node_in_this_process", "refusal"]
