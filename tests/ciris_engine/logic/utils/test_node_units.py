"""What the agent tells the node of its settings, how long it waits for it, and when it does a thing by itself.

The node is a stand-in (``tests/fixtures/node_adapters.py``). Its one adapter is called ``search``.
"""

import json
import threading
from typing import Iterator, List

import pytest

from ciris_engine.logic.utils import node_units
from ciris_engine.logic.utils.node_units import NoAdapters, NodeRefused
from ciris_engine.schemas.runtime.node_units import NodeAsk, NodeAsker, NodeCall, NodeSetting
from tests.fixtures.node_adapters import TOLD_BY_THE_AGENT, NodeWithAdapters, in_this_process, refusal

TOOL = "library:look_up"
QUESTION = NodeAsk(call=NodeCall(tool=TOOL, arguments={}), asker=NodeAsker(who="node"), patience_ms=1)


@pytest.fixture
def node() -> Iterator[NodeWithAdapters]:
    stand_in = NodeWithAdapters()
    stand_in.tools = {TOOL: None}
    with in_this_process(stand_in):
        yield stand_in


# --- What is told, and what is taken back -----------------------------------------------------------------------------


async def test_what_is_told_from_here_is_marked_and_only_that_is_taken_back(node: NodeWithAdapters) -> None:
    node.settings = {
        "told before, left": {"a": 1, **TOLD_BY_THE_AGENT},
        "told before, kept": {"a": 2, **TOLD_BY_THE_AGENT},
        "its owner's own": {"a": 3},
        "told by somebody else": {"a": 4, "told_by": "a wizard"},
    }
    await node_units.keep("search", "told now", {"a": 5}, "the key")
    assert node.told == [("keep", "search", "told now", json.dumps({"a": 5}), "the key")]
    assert node.settings["told now"] == {"a": 5, **TOLD_BY_THE_AGENT}

    asked_about: List[str] = []

    def in_use(held: NodeSetting) -> bool:
        asked_about.append(held.name)
        return held.name.endswith(("kept", "now"))

    await node_units.take_back("another", in_use)
    assert (asked_about, len(node.settings)) == ([], 5)
    await node_units.take_back("search", in_use)
    assert asked_about == ["told before, left", "told before, kept", "told now"]
    assert node.told[1:] == [("forget", "search", "told before, left")]


@pytest.mark.parametrize(
    "detail, stands",
    [
        ("config.owner_row_in_force: units.search.yacy is set by somebody; the node does not write beside it", True),
        ("config.key_undecided: two rows", False),
        (None, False),
    ],
)
async def test_what_its_owner_set_at_the_node_stands_and_is_no_failure(
    node: NodeWithAdapters, caplog: pytest.LogCaptureFixture, detail: str, stands: bool
) -> None:
    node.refuses_settings = {"yacy": refusal("node", "units.setting_not_kept", "It was not saved.", detail=detail)}
    if stands:
        await node_units.keep("search", "yacy", {"address": ""})
        assert "keeps to what its owner has set there for search.yacy" in caplog.text
    else:
        with pytest.raises(NodeRefused, match="units.setting_not_kept"):
            await node_units.keep("search", "yacy", {"address": ""})


# --- What the node cannot do ------------------------------------------------------------------------------------------


CANNOT = ("units.no_such_tool", "units.no_such_unit", "units.arguments_unreadable", "units.setting_refused")


def _says(reason: str) -> NodeRefused:
    return NodeRefused(node_units.NodeRefusal(whose="node", reason=reason, text="No."))


@pytest.mark.parametrize("reason", [*CANNOT, "units.switched_off", "admission_halted", "units.setting_not_kept"])
def test_that_is_told_from_a_no(reason: str) -> None:
    assert _says(reason).it_cannot is (reason in CANNOT)


async def test_it_is_done_from_here_unless_its_owner_has_switched_the_adapter_off(node: NodeWithAdapters) -> None:
    assert await node_units.runs(TOOL)  # read a moment ago, while it was on
    await node_units.go_on_from_here(TOOL)
    node.on = False
    for refused in (None, _says("units.setting_refused")):
        with pytest.raises(NodeRefused, match="units.switched_off") as no:
            await node_units.go_on_from_here(TOOL, refused)
        assert no.value.by_the_node
    await node_units.go_on_from_here("another:tool")


@pytest.mark.parametrize("reason", ["units.no_such_tool", "units.arguments_unreadable"])
async def test_who_was_asked_has_read_its_switch_already(node: NodeWithAdapters, reason: str) -> None:
    node.refuses_to_list = refusal("node", "units.settings_unreadable", "Its settings could not be read.")
    await node_units.go_on_from_here(TOOL, _says(reason))
    with pytest.raises(NodeRefused, match="units.settings_unreadable"):
        await node_units.go_on_from_here(TOOL, _says("units.setting_refused"))


async def test_without_a_node_there_is_no_switch(node: NodeWithAdapters) -> None:
    node.runs = False
    await node_units.go_on_from_here(TOOL)
    with in_this_process(None):
        await node_units.go_on_from_here(TOOL)


# --- A node that hangs ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("function", ["units", "unit_keep", "unit_ask"])
async def test_nobody_waits_for_ever(node: NodeWithAdapters, monkeypatch: pytest.MonkeyPatch, function: str) -> None:
    """And it is not taken for a node without adapters, which would be gone round."""
    go_on = threading.Event()
    monkeypatch.setattr(f"ciris_server.{function}", lambda *_: str(go_on.wait(30)))
    monkeypatch.setattr(node_units, "_ANSWERS_WITHIN", 0.05)
    try:
        with pytest.raises(NodeRefused, match="units.late") as late:
            if function == "units":
                await node_units.units()
            elif function == "unit_keep":
                await node_units.keep("search", "yacy", {})
            else:
                await node_units.ask(QUESTION)
        assert (late.value.by_the_node, late.value.it_cannot) == (False, False)
        if function == "units":
            assert await node_units.runs(TOOL), "to ask tells the reason"
    finally:
        go_on.set()


async def test_no_node_is_told_from_a_late_one(node: NodeWithAdapters) -> None:
    node.runs = False
    with pytest.raises(NoAdapters):
        await node_units.ask(QUESTION)
