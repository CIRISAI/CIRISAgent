"""The ring check's verdict: it passes only when the fixed ring stops AND the faulty one is seen not to."""

from typing import Dict, List

import pytest

from tools.qa_runner import harness_live_probe as probe
from tools.qa_runner import harness_ring_check as rc


def rounds(stop_ms: Dict[int, int], **change: object) -> List[Dict[str, object]]:
    out: List[Dict[str, object]] = []
    for i, rang in enumerate(rc.RING_MS):
        row: Dict[str, object] = {
            "round": i, "rang_ms": rang, "began": True, "ringing": 1, "playing": 1 if rang >= 400 else -2,
            "ended": True, "stop_ms": stop_ms.get(i, 5), "playing_after": 0, "again": 1, "ended_again": True,
        }  # fmt: skip
        row.update(change)
        out.append(row)
    return out


FAULTY = (1, [{"round": 0, "rang_ms": 3200, "began": True, "ringing": 1, "playing": 1, "ended": False,
               "stop_ms": 3001, "playing_after": -2, "again": -1, "ended_again": False}], "STUCK round 0")  # fmt: skip
STOPS = (0, rounds({}), "")


def verdict(control, test) -> Dict[str, str]:
    report = probe.Report()
    rc.judge(report, control, test, "0.6.18")
    return {t.name: t.status for t in report.tests}


def test_a_ring_that_stops_passes_when_the_control_does_not():
    assert set(verdict(FAULTY, STOPS).values()) == {"passed"}


def test_a_control_that_stops_fails_the_check():
    """An unpaced line, or none: every ring stops, and the run has shown nothing."""
    got = verdict(STOPS, STOPS)
    assert got["control_does_not_stop"] == "failed" and got["ring_stops"] == "passed"


def test_no_output_line_is_not_a_stop():
    silent = (0, rounds({}, ringing=0, playing=0), "[WARN][RingSound] [ring] no output line: the banner rings")
    got = verdict(silent, silent)
    assert got["control_rings"] == got["ring_sounds_on_the_line"] == got["ring_stops"] == "failed"


def test_the_faulty_ring_under_test_fails():
    got = verdict(FAULTY, FAULTY)
    assert got["control_does_not_stop"] == "passed" and got["ring_stops"] == "failed"


def test_a_stop_during_the_lines_start_up_may_take_longer_and_one_past_it_may_not():
    assert verdict(FAULTY, (0, rounds({2: 1800, 5: 1700}), ""))["ring_stops"] == "passed"
    steady = next(i for i, ms in enumerate(rc.RING_MS) if ms >= rc.STEADY_MS)
    assert verdict(FAULTY, (0, rounds({steady: 1500}), ""))["ring_stops"] == "failed"


def test_two_rings_after_a_second_start_fail():
    assert verdict(FAULTY, (0, rounds({}, again=2), ""))["ring_again_is_one_ring"] == "failed"


def test_a_stream_left_on_the_sink_fails():
    assert verdict(FAULTY, (0, rounds({}, playing_after=1), ""))["sound_ends"] == "failed"


def test_rounds_cut_short_fail():
    assert verdict(FAULTY, (0, rounds({})[:4], ""))["ring_stops"] == "failed"


def test_it_refuses_where_a_real_sound_card_could_ring(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rc, "somewhere_safe", lambda: False)
    monkeypatch.setattr(rc, "check", lambda *a: pytest.fail("it ran"))
    argv = ["--jar", "x.jar", "--java", "java", "--work", str(tmp_path / "w"), "--report", str(tmp_path / "r.json")]
    assert rc.main(argv) == 2 and "refused" in capsys.readouterr().err
    assert not (tmp_path / "w").exists()
