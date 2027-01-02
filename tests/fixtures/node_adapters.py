"""Stands in for a node that runs adapters: the four functions ``ciris_server`` has for them.

No released server has them yet. This one keeps the rules of the node's door (CIRISServer, ``src/units/door.rs``): it
says no to a tool it has not, while it is switched off, to an act whose fingerprint is not the one its review passed,
and to a question of the context that its tool does not name for that. It lists what it holds of settings. And it writes
the names in what it says in the order of the alphabet.
"""

import json
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

from ciris_engine.logic.infrastructure.authorization.reviewed_action import reviewed_call_fingerprint
from ciris_engine.logic.utils import node_units
from ciris_engine.schemas.types import JSONDict, JSONValue

FUNCTIONS = ("units", "unit_ask", "unit_keep", "unit_forget")

_A_DIGEST = "-16:" + "ab" * 32

#: Stands in every setting the agent tells, and in none its owner makes at the node itself.
TOLD_BY_THE_AGENT: JSONDict = {"told_by": "agent"}


def capture(signed: Optional[str] = None) -> JSONDict:
    """One time a service was asked: with the row that was signed for its answer, or without an answer."""
    asked: JSONDict = {
        "kind": "search",
        "call": _A_DIGEST,
        "unit": _A_DIGEST,
        "endpoint": "api.mwmbl.org/api/v2/search/",
        "request": {"digest": _A_DIGEST, "size": 12},
        "at_ms": 1767330000000,
    }
    if signed is None:
        return {**asked, "status": "failed", "row": {"unsigned": "nothing_came_back"}}
    return {
        **asked,
        "status": "answered",
        "response": {"digest": _A_DIGEST, "size": 345},
        "row": {"signed": signed},
    }


def refusal(whose: str, reason: str, text: str, **more: JSONValue) -> JSONDict:
    return {"whose": whose, "reason": reason, "text": text, **more}


class NodeWithAdapters:
    """``asked`` and ``told`` hold every question and every setting as they came, a setting without the agent's mark."""

    def __init__(self) -> None:
        #: Its tools, each with the call it names for the context.
        self.tools: Dict[str, Optional[JSONDict]] = {}
        self.says: JSONValue = None
        self.captures: List[JSONDict] = []
        #: Its no to every question, to be listed, and to a setting of this name.
        self.refuses: Optional[JSONDict] = None
        self.refuses_to_list: Optional[JSONDict] = None
        self.refuses_settings: Dict[str, JSONDict] = {}
        #: What it holds by name: told by the agent, in this run or before, or set by its owner.
        self.settings: Dict[str, JSONDict] = {}
        #: What happens elsewhere while it is being asked.
        self.meanwhile: Callable[[], None] = lambda: None
        self.asked: List[str] = []
        self.told: List[Tuple[str, ...]] = []
        self.runs = True
        self.on = True

    @property
    def questions(self) -> List[Dict[str, Any]]:
        return [json.loads(ask) for ask in self.asked]

    def units(self) -> str:
        self._is_there()
        if self.refuses_to_list is not None:
            return _written({"refusal": self.refuses_to_list})
        tools = [
            {"name": name, "what": "", "arguments": {}, **({} if call is None else {"context": call})}
            for name, call in self.tools.items()
        ]
        unit = {"id": "search", "what": "", "sends": "", "kind": "search", "digest": _A_DIGEST, "on": self.on}
        settings = [{"name": name, "value": value} for name, value in self.settings.items()]
        unit.update(recorded=False, capabilities=["net_send"], tools=tools, settings=settings)
        return _written({"units": [unit]})

    def unit_ask(self, ask: str) -> str:
        self._is_there()
        self.asked.append(ask)
        self.meanwhile()
        question = json.loads(ask)
        no = self._no(question["call"], question["asker"]) or self.refuses
        if no is not None:
            return _written({"refusal": no})
        return _written({"answer": {"said": self.says, "captures": self.captures}})

    def unit_keep(self, unit: str, name: str, setting: str, secret: Optional[str] = None) -> str:
        self._is_there()
        value = json.loads(setting)
        assert value.items() >= TOLD_BY_THE_AGENT.items()
        plain = json.dumps({member: said for member, said in value.items() if member not in TOLD_BY_THE_AGENT})
        self.told.append(("keep", unit, name, plain) if secret is None else ("keep", unit, name, plain, secret))
        no = self.refuses_settings.get(name)
        if no is not None:
            return _written({"refusal": no})
        self.settings[name] = value
        return _written({"kept": None})

    def unit_forget(self, unit: str, name: str) -> str:
        self._is_there()
        self.told.append(("forget", unit, name))
        del self.settings[name]
        return _written({"forgotten": None})

    def _is_there(self) -> None:
        if not self.runs:
            raise RuntimeError("no node is running in this process")

    def _no(self, call: JSONDict, asker: JSONDict) -> Optional[JSONDict]:
        tool, arguments = str(call["tool"]), call["arguments"]
        assert isinstance(arguments, dict)
        if tool not in self.tools:
            return refusal("node", "units.no_such_tool", "No adapter of this device has a tool of that name.")
        if not self.on:
            return refusal("node", "units.switched_off", "This adapter is switched off on this device.")
        if asker["who"] != "agent":
            return None
        if asker["for"] == "act":
            passed = asker["reviewed"] == reviewed_call_fingerprint(tool, arguments, str(call["channel"]))
        else:
            passed = asker["for"] == "context" and arguments == self.tools[tool]
        return None if passed else refusal("node", "action_not_reviewed", "This was not reviewed, so it was not done.")


def _written(said: JSONDict) -> str:
    return json.dumps(said, sort_keys=True)


@contextmanager
def in_this_process(node: Optional[NodeWithAdapters]) -> Iterator[None]:
    """``ciris_server`` has the four functions of ``node``; for None it has none of them, as every released one."""
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    with pytest.MonkeyPatch.context() as patch:
        for name in FUNCTIONS:
            if node is None:
                patch.delattr(ciris_server, name, raising=False)
            else:
                patch.setattr(ciris_server, name, getattr(node, name), raising=False)
        node_units.read_again()
        try:
            yield
        finally:
            node_units.read_again()


__all__ = ["TOLD_BY_THE_AGENT", "NodeWithAdapters", "capture", "in_this_process", "refusal"]
