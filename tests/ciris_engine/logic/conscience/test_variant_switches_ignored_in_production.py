"""CIRIS_VARIANT_* switches are ignored in production (Eric, 2026-12-05: "same as with no mockLLM in production").

A variant is unsigned prompt text for a measurement. Only a harness run kind honours one.
"""

import logging

import pytest

from ciris_engine.logic.conscience import prompt_segments as ps
from ciris_engine.logic.utils import mock_llm_guard as guard
from ciris_engine.logic.utils.mock_llm_guard import TraceRunKind

#: A switch name for the mechanism's own tests (act_draft, the first variant, became the default in 3.0).
SWITCH = "CIRIS_VARIANT_TEST_ONLY"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    ps._variant_ignored_warned.clear()
    monkeypatch.delenv(SWITCH, raising=False)


def _kind(monkeypatch: pytest.MonkeyPatch, kind: TraceRunKind) -> None:
    monkeypatch.setattr(guard, "trace_run_kind", lambda: kind)


def test_production_ignores_the_switch_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _kind(monkeypatch, TraceRunKind.PRODUCTION)
    monkeypatch.setenv(SWITCH, "1")
    with caplog.at_level(logging.WARNING):
        assert ps.variant_switch_on(SWITCH) is False
        assert ps.variant_switch_on(SWITCH) is False
    assert sum("IGNORED" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("kind", [TraceRunKind.QA, TraceRunKind.BATTERY, TraceRunKind.MOCK])
def test_a_harness_run_honours_the_switch(monkeypatch: pytest.MonkeyPatch, kind: TraceRunKind) -> None:
    _kind(monkeypatch, kind)
    monkeypatch.setenv(SWITCH, "true")
    assert ps.variant_switch_on(SWITCH) is True


@pytest.mark.parametrize("kind", list(TraceRunKind))
def test_unset_is_off_everywhere(monkeypatch: pytest.MonkeyPatch, kind: TraceRunKind) -> None:
    _kind(monkeypatch, kind)
    assert ps.variant_switch_on(SWITCH) is False


def test_a_variant_switch_is_not_a_harness_flag() -> None:
    """Setting a variant must never move a production run to qa (which would then honour it)."""
    assert not any(str(f).startswith("CIRIS_VARIANT_") for f in guard.HARNESS_FLAG_ENV_VARS)
