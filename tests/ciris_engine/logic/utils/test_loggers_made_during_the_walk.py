"""A logger made by another thread while the start walks the table of loggers does not stop the start.

Found 2026-12-31 on a second start of an agent in two places: `inject_graph_audit_service_to_handlers` walked
`logging.Logger.manager.loggerDict` itself, the substrate's log callback made a logger for one of its modules in
another thread at that moment, and the walk ended in "RuntimeError: dictionary changed size during iteration". That
was the "Core Services" step, which is critical, so the agent did not start at all.
"""

import logging
from typing import List, Optional
from unittest.mock import MagicMock

import pytest

from ciris_engine.logic.utils.incident_capture_handler import inject_graph_audit_service_to_handlers


def test_a_logger_made_during_the_walk_does_not_stop_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """As at a start: the walk asks for each logger by its name, and meanwhile somebody makes a new one."""
    really_get = logging.getLogger
    made_meanwhile: List[logging.Logger] = []

    def get_logger_while_another_is_made(name: Optional[str] = None) -> logging.Logger:
        if name and not name.startswith("made.meanwhile") and len(made_meanwhile) < 3:
            # What the other thread does between two steps of the walk: a name that was not in the table.
            made_meanwhile.append(really_get(f"made.meanwhile.{id(made_meanwhile)}.{len(made_meanwhile)}"))
        return really_get(name)

    really_get("there.before.the.walk")
    monkeypatch.setattr(logging, "getLogger", get_logger_while_another_is_made)

    inject_graph_audit_service_to_handlers(MagicMock())

    assert len(made_meanwhile) == 3  # or nothing was made during the walk, and this test shows nothing
