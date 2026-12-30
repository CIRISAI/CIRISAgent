"""What the agent keeps goes into its records, and what is a place's own does not (CIRISAgent#840)."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, List

import pytest

from ciris_engine.logic.persistence._substrate import Conflict, Engine
from ciris_engine.logic.persistence.models import agent_graph, graph
from ciris_engine.logic.persistence.models.agent_graph import is_put, note_put, put_everything_again
from ciris_engine.logic.persistence.store_writes import store_writes
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.services.graph_core import GraphEdge, GraphNode, GraphScope, NodeType
from tests.fixtures.agent_records import EngineWithRecords

TIME = TimeService()


def _node(node_id: str, node_type: NodeType = NodeType.CONCEPT, **attributes: Any) -> GraphNode:
    return GraphNode(id=node_id, type=node_type, scope=GraphScope.LOCAL, attributes=attributes, updated_by="test")


def _edge(source: str, target: str, scope: GraphScope = GraphScope.LOCAL) -> GraphEdge:
    return GraphEdge(source=source, target=target, relationship="KNOWS", scope=scope)


def _attributes(node_id: str, scope: GraphScope = GraphScope.LOCAL) -> Any:
    node = graph.get_graph_node(node_id, scope)
    return None if node is None else node.attributes


class TestWriting:
    def test_a_memory_is_recorded_and_a_note_is_not(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds", kind="finch"), TIME)
        graph.add_graph_node(_node("metric_1", NodeType.TSDB_DATA, value=1), TIME)
        graph.add_graph_node(_node("config:database.path", NodeType.CONFIG, value="x"), TIME)

        assert list(records_engine.nodes) == [("LOCAL", "birds")]
        assert _attributes("birds")["kind"] == "finch"
        assert _attributes("metric_1")["value"] == 1, "it is in this place's graph all the same"

    def test_an_update_keeps_what_it_does_not_name(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds", kind="finch", seen=1), TIME)
        graph.add_graph_node(_node("birds", seen=2), TIME)

        assert records_engine.nodes[("LOCAL", "birds")]["attributes"] == {"kind": "finch", "seen": 2}

    @pytest.mark.parametrize("node_id", ["birds", "config:database.path"])
    def test_a_write_that_came_in_between_is_not_lost(self, records_engine: EngineWithRecords, node_id: str) -> None:
        """The words of another place are brought to the graph while the brain runs: a write is made over them, with
        what they changed. A note has no record, but two writers on one store have met since long before."""
        node_type = NodeType.CONFIG if node_id.startswith("config:") else NodeType.CONCEPT
        graph.add_graph_node(_node(node_id, node_type, seen=1), TIME)
        came = []

        def once(_: str) -> None:
            if not came:
                came.append(True)
                records_engine.write_elsewhere(node_id, "LOCAL", elsewhere="yes")

        records_engine.before_put = once
        graph.add_graph_node(_node(node_id, node_type, seen=2), TIME)

        assert came
        assert _attributes(node_id) == {"seen": 2, "elsewhere": "yes"}

    def test_a_node_that_never_stands_still_is_a_failed_write(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds", seen=1), TIME)
        records_engine.before_put = lambda node_id: records_engine.write_elsewhere(node_id, "LOCAL", again="yes")
        failed = store_writes.failed_in_a_row

        with pytest.raises(Conflict):
            graph.add_graph_node(_node("birds", seen=2), TIME)

        assert len(records_engine.puts) == 1 + graph.ATTEMPTS
        assert store_writes.failed_in_a_row == failed + 1

    def test_a_change_is_dated_after_what_it_changes(self, records_engine: EngineWithRecords) -> None:
        """Of one attribute the later word stands, in whichever place it was said. A clock that is behind, or a caller
        that hands over the time the thing happened, would lose to the older word."""
        ahead = datetime.now(timezone.utc) + timedelta(seconds=30)
        first = _node("birds", seen=1).model_copy(update={"updated_at": ahead - timedelta(hours=1)})
        graph.add_graph_node(first, TIME)
        old = _node("birds", seen=2).model_copy(update={"updated_at": ahead - timedelta(hours=2)})
        graph.add_graph_node(old, TIME)

        said = datetime.fromisoformat(records_engine.nodes[("LOCAL", "birds")]["updated_at"].replace("Z", "+00:00"))
        assert said > ahead - timedelta(hours=1)

    @pytest.mark.parametrize("reason, warns", [("agent_without_owner", False), ("too_large", True)])
    def test_without_a_record_it_is_still_remembered_here(
        self, records_engine: EngineWithRecords, caplog: pytest.LogCaptureFixture, reason: str, warns: bool
    ) -> None:
        records_engine.reason = reason
        with caplog.at_level(logging.DEBUG, logger=graph.__name__):
            graph.add_graph_node(_node("birds", kind="finch"), TIME)

        assert _attributes("birds")["kind"] == "finch"
        said = [r for r in caplog.records if reason in r.getMessage()]
        assert said and (said[0].levelno == logging.WARNING) is warns, "only what stays so is worth a warning"

    def test_the_consent_of_a_new_person_is_recorded_too(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("user/42", NodeType.USER, name="Ada"), TIME)

        assert ("LOCAL", "user/42") in records_engine.nodes
        assert ("LOCAL", "consent/42") in records_engine.nodes

    def test_with_a_wheel_that_keeps_no_records_nothing_changes(self, persist_engine: Engine) -> None:
        if graph.keeps_records(persist_engine):
            pytest.skip("this wheel keeps records")
        graph.add_graph_node(_node("birds", kind="finch"), TIME)
        graph.add_graph_edge(_edge("birds", "birds"))
        assert _attributes("birds")["kind"] == "finch"
        assert graph.delete_graph_node("birds", GraphScope.LOCAL) == 1
        assert put_everything_again().unfinished == "no records"


class TestForgetting:
    def test_a_memory_is_forgotten_everywhere_and_a_note_here(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds", kind="finch"), TIME)
        graph.add_graph_node(_node("metric_1", NodeType.TSDB_DATA, value=1), TIME)

        assert graph.delete_graph_node("birds", GraphScope.LOCAL) == 1
        assert graph.delete_graph_node("metric_1", GraphScope.LOCAL) == 1

        assert records_engine.forgotten == {("LOCAL", "birds")}
        assert _attributes("birds") is None and _attributes("metric_1") is None

    def test_what_is_not_here_can_have_a_record(self, records_engine: EngineWithRecords) -> None:
        """Its node was not brought to this graph yet: to forget it is still to be said to the other places."""
        records_engine.nodes[("LOCAL", "birds")] = {}
        assert graph.delete_graph_node("birds", GraphScope.LOCAL) == 1
        assert graph.delete_graph_node("nothing", GraphScope.LOCAL) == 0


class TestEdges:
    def test_an_edge_is_recorded_where_both_its_ends_are(self, records_engine: EngineWithRecords) -> None:
        for node in (_node("birds"), _node("trees"), _node("metric_1", NodeType.TSDB_DATA)):
            graph.add_graph_node(node, TIME)

        graph.add_graph_edge(_edge("birds", "trees"))
        graph.add_graph_edge(_edge("birds", "metric_1"))
        # No node has this name; it says itself that it is nobody's note.
        graph.add_graph_edge(_edge("birds", "agent_identity"))
        graph.add_graph_edge(_edge("birds", "startup_2026-12-26T01:02:03+00:00"))

        assert sorted(records_engine.edges) == ["birds->agent_identity->KNOWS", "birds->trees->KNOWS"]

    def test_an_end_can_be_in_another_scope(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds"), TIME)
        note = _node("metric_1", NodeType.TSDB_DATA).model_copy(update={"scope": GraphScope.COMMUNITY})
        graph.add_graph_node(note, TIME)

        graph.add_graph_edge(_edge("birds", "birds", GraphScope.IDENTITY))
        graph.add_graph_edge(_edge("birds", "metric_1", GraphScope.IDENTITY))

        assert list(records_engine.edges) == ["birds->birds->KNOWS"]

    def test_nothing_is_linked_to_what_was_forgotten(self, records_engine: EngineWithRecords) -> None:
        graph.add_graph_node(_node("birds"), TIME)
        graph.add_graph_node(_node("trees"), TIME)
        graph.delete_graph_node("trees", GraphScope.LOCAL)

        with pytest.raises(ValueError, match="forgotten"):
            graph.add_graph_edge(_edge("birds", "trees"))
        assert graph.get_edges_for_node("birds", GraphScope.LOCAL) == []


class TestPuttingAgain:
    """What was written while no record could be made is recorded once one can."""

    @pytest.fixture
    def written_before(self, records_engine: EngineWithRecords) -> EngineWithRecords:
        """A store that a brain filled before there were records."""
        records_engine.reason = "agent_without_owner"
        for i in range(120):  # more than a page
            graph.add_graph_node(_node(f"memory_{i:03d}", number=i), TIME)
        graph.add_graph_node(_node("consent/42", NodeType.CONSENT, stream="partnered"), TIME)
        graph.add_graph_node(_node("metric_1", NodeType.TSDB_DATA, value=1), TIME)
        graph.add_graph_edge(_edge("memory_000", "memory_001"))
        graph.add_graph_edge(_edge("memory_000", "metric_1"))
        assert not records_engine.nodes and not records_engine.edges
        records_engine.reason = None
        records_engine.puts.clear()
        return records_engine

    def test_everything_the_agent_keeps_is_put_as_it_was_written(self, written_before: EngineWithRecords) -> None:
        stored = graph.get_graph_node("memory_007", GraphScope.LOCAL)
        put = put_everything_again()

        assert (put.nodes, put.edges, put.failed, put.unfinished) == (121, 1, 0, None)
        assert len(written_before.puts) == 121, "each once"
        assert ("LOCAL", "consent/42") in written_before.nodes
        assert ("LOCAL", "metric_1") not in written_before.nodes
        recorded = written_before.nodes[("LOCAL", "memory_007")]
        assert recorded["attributes"] == {"number": 7}
        # The time it was said is what stands it against what the other places say of the same node.
        assert stored is not None and recorded["updated_at"][:23] == str(stored.updated_at.isoformat())[:23]  # type: ignore[union-attr]

    def test_a_node_that_changes_meanwhile_is_read_again(self, written_before: EngineWithRecords) -> None:
        came = []

        def once(node_id: str) -> None:
            if node_id == "memory_007" and not came:
                came.append(True)
                written_before.write_elsewhere(node_id, "LOCAL", elsewhere="yes")

        written_before.before_put = once
        put = put_everything_again()

        assert put.unfinished is None and put.failed == 0
        assert written_before.nodes[("LOCAL", "memory_007")]["attributes"] == {"number": 7, "elsewhere": "yes"}
        assert put.changed >= 1, "whoever holds what it read before is to read it again"

    def test_it_ends_at_a_reason_that_holds_for_all(self, written_before: EngineWithRecords) -> None:
        written_before.reason = "key_record_ended"
        put = put_everything_again()

        assert (put.nodes, put.unfinished) == (0, "key_record_ended")
        assert len(written_before.puts) == 1

    def test_one_that_cannot_have_a_record_does_not_end_it(self, written_before: EngineWithRecords) -> None:
        written_before.reasons["memory_007"] = "too_large"
        put = put_everything_again()

        assert put.unfinished is None and put.nodes == 121
        assert ("LOCAL", "memory_007") not in written_before.nodes
        assert ("LOCAL", "memory_008") in written_before.nodes

    def test_who_the_agent_is_goes_first_and_it_rests_after_each(self, written_before: EngineWithRecords) -> None:
        """A phone does this beside a call, and an owner who stops it half-way has the agreements in the other place."""
        rests: List[float] = []
        put_everything_again(rest=rests.append)
        assert written_before.puts[0] == "consent/42"
        assert len(rests) == 121 and all(0 < rest <= 2 for rest in rests)

    def test_it_is_written_down_that_it_was_done(self, written_before: EngineWithRecords) -> None:
        assert not is_put("agent-1")
        note_put("agent-1")
        assert is_put("agent-1") and not is_put("agent-2")
        assert not written_before.nodes, "a note of this place's: another one has put nothing"
        assert "version" not in _attributes("agent_records/put"), "the app reads a number there, or no page at all"

    def test_an_update_puts_it_once_more(
        self, records_engine: EngineWithRecords, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A new version can keep what the one before took for a note."""
        note_put("agent-1")
        monkeypatch.setattr(agent_graph, "CIRIS_VERSION", "99.0.0")
        assert not is_put("agent-1")

    @pytest.mark.parametrize("reason, again", [("key_record_ended", True), ("too_large", False)])
    def test_after_something_stayed_out_everything_is_put_again(
        self, records_engine: EngineWithRecords, reason: str, again: bool
    ) -> None:
        note_put("agent-1")
        graph.add_graph_node(_node("trees"), TIME)
        assert is_put("agent-1")
        records_engine.reason = reason
        graph.add_graph_node(_node("birds"), TIME)
        assert is_put("agent-1") is not again, "one that is too large will be so the next time"

    def test_an_edge_to_what_was_forgotten_puts_nothing_again(self, records_engine: EngineWithRecords) -> None:
        note_put("agent-1")
        graph.add_graph_node(_node("birds"), TIME)
        graph.add_graph_node(_node("trees"), TIME)
        graph.delete_graph_node("trees", GraphScope.LOCAL)
        with pytest.raises(ValueError, match="forgotten"):
            graph.add_graph_edge(_edge("birds", "trees"))
        assert is_put("agent-1")

    def test_it_can_be_stopped(self, written_before: EngineWithRecords) -> None:
        put = put_everything_again(stop=lambda: len(written_before.puts) >= 3)

        assert put.unfinished == "stopped"
        assert len(written_before.puts) == 3

    def test_one_bad_node_is_passed_over_and_a_bad_store_is_not(self, written_before: EngineWithRecords) -> None:
        def fails(node_id: str) -> None:
            if node_id == "memory_007" or written_before.reason == "broken":
                raise RuntimeError("the store")

        written_before.before_put = fails
        put = put_everything_again()
        assert (put.failed, put.nodes, put.unfinished) == (1, 120, None)

        written_before.reason = "broken"
        put = put_everything_again()
        assert put.unfinished == "failing" and put.failed < 30
