"""The node's adapters: who asks a service outside asks the node for it (CC 3.1.9.4, CC 2.7.11).

The node runs the adapter, holds the key, reads the halt before each request, and signs one row for what the service
answered. The agent keeps what is its own: what to ask, the review, the decision, and whether an answer fits.

A node that has no adapters yet, and an agent without a node in its process, go on as before. ``runs`` says which it is.
When the node HAS the adapter and says no, that is the answer: nobody goes round it.

What the node cannot do is no such answer. It has no form for some questions, and it sends nothing over plain http to a
public address, which this agent has always done where its owner set one. That is done from here as before, unless the
owner has switched the node's adapter off: see ``go_on_from_here``.
"""

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import Future
from typing import Callable, Dict, List, Optional, Tuple

from ciris_engine.schemas.runtime.node_units import NodeAnswer, NodeAsk, NodeRefusal, NodeSetting, NodeUnit
from ciris_engine.schemas.types import JSONDict, JSONValue

logger = logging.getLogger(__name__)

#: The list of adapters is read again after this long. What the owner switches off is refused by the node at once.
_LIST_IS_GOOD_FOR = 30.0

#: How long the node may take to list its adapters or to keep a setting, and how much longer than its patience it may
#: take for an answer: it signs for that afterwards. A node that hangs holds nobody up for ever.
_ANSWERS_WITHIN = 30.0

#: The node takes no such setting: an address it does not go to, for one.
_TAKES_NO_SUCH_SETTING = "units.setting_refused"
#: No "no", but what the node cannot do. None of its adapters has this tool, or reads this call, or takes the setting of
#: whom the person wants asked. Nobody has been asked.
_CANNOT = ("units.no_such_tool", "units.no_such_unit", "units.arguments_unreadable", _TAKES_NO_SUCH_SETTING)

#: Stands in every setting that is told from here. What the owner sets at the node itself has no such mark.
_TOLD_BY: JSONDict = {"told_by": "agent"}

_listed: Optional[Tuple[float, List[NodeUnit]]] = None


class NodeRefused(Exception):
    """The node, or the service it asked, did not answer."""

    def __init__(self, refusal: NodeRefusal) -> None:
        super().__init__(f"{refusal.reason}: {refusal.text}" + (f" ({refusal.detail})" if refusal.detail else ""))
        self.refusal = refusal

    @property
    def by_the_node(self) -> bool:
        """Nothing was asked. That is no fault of the service, and to ask again changes nothing by itself."""
        return self.refusal.whose == "node"

    @property
    def for_a_person(self) -> str:
        """The node's sentence. For a setting it does not take, the reason beside it, which that sentence leaves out."""
        no = self.refusal
        return no.detail if no.detail and no.reason == _TAKES_NO_SUCH_SETTING else no.text

    @property
    def it_cannot(self) -> bool:
        """Whether this is no answer but what the node is not able to do."""
        return self.refusal.reason in _CANNOT

    @property
    def halted(self) -> bool:
        """The node asks nobody anything now, or cannot tell whether it may. Another service helps as little."""
        return self.refusal.reason in ("admission_halted", "units.halt_unknown")

    @property
    def for_the_owners_own(self) -> bool:
        """The setting was not written down because the owner has set that one at the node in a row of their own."""
        no = self.refusal
        return no.reason == "units.setting_not_kept" and (no.detail or "").startswith("config.owner_row_in_force:")


class NoAdapters(Exception):
    """This node runs no adapters, or none runs in this process."""


def _function(name: str) -> Callable[..., str]:
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]
    except ImportError as error:
        raise NoAdapters(str(error)) from None
    functions: Dict[str, Optional[Callable[..., str]]] = {
        "units": getattr(ciris_server, "units", None),
        "unit_ask": getattr(ciris_server, "unit_ask", None),
        "unit_keep": getattr(ciris_server, "unit_keep", None),
        "unit_forget": getattr(ciris_server, "unit_forget", None),
    }
    function = functions[name]
    if function is None:
        raise NoAdapters(f"this node has no {name}")
    return function


async def _call(name: str, *given: Optional[str], and_for: float = 0.0) -> JSONDict:
    """Each of them waits for the node, so none may run on the event loop. ``and_for``: how much longer, in seconds.

    A call gets a thread of its own, and goes on in it when nobody waits for it here any more. In the shared threads a few
    slow models would hold up every read of the store, and the end of the program would wait for the last of them.
    """
    function = _function(name)
    answer: "Future[str]" = Future()
    answer.set_running_or_notify_cancel()

    def wait() -> None:
        try:
            answer.set_result(function(*given))
        except BaseException as error:  # noqa: BLE001 -- it belongs to who asked
            answer.set_exception(error)

    threading.Thread(target=wait, name=name, daemon=True).start()
    try:
        text = await asyncio.wait_for(asyncio.wrap_future(answer), _ANSWERS_WITHIN + and_for)
    except RuntimeError as error:  # no node runs in this process
        raise NoAdapters(str(error)) from None
    except asyncio.TimeoutError:
        # Not "there is none": what it was told to do may have been done.
        late = NodeRefusal(whose="unreachable", reason="units.late", text="The node did not answer in time.")
        raise NodeRefused(late) from None
    said = json.loads(text)
    if "refusal" in said:
        raise NodeRefused(NodeRefusal.model_validate(said["refusal"]))
    return dict(said)


