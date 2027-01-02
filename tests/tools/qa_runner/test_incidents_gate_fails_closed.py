"""The incidents gate must FAIL when it cannot look (2.9.13 Staged QA race).

`_has_incidents_occurred` used to `return False` when the incidents log was
absent — no log, therefore no incidents, therefore PASS. That made the gate a coin
flip on file existence, and it was observed twice on the same commit: of two runs of
the same tests with the same expected errors, the one that found the log failed and
the other, "NO INCIDENTS LOG FOUND", passed.

The dangerous half is not the flaky red — it is the green. A run that passes
because the log is absent certifies a run nobody checked, and after the fact there
is no way to tell which historical greens were real.

So: absent log ⇒ fail, loudly, and distinguishably from "incidents were found",
because the two need different debugging.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tools.qa_runner.config import LOG_DIR
from tools.qa_runner.runner import QARunner


class _Console:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def print(self, msg: Any = "", *a: Any, **k: Any) -> None:
        self.lines.append(str(msg))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _runner() -> Any:
    r = QARunner.__new__(QARunner)
    r.console = _Console()
    r._startup_incidents_position = 0
    return r


def test_missing_log_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact 2.9.13 race: no file must NOT mean clean."""
    monkeypatch.chdir(tmp_path)  # logs/qa/ does not exist here
    r = _runner()

    assert r._has_incidents_occurred() is True, (
        "a missing incidents log reported 'no incidents' and PASSED the run — this "
        "is the coin flip that made two runs of the same commit end differently"
    )


def test_missing_log_is_reported_as_uncertifiable_not_as_incidents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'Could not check' and 'found incidents' need different debugging."""
    monkeypatch.chdir(tmp_path)
    r = _runner()
    r._has_incidents_occurred()

    out = r.console.text
    assert "CANNOT CERTIFY" in out, "must say the run is uncertified"
    assert "incidents_latest.log" in out, "must name the expected path"
    assert "FIX:" in out, "must state the remedy"
    # And it must be flagged so the summary does not claim incidents were detected.
    assert getattr(r, "_incidents_unverifiable", False) is True


def test_present_but_unchanged_log_is_genuinely_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed must not turn every clean run red.

    A log that exists and has not grown since startup is a real pass — that is the
    steady state, and it is distinguishable from absence.
    """
    monkeypatch.chdir(tmp_path)
    log = tmp_path / LOG_DIR / "incidents_latest.log"
    log.parent.mkdir(parents=True)
    log.write_text("=== header ===\n")

    r = _runner()
    r._startup_incidents_position = log.stat().st_size  # nothing new since startup

    assert r._has_incidents_occurred() is False
    assert getattr(r, "_incidents_unverifiable", False) is False
