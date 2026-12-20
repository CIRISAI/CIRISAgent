"""A thought count asked before the store is open is 0 and is not an incident.

On Android the first line of a healthy start was an ERROR with a traceback
("persist engine not initialized"), which failed the five-platform log gate
(harness runs 50680987109 and 50681059404).
"""

import logging

import pytest

from ciris_engine.logic.persistence.models import graph, thoughts
from ciris_engine.schemas.runtime.enums import ThoughtStatus


def test_count_before_the_store_is_open_is_zero_and_quiet(monkeypatch, caplog):
    monkeypatch.setattr(graph, "get_persist_engine", lambda: None)
    with caplog.at_level(logging.DEBUG):
        assert thoughts.count_thoughts_by_status(ThoughtStatus.PROCESSING, "default") == 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_failing_store_is_still_logged(monkeypatch, caplog):
    """The negative: an open store that fails is an incident, as before."""
    monkeypatch.setattr(graph, "get_persist_engine", lambda: object())

    def boom(_filter):
        raise RuntimeError("store read failed")

    monkeypatch.setattr(thoughts, "_count_with_filter", boom)
    with caplog.at_level(logging.DEBUG):
        assert thoughts.count_thoughts_by_status(ThoughtStatus.PENDING, "default") == 0
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_wrong_status_type_is_refused():
    with pytest.raises(TypeError):
        thoughts.count_thoughts_by_status("processing")  # type: ignore[arg-type]
