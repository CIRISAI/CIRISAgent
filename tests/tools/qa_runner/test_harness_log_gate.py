"""The CIRISHarness log gate is generated from the qa_runner's one list, and says what that list says.

tools/qa_runner/expected_incidents.json (the manifest's `log_gate`) must be exactly what
`python3 -m tools.qa_runner.harness_log_gate` renders from EXPECTED_QA_INCIDENT_PATTERNS, so a pattern added to
runner.py cannot be missing from the harness's gate. And the rendered regexes must judge a line the way the
qa_runner's substring match does.
"""

from __future__ import annotations

import json
import re

from tools.qa_runner import harness_log_gate as hlg
from tools.qa_runner.runner import EXPECTED_QA_INCIDENT_PATTERNS


def test_committed_gate_is_current() -> None:
    want = hlg.render(hlg.build_gate(list(EXPECTED_QA_INCIDENT_PATTERNS)))
    have = hlg.OUT.read_text(encoding="utf-8")
    assert have == want, "expected_incidents.json is stale: run python3 -m tools.qa_runner.harness_log_gate"


def test_check_mode_fails_on_a_stale_file(tmp_path, monkeypatch) -> None:
    stale = tmp_path / "expected_incidents.json"
    stale.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(hlg, "OUT", stale)
    monkeypatch.setattr(hlg, "ROOT", tmp_path)
    assert hlg.main(["--check"]) == 1


def test_every_pattern_is_allowed_and_matches_its_own_text() -> None:
    gate = json.loads(hlg.OUT.read_text(encoding="utf-8"))
    assert len(gate["allow"]) == len(EXPECTED_QA_INCIDENT_PATTERNS)
    for pattern, regex in zip(EXPECTED_QA_INCIDENT_PATTERNS, gate["allow"]):
        line = f"2026-12-12 10:00:00 - ERROR - x - x.py:1 - before {pattern} after"
        assert re.search(regex, line), f"{regex!r} does not match a line holding {pattern!r}"


def test_a_real_incident_is_not_allowed() -> None:
    gate = json.loads(hlg.OUT.read_text(encoding="utf-8"))
    line = "2026-12-12 10:00:00 - CRITICAL - ciris_runtime - ciris_runtime.py:450 - Runtime initialization failed"
    assert any(re.search(d, line) for d in gate["deny"])
    assert not any(re.search(a, line) for a in gate["allow"])


def test_gate_names_the_leg_log_slot() -> None:
    gate = json.loads(hlg.OUT.read_text(encoding="utf-8"))
    assert gate["legs"] == ["{incidents_log}"]
    assert gate["harness_log_gate"] == 1
