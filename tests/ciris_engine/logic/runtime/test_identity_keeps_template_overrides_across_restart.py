"""An agent keeps its identity template's prompt overrides across a restart.

The stored identity record (IdentityNode) had no field for ``pdma_overrides`` / ``action_selection_pdma_overrides`` and
``to_agent_identity_root`` built the profile with a literal ``{}``. So the first boot, which builds the identity from
the template, gave the drafter the template's header, framing and guidance keys, and every later boot, which reads the
record back, gave it none: the drafter ran on the engine's generic header. RATCHET measured it on Market 4 (run
47893931739, agent c6334954b, language en on both boots): the drafter's ``instr:system`` was 3,785 bytes on 161 of 161
first-attempt calls before the restart and 347 bytes on 75 of 75 after it. The line dates from the first IdentityNode.

The store in these tests is a dict behind the two graph functions the identity model calls, so a record is exactly
the GraphNode the engine would write. A "3.0.0 record" is that node without the two keys, as 3.0.0 wrote it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import patch

import pytest

from ciris_engine.logic.persistence.models import identity as identity_store
from ciris_engine.logic.runtime.identity_manager import IdentityManager
from ciris_engine.logic.utils.path_resolution import find_template_file
from ciris_engine.schemas.services.graph_core import GraphNode

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
KEYS = ("pdma_overrides", "action_selection_pdma_overrides")


@pytest.fixture()
def store() -> Iterator[Dict[str, GraphNode]]:
    nodes: Dict[str, GraphNode] = {}

    def add(node: GraphNode, *_a: Any, **_k: Any) -> str:
        nodes[node.id] = node
        return node.id

    def get(node_id: str, **_k: Any) -> Any:
        return nodes.get(node_id)

    with patch.object(identity_store, "add_graph_node", add), patch.object(identity_store, "get_graph_node", get):
        yield nodes


def _manager(template: str = "default") -> IdentityManager:
    return IdentityManager(SimpleNamespace(default_template=template), SimpleNamespace(now=lambda: NOW))


def _template_overrides() -> Dict[str, Any]:
    import yaml

    path = find_template_file("default")
    assert path is not None
    return dict(yaml.safe_load(Path(path).read_text(encoding="utf-8"))["action_selection_pdma_overrides"])


def _as_3_0_0_wrote_it(nodes: Dict[str, GraphNode]) -> None:
    """Drop the two keys from the stored record: the node 3.0.0 wrote had no such attributes."""
    node = nodes["agent/identity"]
    attrs = {k: v for k, v in dict(node.attributes).items() if k not in KEYS}  # type: ignore[arg-type]
    nodes["agent/identity"] = node.model_copy(update={"attributes": attrs})


@pytest.mark.asyncio
async def test_a_second_boot_reads_back_the_overrides_the_first_boot_stored(store: Dict[str, GraphNode]) -> None:
    first = await _manager().initialize_identity()
    given = _template_overrides()
    assert first.core_profile.action_selection_pdma_overrides["system_header"] == given["system_header"]

    second = await _manager().initialize_identity()

    assert second.core_profile.action_selection_pdma_overrides == first.core_profile.action_selection_pdma_overrides
    assert second.core_profile.pdma_overrides == first.core_profile.pdma_overrides
    assert len(second.core_profile.action_selection_pdma_overrides["system_header"]) > 3000
    assert "user_prompt_template" in second.core_profile.action_selection_pdma_overrides


@pytest.mark.asyncio
async def test_a_record_3_0_0_wrote_gets_its_templates_overrides_back_once(store: Dict[str, GraphNode]) -> None:
    first = await _manager().initialize_identity()
    _as_3_0_0_wrote_it(store)
    assert identity_store.stored_identity_predates_overrides()
    # What 3.0.0 did with that record: an identity with no overrides at all.
    as_3_0_0_read_it = identity_store.retrieve_agent_identity()
    assert as_3_0_0_read_it is not None and as_3_0_0_read_it.core_profile.action_selection_pdma_overrides == {}

    restored = await _manager().initialize_identity()

    assert restored.core_profile.action_selection_pdma_overrides == first.core_profile.action_selection_pdma_overrides
    assert restored.identity_metadata.lineage_trace[-1] == "prompt_overrides_restored:" + restored.agent_id
    # The record now carries them, so the next boot restores nothing and adds no lineage entry.
    assert not identity_store.stored_identity_predates_overrides()
    again = await _manager().initialize_identity()
    assert again.core_profile.action_selection_pdma_overrides == restored.core_profile.action_selection_pdma_overrides
    assert again.identity_metadata.lineage_trace == restored.identity_metadata.lineage_trace


@pytest.mark.asyncio
async def test_another_agents_template_restores_nothing(store: Dict[str, GraphNode]) -> None:
    await _manager().initialize_identity()
    _as_3_0_0_wrote_it(store)
    node = store["agent/identity"]
    renamed: Dict[str, Any] = {**dict(node.attributes), "agent_id": "someone"}  # type: ignore[arg-type]
    store["agent/identity"] = node.model_copy(update={"attributes": renamed})

    loaded = await _manager().initialize_identity()

    assert loaded.agent_id == "someone"
    assert loaded.core_profile.action_selection_pdma_overrides == {}
    assert not any(step.startswith("prompt_overrides_restored") for step in loaded.identity_metadata.lineage_trace)


@pytest.mark.asyncio
async def test_a_record_that_stores_empty_overrides_is_taken_as_it_is(store: Dict[str, GraphNode]) -> None:
    await _manager().initialize_identity()
    node = store["agent/identity"]
    emptied: Dict[str, Any] = {**dict(node.attributes), **{key: {} for key in KEYS}}  # type: ignore[arg-type]
    store["agent/identity"] = node.model_copy(update={"attributes": emptied})

    loaded = await _manager().initialize_identity()

    assert not identity_store.stored_identity_predates_overrides()
    assert loaded.core_profile.action_selection_pdma_overrides == {}


def test_a_refresh_from_the_template_keeps_its_free_form_keys() -> None:
    """The admin refresh read ``__dict__``, which holds no Pydantic extras: system_header and guidance keys went."""
    from ciris_engine.schemas.config.agent import ActionSelectionOverrides

    overrides = ActionSelectionOverrides(user_prompt_template="t", system_header="its header")  # type: ignore[call-arg]
    assert _manager()._extract_overrides(overrides) == {"user_prompt_template": "t", "system_header": "its header"}


@pytest.mark.parametrize("value", ["", "   "])
def test_a_blank_language_variable_is_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from ciris_engine.logic.utils.localization import get_preferred_language

    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", value)
    assert get_preferred_language() == "en"
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "am")
    assert get_preferred_language() == "am"
