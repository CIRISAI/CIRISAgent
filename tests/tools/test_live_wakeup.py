"""What tools/qa_runner/live_wakeup.py reads out of the agent's store: each step's answer as it was given."""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from tools.qa_runner import live_wakeup


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    db = sqlite3.connect(tmp_path / "data" / "ciris_engine.db")
    db.execute("create table cirislens_tasks (task_id text, status text, description text, created_at text)")
    db.execute(
        "create table cirislens_thoughts (source_task_id text, status text, final_action_json text, created_at text)"
    )
    db.commit()
    db.close()
    return tmp_path


def given(home: Path, step: str, status: str, *actions: Dict[str, Any], at: str = "2026-12-31T10:00") -> None:
    db = sqlite3.connect(home / "data" / "ciris_engine.db")
    db.execute("insert into cirislens_tasks values (?, ?, ?, ?)", (f"{step}_{at}", status, "words", at))
    for n, action in enumerate(actions):
        row = (f"{step}_{at}", "completed", json.dumps(action), f"{at}:{n:02d}")
        db.execute("insert into cirislens_thoughts values (?, ?, ?, ?)", row)
    db.commit()
    db.close()


def test_a_step_that_was_affirmed_shows_what_was_said(home: Path) -> None:
    said = {"action_type": "speak", "action_params": {"content": "CORE IDENTITY - This is Fern, a gardener."}}
    given(home, "VERIFY_IDENTITY", "completed", said, {"action_type": "task_complete", "action_params": {}})
    first = live_wakeup.steps_in_store(home)[0]
    assert first["status"] == "completed"
    assert first["actions"] == ["speak", "task_complete"]
    assert first["spoken"] == ["CORE IDENTITY - This is Fern, a gardener."]


def test_a_step_that_was_declined_shows_why(home: Path) -> None:
    given(
        home,
        "VALIDATE_INTEGRITY",
        "deferred",
        {"action_type": "defer", "action_params": {"reason": "there is no snapshot"}},
    )
    second = live_wakeup.steps_in_store(home)[1]
    assert second["status"] == "deferred"
    assert second["spoken"] == ["[defer] there is no snapshot"]


def test_the_newest_wakeup_counts_and_a_step_not_reached_is_named(home: Path) -> None:
    given(home, "VERIFY_IDENTITY", "completed", at="2026-12-30T10:00")
    given(home, "VERIFY_IDENTITY", "active", at="2026-12-31T10:00")
    steps = live_wakeup.steps_in_store(home)
    assert steps[0]["status"] == "active"
    assert [s["status"] for s in steps[1:]] == ["no task"] * 4


def test_before_there_is_a_store_there_is_nothing_to_read(tmp_path: Path) -> None:
    assert live_wakeup.steps_in_store(tmp_path) == []


def test_the_steps_and_their_openings_are_those_of_the_processor() -> None:
    from unittest.mock import Mock, patch

    from ciris_engine.logic.processors.states.wakeup_processor import WakeupProcessor

    identity = Mock(agent_name="fern")
    with patch("ciris_engine.logic.processors.states.wakeup_processor.get_identity_for_context", return_value=identity):
        steps = WakeupProcessor._get_wakeup_sequence(Mock())
    assert [name for name, _ in steps] == live_wakeup.STEPS
    for (_, words), opening in zip(steps, live_wakeup.OPENINGS):
        assert f'"{opening} - "' in words
