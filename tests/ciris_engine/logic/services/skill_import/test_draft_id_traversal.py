"""A draft id is a uuid4, and nothing else may name a node of the agent's graph.

`draft_id` arrives as a raw path parameter of `/v1/system/skills/drafts/{draft_id}`. While drafts were files, `..%2F`
in it reached any `.json` of the machine, to read or to delete. In the store it would reach other nodes of the graph.
"""

from uuid import uuid4

import pytest

from ciris_engine.logic.persistence.models.graph import add_graph_node, get_graph_node
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.services.skill_import.builder import SkillBuilder, SkillDraft
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType


@pytest.fixture
def builder(persist_engine, tmp_path) -> SkillBuilder:
    return SkillBuilder(tmp_path / "skill_drafts")


FORGED = [
    "../../../../etc/passwd",
    "..%2F..%2Fetc%2Fpasswd",
    "../agent_records/put",
    "config:x",
    "/etc/passwd",
    "..",
    "",
    "a/b",
    "draft\x00.json",
    # A fixed one: a test's name is made from its case, and each test worker makes the list by itself. With a new
    # id for each, the workers collected different tests and the whole group ended in an error.
    "f48f2e4d-8c7f-4a21-8528-7afc1ba97c23/x",
]


@pytest.mark.parametrize("draft_id", FORGED)
def test_a_forged_id_reaches_nothing(builder: SkillBuilder, draft_id: str) -> None:
    for name in ("agent_records/put", "skill_draft/../agent_records/put", "config:x"):
        other = GraphNode(id=name, type=NodeType.CONFIG, scope=GraphScope.LOCAL, attributes={"draft": {}}, updated_by="t")
        add_graph_node(other, TimeService())
    assert builder.load_draft(draft_id) is None
    assert builder.delete_draft(draft_id) is False
    assert get_graph_node("agent_records/put", GraphScope.LOCAL) is not None
    draft = SkillDraft()
    draft.draft_id = draft_id
    with pytest.raises(ValueError):
        builder.save_draft(draft)


def test_an_id_in_capitals_is_the_same_draft(builder: SkillBuilder) -> None:
    draft = SkillDraft()
    builder.save_draft(draft)
    loaded = builder.load_draft(draft.draft_id.upper())
    assert loaded is not None and loaded.draft_id == draft.draft_id


def test_a_draft_that_is_not_there_is_none_and_no_error(builder: SkillBuilder) -> None:
    assert builder.load_draft(str(uuid4())) is None
    assert builder.delete_draft(str(uuid4())) is False


def test_what_could_not_be_read_is_not_in_the_log(builder: SkillBuilder, caplog: pytest.LogCaptureFixture) -> None:
    """pydantic's error repeats what it was given."""
    draft_id = str(uuid4())
    node = GraphNode(
        id=f"skill_draft/{draft_id}",
        type=NodeType.CONFIG,
        scope=GraphScope.LOCAL,
        attributes={"skill_draft": True, "draft": {"client_secret": "never-in-a-log"}},
        updated_by="t",
    )
    add_graph_node(node, TimeService())
    with caplog.at_level("ERROR"):
        assert builder.load_draft(draft_id) is None
    assert "never-in-a-log" not in caplog.text and "ValidationError" in caplog.text


def test_the_log_does_not_repeat_a_forged_id(builder: SkillBuilder, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        builder.load_draft("../../etc/passwd\n[FAKE] forged log line")
    assert "etc/passwd" not in caplog.text and "forged log line" not in caplog.text
