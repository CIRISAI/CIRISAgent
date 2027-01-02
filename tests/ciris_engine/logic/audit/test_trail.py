"""The audit trail is in one place, the signed chain of the store: written there once, and read back from there."""

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes import audit as routes
from ciris_engine.logic.audit import trail
from ciris_engine.logic.persistence.db.paging import rows_of
from ciris_engine.logic.services.graph.audit_service import GraphAuditService
from ciris_engine.schemas.audit.core import EventPayload, chain_kind
from ciris_engine.schemas.runtime.audit import AuditActionContext
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.graph.audit import AuditEventData, AuditQuery

OWNER = "urn:ietf:params:oauth:ckt:sha-256:U60FN4RGO"


class Clock:
    """Goes on by a second with every look at it. It starts after the store's key was made: an older entry is not one
    that this key could have signed."""

    def __init__(self) -> None:
        self.start = self.at = datetime.now(timezone.utc)

    def now(self) -> datetime:
        self.at += timedelta(seconds=1)
        return self.at


@pytest.fixture
def service(persist_engine: Any, monkeypatch: pytest.MonkeyPatch) -> GraphAuditService:
    monkeypatch.setenv("CIRIS_AGENT_ID", "the-agent")
    return GraphAuditService(memory_bus=object(), time_service=Clock())  # type: ignore[arg-type]


@pytest.fixture
def ask(service: GraphAuditService) -> Any:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(audit_service=service)))

    async def asked(**filters: Any) -> Any:
        nothing: Dict[str, Any] = dict.fromkeys(
            ("start_time", "end_time", "actor", "event_type", "entity_id", "search", "severity", "outcome")
        )
        return (await routes.query_audit_entries(request, None, **{**nothing, "limit": 100, "offset": 0, **filters})).data  # type: ignore[arg-type]

    asked.request = request  # type: ignore[attr-defined]
    return asked


async def _speak(service: GraphAuditService, words: str = "Hello") -> Any:
    about = AuditActionContext(
        thought_id="th1", task_id="ta1", handler_name="SpeakHandler", parameters={"content": words}
    )
    return await service.log_action(HandlerActionType.SPEAK, about, outcome="success")


async def _stop(service: GraphAuditService) -> Any:
    stopped = AuditEventData(
        entity_id="runtime",
        actor=OWNER,
        outcome="success",
        severity="warning",
        action="agent_stopped_by_owner",
        resource="agent",
        reason="asked for it",
        metadata={"from": "phone"},
    )
    return await service.log_event("agent_stopped_by_owner", stopped)


@pytest.mark.asyncio
async def test_every_entry_is_there_once_with_who_did_what(service: GraphAuditService, ask: Any) -> None:
    """Until 3.1.6 an action was listed twice: as the chain's row, whose kind was its name, and as the graph's node. A
    stop by the owner (0.6 end-to-end run) named nobody, or the key that had sealed it."""
    spoken, stopped = await _speak(service), await _stop(service)
    found = await ask()
    assert found.total == 2
    last, first = found.entries
    assert (first.id, first.action, first.actor) == (spoken.entry_id, "speak", "SpeakHandler")
    assert first.context.entity_id == "th1" and first.context.outcome == "success" and first.context.description is None
    assert first.context.metadata == {
        "handler_name": "SpeakHandler", "thought_id": "th1", "task_id": "ta1", "severity": "low", "content": "Hello",
    }  # fmt: skip
    assert (last.id, last.action, last.actor) == (stopped.entry_id, "agent_stopped_by_owner", OWNER)
    assert last.context.entity_id == "runtime" and last.context.description == "asked for it"
    assert last.context.metadata == {"resource": "agent", "severity": "warning", "from": "phone"}
    assert [e.integrity_valid for e in found.entries] == [True, True]
    assert last.signature == stopped.signature and last.hash_chain == stopped.previous_hash


@pytest.mark.asyncio
async def test_a_tool_is_one_row_with_its_plain_name(service: GraphAuditService, ask: Any) -> None:
    """CIRISClient#753: "turn on the lamp" on 3.1.4 showed two rows, "Unknown Tool" and one whose name had the
    quotation marks of its JSON around it. The app draws a tool's row from `tool_name` and `tool_adapter`."""
    from ciris_engine.logic.infrastructure.handlers.shared_helpers import extract_audit_parameters
    from ciris_engine.schemas.actions.parameters import ToolParams

    lamp = ToolParams(name="ha_device_control", parameters={"entity_id": "light.living_room", "action": "turn_on"})
    about = AuditActionContext(
        thought_id="th1",
        task_id="ta1",
        handler_name="ToolHandler",
        parameters=extract_audit_parameters(HandlerActionType.TOOL, lamp),
    )
    done = await service.log_action(HandlerActionType.TOOL, about, outcome="success")

    found = await ask()
    assert [entry.id for entry in found.entries] == [done.entry_id]
    row = found.entries[0]
    assert (row.action, row.context.outcome) == ("tool", "success")
    assert row.context.metadata["tool_name"] == "ha_device_control"
    assert row.context.metadata["tool_adapter"] == "home_assistant"
    assert json.loads(row.context.metadata["tool_parameters"]) == lamp.parameters


