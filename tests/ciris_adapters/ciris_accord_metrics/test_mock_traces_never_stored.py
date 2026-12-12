"""Mock-LLM traces never enter the store (CIRISAgent#1244, Codex P1).

Turning the transport off while the mock runs is not enough: a trace kept in the store can be shared later, for
example after a restart on a real LLM. So a mock-LLM trace is written to the local copy and to nothing else.

On server 0.6 the LensClient keeps a trace through the host engine's ``keep_trace_local`` and answers
``path: "local" | "host" | "host_declined"``. Under the mock LLM, and for a harness's full_traces instance, the
adapter hands the LensClient ``MockLocalOnlyEngine`` in place of the engine; the LensClient cannot keep through it
(``host_declined``), so the trace is written to the local copy (``<dir>/<instance>/trace-NNNNNNNN.json``) and no
row is kept. ``receive_and_persist``, which this file used to watch, is not called on 0.6.

What is observed: the store itself, read back (``trace_events`` rows of the fixture's own database and the
engine's ``get_trace_detail``), and the local copy file on disk. Real persist Engine and real LensClient; no node,
no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, MockLocalOnlyEngine

lens_core = pytest.importorskip("ciris_server")

#: The store's refusal of a trace whose members its vendored trace format does not list.
FORMAT_REFUSAL = "schema_trace_format_violation"


@pytest.fixture(autouse=True)
def capture_is_on(monkeypatch):
    """The node's traces.capture row says on: what these tests are about is where a captured trace may go."""
    from ciris_engine.logic.services.governance.consent import trace_sharing
    from ciris_engine.schemas.consent.trace_sharing import CaptureSwitch

    monkeypatch.setattr(trace_sharing, "capture_switch", lambda: CaptureSwitch.ON)


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    import ciris_engine.logic.persistence.models.graph as graph_mod
    import ciris_engine.logic.runtime.edge_runtime as edge_mod
    from ciris_engine.logic.persistence._substrate import Engine, reset_engine  # type: ignore[import-untyped]
    from ciris_engine.logic.persistence.models.graph import set_persist_engine

    (tmp_path / "s.seed").write_bytes(os.urandom(32))
    (tmp_path / "p.seed").write_bytes(os.urandom(32))
    prior = graph_mod._engine, graph_mod._engine_dsn
    reset_engine()
    dsn = f"sqlite:///{tmp_path}/t.db"
    real = Engine(
        dsn,
        "test-key",
        local_key_id="test-key",
        local_key_path=str(tmp_path / "s.seed"),
        local_pqc_key_id="test-key",
        local_pqc_key_path=str(tmp_path / "p.seed"),
    )
    real.register_self_federation_key("agent")
    store = _Store(real, tmp_path / "t.db")
    set_persist_engine(real, dsn=dsn)
    monkeypatch.setattr(edge_mod, "get_federation_address", lambda: None)
    try:
        yield store
    finally:
        graph_mod._engine, graph_mod._engine_dsn = prior


class _Store:
    """The store, read back. The engine the adapter uses is the real one, unwrapped: a Python wrapper around it
    is exactly what makes the LensClient keep nothing, so a recording wrapper here would hide a real keep."""

    def __init__(self, engine: Any, db: Path) -> None:
        self.engine = engine
        self._db = db

    def rows(self, trace_id: str) -> int:
        """trace_events rows the store holds for this trace."""
        with sqlite3.connect(self._db) as conn:
            columns = {row[1] for row in conn.execute("pragma table_info(trace_events)")}
            keys = [c for c in ("trace_id", "thought_id") if c in columns]
            assert keys, f"trace_events has no trace_id or thought_id column: {sorted(columns)}"
            where = " or ".join(f"{c} = ?" for c in keys)
            (count,) = conn.execute(f"select count(*) from trace_events where {where}", [trace_id] * len(keys)).fetchone()
        return int(count)

    def holds(self, trace_id: str) -> bool:
        return self.rows(trace_id) > 0 or self.engine.get_trace_detail(trace_id) is not None

    def total(self) -> int:
        with sqlite3.connect(self._db) as conn:
            (count,) = conn.execute("select count(*) from trace_events").fetchone()
        return int(count)


