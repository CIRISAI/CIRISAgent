"""The QA runner's end-of-run trace report states admission and never reach (ciris-server 0.6).

It parsed ``[DELIVERY-PROBE]`` lines and ``delivery_status()`` before. The agent writes neither on 0.6, and no
sender-side fact says another node holds a trace. The report now reads the agent's own seal lines.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest
from rich.console import Console

SEAL = "x [SEAL] sealed thought=th_a trace_id=tr_a ✅ TRACE SEALED #1 (10 trace_events, 1 signature(s) verified)"
MOCK = "x [SEAL] mock-LLM trace teed to the local copy and not persisted, by design (CIRISAgent#1244); further"
SKIPPED = "x [SEAL] SKIPPED thought=th_a reason=no-consent (substrate reason=x): trace capture is off on the node"


def _report(tmp_path: Path, monkeypatch: Any, lines: List[str], write: bool = True) -> "tuple[bool, str]":
    from tools.qa_runner.runner import QARunner

    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs" / "sqlite").mkdir(parents=True)
    if write:
        (tmp_path / "logs" / "sqlite" / "latest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    runner = QARunner.__new__(QARunner)
    out = io.StringIO()
    runner.console = Console(file=out, width=200)
    runner.database_backends = ["sqlite"]
    return runner._verify_trace_admission(), out.getvalue()


def test_sealed_and_shared_is_reported_and_reach_is_not_claimed(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, [SEAL, "x [SHARE] thought=th_a trace_id=tr_a shared=shared"])
    assert ok is True
    assert "1 trace(s) sealed and kept by this node, 1 shared" in text
    assert "not_asserted_on_0.6" in text and "not asserted on 0.6" in text
    assert "canonical" not in text.lower().replace("harness canonical", "")


def test_a_refused_signed_row_is_red(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, [SEAL, "x [SHARE] thought=th_a trace_id=tr_a shared=refused:tok"])
    assert ok is False and "REFUSED" in text and "refused:tok" in text


def test_nothing_sealed_is_red_and_says_why(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, ["x other"])
    assert ok is False and "No trace was sealed in this run: no [SEAL] line" in text
    ok, text = _report(tmp_path / "b", monkeypatch, [SKIPPED]) if (tmp_path / "b").mkdir() is None else (None, "")
    assert ok is False and "trace capture is off on the node (traces.capture)" in text


def test_a_mock_run_is_named(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, [MOCK])
    assert ok is True and "Mock run: mock traces are kept in the local copy only, by design" in text


def _not_kept(trace: str, reason: str) -> str:
    return f"x [SEAL] NOT KEPT thought=th trace_id={trace} path=host_declined reason={reason} (local copy only; nothing entered the store)"


def test_mock_seals_are_a_mock_run_and_a_declined_trace_is_red(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, [_not_kept("m1", "mock")])
    assert ok is True and "Mock run" in text and "{'mock': 1}" in text
    (tmp_path / "c").mkdir()
    ok, text = _report(tmp_path / "c", monkeypatch, [SEAL, _not_kept("h1", "host")])
    assert ok is False and "DECLINED 1 trace(s)" in text


def test_an_unreadable_log_is_unknown(tmp_path, monkeypatch) -> None:
    ok, text = _report(tmp_path, monkeypatch, [], write=False)
    assert ok is False and "UNKNOWN" in text


def test_the_mesh_harness_verdict_is_quoted_beside_it(tmp_path, monkeypatch) -> None:
    from tools.qa_runner.runner import QARunner

    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs" / "sqlite").mkdir(parents=True)
    (tmp_path / "logs" / "sqlite" / "latest.log").write_text(SEAL + "\n", encoding="utf-8")
    runner = QARunner.__new__(QARunner)
    out = io.StringIO()
    runner.console = Console(file=out, width=200)
    runner.database_backends = ["sqlite"]
    runner._mesh_repro_verdict = SimpleNamespace(success=True, stage_counts={"arrive": 4}, broken_stage=None)
    assert runner._verify_trace_admission() is True
    assert "mesh_repro harness  : success=True arrive=4" in out.getvalue()


def test_the_runner_reads_no_removed_surface() -> None:
    source = (Path(__file__).resolve().parents[3] / "tools" / "qa_runner" / "runner.py").read_text(encoding="utf-8")
    for gone in ("delivery_status", "delivery-receipt", "DELIVERY-PROBE", "DELIVERY-STATUS"):
        assert gone not in source, gone