async def units(as_they_are_now: bool = False) -> List[NodeUnit]:
    """The node's adapters; none where it runs none. They may have been read a moment ago."""
    global _listed
    now = time.monotonic()
    if not as_they_are_now and _listed is not None and now - _listed[0] < _LIST_IS_GOOD_FOR:
        return _listed[1]
    try:
        said = await _call("units")
        found = [NodeUnit.model_validate(unit) for unit in _list(said.get("units"))]
    except NoAdapters:
        return []  # not kept: the node may still be starting
    _listed = (now, found)
    return found


def _has(unit: NodeUnit, tool: str) -> bool:
    return any(offered.name == tool for offered in unit.tools)


async def runs(tool: str) -> bool:
    """Whether the node has an adapter with this tool, switched on or off."""
    try:
        return any(_has(unit, tool) for unit in await units())
    except NodeRefused as error:
        # It runs adapters and cannot list them now. To ask tells the reason.
        logger.warning("The node cannot list its adapters: %s", error)
        return True


async def go_on_from_here(tool: str, refused: Optional[NodeRefused] = None) -> None:
    """Called before this program does by itself what the node cannot do with ``tool``. ``refused``: how it said so.

    Raises the node's no where its owner has switched the adapter off: that was meant for the service, whoever asks it.
    """
    if refused is not None and refused.refusal.reason != _TAKES_NO_SUCH_SETTING:
        return  # the node was asked, so it has read its switch already, or it has no such adapter
    with_it = [unit for unit in await units(as_they_are_now=True) if _has(unit, tool)]
    if with_it and not any(unit.on for unit in with_it):
        text = "This adapter is switched off on this device."
        raise NodeRefused(NodeRefusal(whose="node", reason="units.switched_off", text=text, detail=with_it[0].id))


async def ask(question: NodeAsk) -> NodeAnswer:
    """Have the node ask.

    Raises ``NodeRefused``, and ``NoAdapters`` where there is nobody to ask.
    """
    as_text = question.model_dump_json(by_alias=True, exclude_none=True)
    said = await _call("unit_ask", as_text, and_for=question.patience_ms / 1000)
    return NodeAnswer.model_validate(said["answer"])


async def keep(unit: str, name: str, setting: JSONDict, secret: Optional[str] = None) -> None:
    """Tell the node what its owner has set here for an adapter, with the key for it. The same again writes nothing."""
    try:
        await _call("unit_keep", unit, name, json.dumps({**setting, **_TOLD_BY}), secret)
    except NodeRefused as error:
        if not error.for_the_owners_own:
            raise
        logger.warning("The node keeps to what its owner has set there for %s.%s", unit, name)


async def take_back(unit: str, in_use: Callable[[NodeSetting], bool]) -> None:
    """Have the node forget what was told to it from here and is not ``in_use`` any more, with the key for it.

    In whichever run it was told: an address somebody has taken out here would otherwise be asked for ever.
    """
    for adapter in await units(as_they_are_now=True):
        for setting in adapter.settings if adapter.id == unit else ():
            if setting.value.items() >= _TOLD_BY.items() and not in_use(setting):
                await _call("unit_forget", unit, setting.name)


def refused_by_the_node(error: Optional[BaseException]) -> Optional[NodeRefused]:
    """The node's own no that ``error`` came from, where it came from one."""
    seen: List[BaseException] = []
    while error is not None and error not in seen:
        if isinstance(error, NodeRefused):
            return error if error.by_the_node else None
        seen.append(error)
        error = getattr(error, "__cause__", None)
    return None


def in_plain_words(said: JSONValue) -> JSONValue:
    """What the node marks as other people's words, without the mark: this brain marks them when it builds a prompt."""
    if isinstance(said, dict):
        if set(said) == {"untrusted_text"}:
            words: JSONValue = said["untrusted_text"]
            return words
        return {name: in_plain_words(value) for name, value in said.items()}
    if isinstance(said, list):
        return [in_plain_words(value) for value in said]
    return said


def _list(value: JSONValue) -> List[JSONValue]:
    return value if isinstance(value, list) else []


def read_again() -> None:
    """The list is read again at the next question: for tests, and when a node has started."""
    global _listed
    _listed = None


__all__ = [
    "NoAdapters",
    "NodeRefused",
    "ask",
    "go_on_from_here",
    "in_plain_words",
    "keep",
    "read_again",
    "refused_by_the_node",
    "runs",
    "take_back",
    "units",
]