def _copies(tee: Path, instance: str) -> List[Dict[str, Any]]:
    """The local copy's trace objects for one adapter instance (one trace per file on 0.6)."""
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((tee / instance).glob("trace-*.json"))]


def _feed(service: AccordMetricsService, thought_id: str) -> Optional[str]:
    """Feed one thought's two events. Returns the store's refusal text when it refused the seal, else None."""
    for event_type in ("THOUGHT_START", "ACTION_RESULT"):
        event = {"event_type": event_type, "thought_id": thought_id, "round_number": 1, "execution_success": True}
        try:
            asyncio.run(service._process_single_event(event))
        except RuntimeError as exc:
            if FORMAT_REFUSAL not in str(exc):
                raise
            return str(exc)
    return None


def _stored_or_skip(store: _Store, thought_id: str, refusal: Optional[str], why: str) -> None:
    """A real-LLM trace at a storable level is kept. The one case that cannot be read on a wheel is named."""
    if refusal is not None:
        assert not store.holds(thought_id)
        pytest.skip(
            f"{why}: not observable on this ciris-server wheel. Its persist ({_persist_version()}) vendors a "
            "trace_format 4.0.0 without the section 8 members (ActionResultData: call_manifest_digests, "
            "manifest_digest_alg, task_manifests_digest, task_policy_digests, task_thought_ids, "
            "task_thought_manifests, thought_manifests_digest; ConscienceResultData: verdict_read_calls, "
            f"verdict_read_stages), so the store refuses every trace this agent seals: {refusal[:200]}"
        )
    assert store.holds(thought_id), why


def _persist_version() -> str:
    import ciris_server

    raw = getattr(ciris_server, "persist_version", None)
    return str(raw() if callable(raw) else raw)


def _seal_one(thought_id: str, tee: Path) -> "tuple[AccordMetricsService, Optional[str]]":
    service = AccordMetricsService(
        config={"trace_level": "detailed", "consent_given": True, "local_copy_dir": str(tee), "adapter_id": thought_id}
    )
    service._lens = service._build_lens_client()
    return service, _feed(service, thought_id)


