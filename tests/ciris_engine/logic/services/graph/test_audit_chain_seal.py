"""The audit write on persist 62: persist says where the entry goes and seals it; the agent hashes and signs nothing."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterator

import pytest

import ciris_engine.logic.persistence.models.graph as graph_mod
from ciris_engine.logic.services.graph.audit_service import service as audit_module
from ciris_engine.logic.services.graph.audit_service.service import GraphAuditService, _next_chain_position
from ciris_engine.schemas.runtime.audit import AuditRequest
from tests.fixtures.composite_engine import CompositeEngine


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[CompositeEngine]:
    fake = CompositeEngine("agent-k")
    monkeypatch.setattr(graph_mod, "get_persist_engine", lambda: fake)
    yield fake


def _entry(n: int) -> AuditRequest:
    return AuditRequest(
        entry_id=f"e{n}",
        timestamp=datetime(2026, 12, 4, 12, 0, n, tzinfo=timezone.utc),
        entity_id="thing",
        event_type="system_event",
        actor="agent",
        details={"n": str(n)},
        outcome="success",
    )


def _write(entry: AuditRequest) -> Any:
    return object.__new__(GraphAuditService)._write_to_persist_chain(entry)


def test_persist_places_and_seals_the_entry(engine: CompositeEngine) -> None:
    first, second = _write(_entry(1)), _write(_entry(2))
    assert [first["sequence_number"], second["sequence_number"]] == [1, 2]
    assert second["previous_hash"] == first["entry_hash"], "the position came from persist, not from a cache"
    recorded = engine.audit_entries[0]
    assert recorded["actor_id"] == "agent-k", "persist set the actor; the agent sent it empty"
    assert recorded["entry_hash"] == first["entry_hash"] and recorded["signature"] == first["signature"]
    assert [c[0] for c in engine.sign_calls] == ["ciris.audit_entry.v1"] * 2


def test_every_entry_holds_a_value_that_nobody_can_try_words_against(engine: CompositeEngine) -> None:
    """An entry holds what the agent said, and its hash leaves in a shared trace: with every other field known, a short
    answer could be found from the hash by trying. The value is new for every entry, and only the log has it."""
    entry = _entry(1)
    answers = [_write(entry), _write(entry)]
    payloads = [json.loads(e["payload"]) for e in engine.audit_entries]
    values = [p.pop("nonce") for p in payloads]
    assert payloads[0] == payloads[1] and payloads[0]["details"] == {"n": "1"}
    assert len(set(values)) == 2 and all(re.fullmatch("[0-9a-f]{32}", v) for v in values)
    for value in values:
        assert value not in repr(answers) and value not in repr(entry), "it stays in the log"


def test_the_agent_keeps_no_chain_state_and_computes_no_hash() -> None:
    import inspect

    source = inspect.getsource(audit_module)
    for gone in ("_next_seq", "_last_entry_hash_b64", "audit_canonicalize_for_hash", "hashlib", "local_public_key_b64"):
        assert gone not in source, gone


@pytest.mark.parametrize("missing", ["audit_seal_entry", "audit_next_chain_position"])
def test_a_substrate_without_the_verbs_records_nothing(
    engine: CompositeEngine, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setattr(CompositeEngine, missing, None)
    with pytest.raises(RuntimeError, match="NOT recorded"):
        _write(_entry(1))
    assert engine.audit_entries == []


@pytest.mark.parametrize("field", ["signature", "entry_hash"])
def test_an_unsealed_entry_is_not_recorded(engine: CompositeEngine, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    sealed = CompositeEngine.audit_seal_entry

    def half(self: CompositeEngine, entry_json: str) -> str:
        return json.dumps({**json.loads(sealed(self, entry_json)), field: ""})

    monkeypatch.setattr(CompositeEngine, "audit_seal_entry", half)
    with pytest.raises(RuntimeError, match=f"no {field}"):
        _write(_entry(1))
    assert engine.audit_entries == []


def test_the_position_reader_reads_persists_shape(engine: CompositeEngine) -> None:
    # Persist answers in hex; an AuditEntry carries the hash as base64 of the 32 bytes, so that is what comes back.
    assert _next_chain_position(engine, "new-tenant") == (1, base64.b64encode(bytes(32)).decode())


@pytest.mark.parametrize(
    "answer",
    [None, 4, "not json", '{"next_sequence_number": 0, "prev_hash": "x"}', '{"next_sequence_number": 4}', '{"next_sequence_number": 4, "prev_hash": "abcd"}', '{"next_sequence_number": true, "prev_hash": "x"}', {"next_sequence_number": 4, "prev_hash": "x"}],
)
def test_an_unreadable_position_is_refused_not_guessed(answer: Any) -> None:
    class E:
        def audit_next_chain_position(self, tenant: str) -> Any:
            return answer

    with pytest.raises(RuntimeError, match="NOT recorded"):
        _next_chain_position(E(), "t")
