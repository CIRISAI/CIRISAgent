"""The audit chain write: persist reads the head, seals and records (server 0.6).

The agent builds the entry at persist's head and hands it to
`audit_seal_entry`, which sets the actor, fills the hash and signs with the
engine's one composite key. The agent computes no hash and signs nothing.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, List

import pytest

from ciris_engine.logic.persistence.models import graph
from ciris_engine.logic.services.graph.audit_service.service import GraphAuditService
from ciris_engine.schemas.runtime.audit import AuditRequest

HEAD_HEX = "ab" * 32


class FakeEngine:
    def __init__(self) -> None:
        self.sealed: List[dict] = []
        self.recorded: List[str] = []

    def audit_next_chain_position(self, tenant_id: str) -> str:
        return json.dumps({"next_sequence_number": 7, "prev_hash": HEAD_HEX})

    def audit_seal_entry(self, entry_json: str) -> str:
        entry = json.loads(entry_json)
        self.sealed.append(entry)
        return json.dumps({**entry, "actor_id": "urn:node", "entry_hash": "H", "signature": "S"})

    def audit_record_entry(self, entry_json: str) -> None:
        self.recorded.append(entry_json)


def _request() -> AuditRequest:
    return AuditRequest(
        entry_id="e1",
        timestamp=datetime(2026, 12, 2, tzinfo=timezone.utc),
        entity_id="thought-1",
        event_type="speak",
        actor="agent",
        details={"k": "v"},
        outcome="success",
    )


def test_the_entry_is_built_at_the_head_and_sealed_by_persist(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FakeEngine()
    monkeypatch.setattr(graph, "get_persist_engine", lambda: engine)

    result: Any = GraphAuditService._write_to_persist_chain(SimpleNamespace(), _request())  # type: ignore[arg-type]

    (entry,) = engine.sealed
    assert entry["sequence_number"] == 7
    assert base64.b64decode(entry["prev_hash"]) == bytes.fromhex(HEAD_HEX), "the hex head is carried as base64"
    assert entry["actor_id"] == "" and entry["entry_hash"] == "" and entry["signature"] == ""
    assert engine.recorded == [json.dumps({**entry, "actor_id": "urn:node", "entry_hash": "H", "signature": "S"})]
    assert result == {
        "sequence_number": 7,
        "entry_hash": "H",
        "previous_hash": entry["prev_hash"],
        "signature": "S",
        "signing_key_id": "urn:node",
    }


def test_no_engine_is_an_error_not_a_silent_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph, "get_persist_engine", lambda: None)
    with pytest.raises(RuntimeError, match="persist engine not wired"):
        GraphAuditService._write_to_persist_chain(SimpleNamespace(), _request())  # type: ignore[arg-type]