@pytest.mark.asyncio
async def test_an_event_by_its_plain_payload(service: GraphAuditService, ask: Any) -> None:
    await service.log_event("agent_configured", EventPayload(action="configure", user_id="u1", service_name="setup"))
    (entry,) = (await ask()).entries
    assert (entry.action, entry.actor, entry.context.entity_id) == ("agent_configured", "setup", "u1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, found",
    [
        ({}, ["agent_stopped_by_owner", "speak"]),
        ({"event_type": "speak"}, ["speak"]),
        ({"event_type": "handler_action_speak"}, ["speak"]),
        ({"event_type": "system_event"}, ["agent_stopped_by_owner"]),
        ({"event_type": "agent_stopped"}, []),
        ({"actor": OWNER}, ["agent_stopped_by_owner"]),
        ({"entity_id": "runtime"}, ["agent_stopped_by_owner"]),
        ({"severity": "low"}, ["speak"]),
        ({"outcome": "failure"}, []),
        ({"search": "HELLO"}, ["speak"]),
        ({"search": "phone"}, ["agent_stopped_by_owner"]),
        ({"start_time": 2}, ["agent_stopped_by_owner"]),
        ({"end_time": 1}, ["speak"]),
    ],
)
async def test_what_is_asked_for(service: GraphAuditService, ask: Any, asked: Dict[str, Any], found: List[str]) -> None:
    await _speak(service), await _stop(service)
    start = service._clock.start  # type: ignore[attr-defined]
    asked = {k: start + timedelta(seconds=v) if k.endswith("_time") else v for k, v in asked.items()}
    assert [e.action for e in (await ask(**asked)).entries] == found