@pytest.mark.xfail(strict=True, reason="CIRISAgent#1412: server 0.6 refuses a mock trace at capture (trace_mock_llm_refused) instead of host_declined; the local copy is not written on this path")
def test_mock_trace_is_in_the_local_copy_and_never_stored_and_a_real_restart_finds_nothing(
    engine: _Store, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    tee = tmp_path / "tee"

    # 1. Mock-LLM run: sealed, written to the local copy, and no row in the store.
    request.getfixturevalue("mock_llm_mode")
    mock, refusal = _seal_one("th_mock_1", tee)
    assert refusal is None, "a mock trace must not reach the store's format check at all"
    assert mock._lens_local_only is True and mock._traces_completed == 1
    copies = _copies(tee, "th_mock_1")
    assert [c["trace_id"] for c in copies] == ["th_mock_1"], "the local copy is the allowed sink and must hold it"
    assert {c["event_type"] for c in copies[0]["components"]} == {"THOUGHT_START", "ACTION_RESULT"}
    assert not engine.holds("th_mock_1") and engine.total() == 0, "a mock trace reached the store"

    # 2. "Restart" on a real LLM against the same store: the real trace is kept, and the mock trace is still
    #    absent, so nothing of the mock run can ever be shared.
    from ciris_engine.logic.utils import mock_llm_guard

    os.environ.pop("CIRIS_MOCK_LLM", None)
    mock_llm_guard._reset_for_tests()
    assert not mock_llm_guard.is_mock_llm_active()
    real, refusal = _seal_one("th_real_1", tee)
    assert real._lens_local_only is False
    assert [c["trace_id"] for c in _copies(tee, "th_real_1")] == ["th_real_1"]
    assert not engine.holds("th_mock_1")
    _stored_or_skip(engine, "th_real_1", refusal, "a real-LLM trace must still be kept")
    assert not engine.holds("th_mock_1")
    assert engine.total() == engine.rows("th_real_1"), "the store holds the real trace's rows and no others"


@pytest.mark.xfail(strict=True, reason="CIRISAgent#1412: server 0.6 refuses a mock trace at capture (trace_mock_llm_refused) instead of host_declined; the local copy is not written on this path")
def test_a_late_mock_latch_rebuilds_the_client_as_local_only(engine: _Store, tmp_path: Path, real_llm_mode: None) -> None:
    tee = tmp_path / "tee"
    service = AccordMetricsService(
        config={"trace_level": "detailed", "consent_given": True, "local_copy_dir": str(tee), "adapter_id": "th_late"}
    )
    service._lens = service._build_lens_client()
    assert service._lens_local_only is False

    from ciris_engine.logic.utils.mock_llm_guard import mark_mock_llm_active

    mark_mock_llm_active("test-late")
    assert _feed(service, "th_late") is None
    assert service._lens_local_only is True
    assert [c["trace_id"] for c in _copies(tee, "th_late")] == ["th_late"]
    assert not engine.holds("th_late") and engine.total() == 0


def test_the_lens_client_keeps_nothing_through_the_wrapper(engine: _Store) -> None:
    """Why the wrapper works on 0.6: the LensClient keeps a trace through the host engine's ``keep_trace_local``,
    and the wrapper has none to give (the persist Engine does not expose one to Python). If a persist ever does,
    the wrapper would hand it over and a mock trace would be kept: this fails first."""
    wrapped = MockLocalOnlyEngine(engine.engine)
    assert not hasattr(wrapped, "keep_trace_local")
    assert wrapped.local_key_id() == engine.engine.local_key_id()


def test_wrapper_delegates_everything_but_persist() -> None:
    class _Inner:
        def local_key_id(self) -> str:
            return "k"

        def receive_and_persist(self, *_: Any, **__: Any) -> Dict[str, int]:
            raise AssertionError("mock traces must not reach the store")

    wrapped = MockLocalOnlyEngine(_Inner())
    assert wrapped.local_key_id() == "k"
    assert wrapped.receive_and_persist(b"{}")["trace_events_inserted"] == 0


def _full_instance(thought_id: str, tee: "Path | None") -> "tuple[AccordMetricsService, Optional[str]]":
    config: Dict[str, Any] = {"trace_level": "full_traces", "consent_given": True, "adapter_id": thought_id}
    if tee is not None:
        config["local_copy_dir"] = str(tee)
    service = AccordMetricsService(config=config)
    service._lens = service._build_lens_client()
    return service, _feed(service, thought_id)


def test_a_harness_full_traces_instance_writes_the_local_copy_and_stores_nothing(
    engine: _Store, tmp_path: Path, real_llm_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eric, 2026-12-04: a harness keeps full traces. The store refuses them without a scrubber and scrubs them
    with one, so the instance seals at full_traces into the local copy and nothing reaches the store."""
    monkeypatch.setenv("CIRIS_TRACE_RUN_KIND", "qa")
    tee = tmp_path / "tee"
    service, refusal = _full_instance("th_full_qa", tee)
    assert refusal is None, "a local-only full trace must not reach the store's format check at all"
    assert service._full_local_only is True and service._trace_level.value == "full_traces"
    assert service._lens_local_only is False, "the mock guard's own flag is not borrowed"
    copies = _copies(tee, "th_full_qa")
    assert [c["trace_id"] for c in copies] == ["th_full_qa"], "the full copy must be written"
    assert {c["trace_level"] for c in copies} == {"full_traces"}
    assert not engine.holds("th_full_qa") and engine.total() == 0, "an unscrubbed full trace reached the store"


def test_full_traces_is_still_downgraded_for_production_and_without_a_local_copy(
    engine: _Store, tmp_path: Path, real_llm_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local-only instance is for harness runs with somewhere to write. Anything else keeps the downgrade."""
    tee = tmp_path / "tee"
    monkeypatch.delenv("CIRIS_TRACE_RUN_KIND", raising=False)
    production, production_refusal = _full_instance("th_full_prod", tee)
    assert production._full_local_only is False and production._trace_level.value == "detailed"
    assert {c["trace_level"] for c in _copies(tee, "th_full_prod")} == {"detailed"}, "no full copy for production"

    monkeypatch.setenv("CIRIS_TRACE_RUN_KIND", "qa")
    monkeypatch.delenv("CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR", raising=False)
    no_copy, _ = _full_instance("th_full_nocopy", None)
    assert no_copy._full_local_only is False and no_copy._trace_level.value == "detailed"

    _stored_or_skip(engine, "th_full_prod", production_refusal, "a production instance is stored, at detailed")
