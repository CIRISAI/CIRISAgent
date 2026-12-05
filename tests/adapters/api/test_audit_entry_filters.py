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
