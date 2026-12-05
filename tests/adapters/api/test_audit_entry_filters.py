"""The audit list's filters apply to every source (0.6 end-to-end run: event_type and search filtered nothing)."""

from datetime import datetime, timezone

from ciris_engine.logic.adapters.api.routes.audit import AuditEntryResponse, _entry_matches
from ciris_engine.schemas.api.audit import AuditContext

OWNER = "urn:ietf:params:oauth:ckt:sha-256:U60FN4RGO"
NONE = dict(actor=None, event_type=None, entity_id=None, search=None, severity=None, outcome=None)


def _chain_entry(event_type: str) -> AuditEntryResponse:
    """As the chain source gives it: the stored kind as the action, the event inside the description's JSON."""
    description = (
        '{"actor":"%s","details":{"action":"%s","severity":"info","outcome":"success"},"event_type":"%s"}'
        % (OWNER, event_type, event_type)
    )
    return AuditEntryResponse(
        id="1",
        action="system_event",
        actor="agent-key",
        timestamp=datetime(2026, 12, 5, tzinfo=timezone.utc),
        context=AuditContext(entity_id="runtime", description=description, outcome="success"),
        signature="AAAAagent_resumed_by_owner",
    )


def _passes(entry: AuditEntryResponse, **filters: str) -> bool:
    return _entry_matches(entry, **{**NONE, **filters})


def test_no_filter_passes_everything() -> None:
    assert _passes(_chain_entry("agent_stopped_by_owner"))


def test_event_type_finds_a_chain_entry_and_only_that_type() -> None:
    stop = _chain_entry("agent_stopped_by_owner")
    assert _passes(stop, event_type="agent_stopped_by_owner")
    assert _passes(stop, event_type="system_event")
    assert not _passes(stop, event_type="agent_resumed_by_owner")
    assert not _passes(stop, event_type="agent_stopped")  # a whole value, not a prefix


def test_the_other_filters() -> None:
    stop = _chain_entry("agent_stopped_by_owner")
    assert _passes(stop, actor=OWNER) and _passes(stop, actor="agent-key") and not _passes(stop, actor="someone")
    assert _passes(stop, entity_id="runtime") and not _passes(stop, entity_id="other")
    assert _passes(stop, outcome="success") and not _passes(stop, outcome="failure")
    assert _passes(stop, severity="info") and not _passes(stop, severity="error")
    assert _passes(stop, search="STOPPED_by") and not _passes(stop, search="resumed")  # the signature is not searched


def test_a_graph_entry_and_its_chain_twin_are_listed_once() -> None:
    """0.6 run: every event was listed twice: the chain row (id X, kind "system_event") and the graph node (id
    "audit_X", the event's own name). The timestamp key could not match them; the id does."""
    import asyncio

    from ciris_engine.logic.adapters.api.routes.audit import _merge_audit_sources
    from ciris_engine.schemas.services.nodes import AuditEntry, AuditEntryContext

    ts = datetime(2026, 12, 5, 4, 51, 22, tzinfo=timezone.utc)
    chain_row = {
        "event_id": "59f5e8f5-bf95",
        "event_timestamp": ts.isoformat(),
        "event_type": "system_event",
        "originator_id": OWNER,
        "signature": "z1EW",
    }
    from ciris_engine.schemas.services.graph_core import GraphScope

    graph = AuditEntry(
        id="audit_59f5e8f5-bf95",
        scope=GraphScope.LOCAL,
        attributes={},
        action="agent_resumed_by_owner",
        actor=OWNER,
        timestamp=ts,
        context=AuditEntryContext(service_name="GraphAuditService", additional_data={"event_type": "agent_resumed_by_owner"}),
    )
    merged = asyncio.run(_merge_audit_sources([graph], [chain_row], []))
    assert len(merged) == 1
    assert merged[0].action == "agent_resumed_by_owner"
    assert set(merged[0].storage_sources) == {"graph", "sqlite"}