@pytest.mark.asyncio
async def test_page_after_page_to_the_last_entry(
    service: GraphAuditService, ask: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list ended after three pages, however long the trail was. The app asks on while `total` says there is more."""
    monkeypatch.setattr(trail, "rows_of", partial(rows_of, at_once=3))
    for n in range(8):
        await _speak(service, f"word {n}")
    for filters in ({}, {"event_type": "speak"}):
        said, offset = [], 0
        while True:
            page = await ask(limit=2, offset=offset, **filters)
            said += [e.context.metadata["content"] for e in page.entries]
            offset += 2
            if offset >= page.total:
                break
        assert said == [f"word {n}" for n in reversed(range(8))], filters
    assert (await ask(limit=2)).total == 8


@pytest.mark.asyncio
async def test_one_entry_with_its_place(service: GraphAuditService, ask: Any) -> None:
    written = [await _speak(service, str(n)) for n in range(3)]
    found = (await routes.get_audit_entry(ask.request, None, written[1].entry_id, True)).data  # type: ignore[arg-type]
    assert found.chain_position == written[1].sequence_number == 2
    assert (found.previous_entry_id, found.next_entry_id) == (written[0].entry_id, written[2].entry_id)
    assert found.entry.integrity_valid is True and found.verification and found.verification.hash_chain_valid is True
    with pytest.raises(HTTPException) as refused:
        await routes.get_audit_entry(ask.request, None, "nobody", False)  # type: ignore[arg-type]
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_the_export_is_the_entries_themselves(
    service: GraphAuditService, ask: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It answered with the name of a file on the computer the agent runs on; `json` failed, and more than 1000
    entries gave a link to nothing."""
    await _speak(service, 'a "quoted", word\nand a line'), await _stop(service)

    async def export(format: str, whole_chain: bool = False) -> Any:
        return (await routes.export_audit_data(ask.request, None, None, None, format, whole_chain)).data  # type: ignore[arg-type]

    listed = [e.id for e in (await ask()).entries]
    as_json = await export("json")
    assert as_json.total_entries == 2 and [e["id"] for e in json.loads(as_json.export_data)] == listed
    lines = [json.loads(line) for line in (await export("jsonl", True)).export_data.split("\n")]
    assert [e["id"] for e in lines[:2]] == listed
    assert lines[2]["_verification"]["verified"] is True and lines[2]["_verification"]["total_entries"] == 2
    table = list(csv.DictReader(io.StringIO((await export("csv")).export_data)))
    assert [row["id"] for row in table] == listed
    assert json.loads(table[1]["details"])["content"] == 'a "quoted", word\nand a line'
    monkeypatch.setattr(routes, "_MOST_EXPORTED", 1)
    assert (await export("json")).total_entries == 1


@pytest.mark.asyncio
async def test_the_engines_own_readers_get_the_same(service: GraphAuditService) -> None:
    await _speak(service), await _stop(service)
    (spoken,) = await service.query_audit_trail(AuditQuery(event_type="handler_action_speak"))
    assert spoken.context.additional_data and spoken.context.additional_data["content"] == "Hello"
    assert spoken.context.service_name == "SpeakHandler" and spoken.context.correlation_id == spoken.id
    (stopped,) = await service.query_events(event_type="agent_stopped_by_owner")
    assert (stopped.originator_id, stopped.target_id) == (OWNER, "runtime")


@pytest.mark.asyncio
async def test_nothing_goes_into_the_graph_and_no_file_is_written(
    service: GraphAuditService, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry was kept four times: in the chain, as a node, in a cache and in `audit_logs.jsonl`, which grew for
    ever. The memory bus here has no way to take a node."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ciris_engine.logic.utils.path_resolution.get_data_dir", lambda: tmp_path)
    await service.start()
    await _speak(service)
    await service.stop()
    assert list(tmp_path.iterdir()) == []
    assert [e.action for e in trail.read(AuditQuery()).entries] == ["audit_service_shutdown", "speak"]


@pytest.mark.asyncio
async def test_what_cannot_be_written_is_an_error(service: GraphAuditService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: None)
    with pytest.raises(RuntimeError, match="critical audit trail failure"):
        await _speak(service)
    with pytest.raises(RuntimeError, match="Failed to create audit entry for event agent_stopped_by_owner"):
        await _stop(service)
    assert trail.read(AuditQuery()).entries == []
    report = await service.verify_audit_integrity()
    assert not report.verified and "the store is not open" in report.errors[0]


@pytest.mark.asyncio
async def test_many_at_once_make_one_chain(service: GraphAuditService) -> None:
    import asyncio

    written = await asyncio.gather(*(_speak(service, str(n)) for n in range(12)))
    assert sorted(w.sequence_number for w in written) == list(range(1, 13))
    report = await service.verify_audit_integrity()
    assert report.verified and report.total_entries == 12


@pytest.mark.asyncio
async def test_a_chain_that_cannot_be_read_says_so_and_shows_nothing(
    caplog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def audit_list_entries(self, *_: Any) -> str:
            raise RuntimeError("no such thing")

        def audit_next_chain_position(self, *_: Any) -> str:
            return '{"next_sequence_number": 4}'

    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", Broken)
    assert trail.read(AuditQuery()).entries == []
    assert "the audit chain could not be read: RuntimeError: no such thing" in caplog.text


def test_the_chain_files_every_event_under_a_kind_it_knows() -> None:
    assert chain_kind("speak") == chain_kind("handler_action_speak") == "handler_action_speak"
    assert chain_kind("security_event") == "security_event"
    assert chain_kind("agent_stopped_by_owner") == "system_event"


@pytest.mark.asyncio
async def test_the_numbers_it_gives(service: GraphAuditService) -> None:
    await service.start()
    await _speak(service), await service.log_event("consent_check", AuditEventData())
    metrics = await service.get_metrics()
    assert metrics["audit_events_total"] == 2 and metrics["audit_compliance_checks"] == 1
    assert metrics["audit_uptime_seconds"] > 0
    assert service.get_capabilities().service_name == "GraphAuditService" and service.get_node_type() == "AUDIT"
    assert await service.is_healthy()


@pytest.mark.asyncio
async def test_only_the_newest_entries_are_checked_when_that_is_asked(service: GraphAuditService) -> None:
    for _ in range(6):
        await _speak(service)
    assert trail.walk_through() == trail.Walked(6, None)
    assert trail.walk_through(4) == trail.Walked(4, None)
    assert trail.walk_through(100) == trail.Walked(6, None)


class _AWalkThatPassesAnEntry:
    """A store that counts six entries, walks five of them and has no complaint: what a walk looks like that passed an
    entry it could not read (named by Persist for the chain's last entry on the store of 64.0.0)."""

    def audit_next_chain_position(self, tenant_id: str) -> str:
        return json.dumps({"next_sequence_number": 7})

    def audit_verify_chain(self, tenant_id: str, from_sequence: int, to_sequence: int) -> str:
        self.asked = (from_sequence, to_sequence)
        return json.dumps({"outcome": {"outcome": "ok"}, "entries_walked": to_sequence - from_sequence})


def test_a_walk_that_found_fewer_entries_than_the_store_counts_is_a_break(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _AWalkThatPassesAnEntry()
    monkeypatch.setattr(trail.graph, "get_persist_engine", lambda: store)
    assert trail.walk_through() == trail.Walked(5, "sequence_gap: 5 of the entries 1 to 6 were found")
    assert store.asked == (1, 6)  # to the end the store counts, not to the newest entry a list shows
    assert trail.walk_through(2) == trail.Walked(1, "sequence_gap: 1 of the entries 5 to 6 were found")
