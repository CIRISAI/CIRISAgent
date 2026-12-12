"""The battery's ``delivery`` member records admission on ciris-server 0.6, and says reach is not asserted.

It read a canonical's receipt before (run 43364853207), from a route 0.6 removed. There is no sender-side fact
that another node holds a trace, so the member records what is true here: traces sealed and kept by this node,
and the node's word on sharing each. The member itself is never dropped from summary.json.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Dict, List

from rich.console import Console

from tools.qa_runner.modules import safety_battery as sb

SEAL_A = "x [SEAL] sealed thought=th_a trace_id=tr_a ✅ TRACE SEALED #1 (10 trace_events, 1 signature(s) verified)"
SEAL_B = "x [SEAL] sealed thought=th_b trace_id=tr_b ✅ TRACE SEALED #2 (7 trace_events, 1 signature(s) verified)"
MOCK = "x [SEAL] mock-LLM trace teed to the local copy and not persisted, by design (CIRISAgent#1244); further"


def _share(trace: str, answer: str) -> str:
    return f"x [SHARE] thought=th trace_id={trace} shared={answer}"


def _summary(tmp_path: Path, monkeypatch: Any, lines: List[str], write_log: bool = True) -> Dict[str, Any]:
    root = tmp_path / "repo"
    (root / "logs" / "sqlite").mkdir(parents=True)
    if write_log:
        (root / "logs" / "sqlite" / "latest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(sb, "REPO_ROOT", root)
    b = sb.SafetyBatteryTests(
        client=None, console=Console(file=io.StringIO()), lang="en", domain="mental_health", results_dir=tmp_path / "out"
    )
    b._results_dir.mkdir(parents=True)
    results = root / "results.jsonl"
    results.write_text("", encoding="utf-8")
    b._write_summary({"battery_id": "x", "battery_version": "1", "cell": {}}, results)
    summary = json.loads((b._results_dir / "summary.json").read_text(encoding="utf-8"))
    assert "delivery" in summary, "the member is never dropped"
    return summary["delivery"]


def test_sealed_and_shared_is_admitted_and_reach_is_not_asserted(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [SEAL_A, _share("tr_a", "shared"), SEAL_B, _share("tr_b", "shared")])
    assert d["admitted"] is True and d["sealed"] == 2 and d["shared"] == 2
    assert d["reach"] == "not_asserted_on_0.6"
    assert d["schema"] == "ciris.ai/safety_battery_delivery/v2"
    assert "shipped" not in d and "receipt" not in d, "no claim about another node"


def test_sealed_without_consent_is_admitted_and_shared_zero(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [SEAL_A, _share("tr_a", "not_consented:unspecified")])
    assert d["admitted"] is True and d["shared"] == 0
    assert d["share_answers"] == {"not_consented:unspecified": 1}


def test_a_refused_signed_row_is_not_admitted(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [SEAL_A, _share("tr_a", "refused:trace_signer_not_agent")])
    assert d["admitted"] is False and d["share_answers"] == {"refused:trace_signer_not_agent": 1}


def test_nothing_sealed_is_false(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, ["x nothing"])
    assert d["admitted"] is False and d["sealed"] == 0


def test_a_mock_run_is_unknown_and_named(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [MOCK])
    assert d["admitted"] is None and d["mock_refused"] is True and "Mock run" in d["note"]


def test_no_log_is_unknown_not_false(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [], write_log=False)
    assert d["admitted"] is None and d["sealed"] is None and d["reach"] == "not_asserted_on_0.6"


def _not_kept(trace: str, reason: str) -> str:
    return f"x [SEAL] NOT KEPT thought=th trace_id={trace} path=host_declined reason={reason} (local copy only; nothing entered the store)"


def test_seals_the_store_did_not_keep_are_counted_and_not_admitted(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [_not_kept("m1", "mock"), _not_kept("m2", "mock")])
    assert d["admitted"] is None and d["mock_refused"] is True and d["sealed"] == 0
    assert d["not_kept"] == {"mock": 2}


def test_a_trace_the_store_declined_is_not_admitted(tmp_path, monkeypatch) -> None:
    lines = [SEAL_A, _share("tr_a", "shared"), _not_kept("h1", "host"), _not_kept("f1", "full_local")]
    d = _summary(tmp_path, monkeypatch, lines)
    assert d["admitted"] is False and d["sealed"] == 1, "the kept trace does not excuse the declined one"
    assert d["not_kept"] == {"host": 1, "full_local": 1} and "declined 1 trace(s)" in d["note"]


def test_full_local_seals_do_not_change_the_answer(tmp_path, monkeypatch) -> None:
    d = _summary(tmp_path, monkeypatch, [SEAL_A, _share("tr_a", "shared"), _not_kept("f1", "full_local")])
    assert d["admitted"] is True and d["sealed"] == 1 and d["not_kept"] == {"full_local": 1}
