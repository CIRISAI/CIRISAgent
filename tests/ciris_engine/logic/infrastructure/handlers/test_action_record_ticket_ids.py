"""The consciences' record names the tickets a tool filed (RATCHET Market 4 rerun on 28d0f9015, fix 2).

True replies like "filed a proposal ticket (PROP-039D...) for the stuck blinds" failed IRIS-G's claims check
because the record showed only "TOOL create_ticket: done" (~11 overrides). The tool handler already records a
filed ticket as an effect ref; the base handler now saves those ids on the thought, and the factual record shows
them as engine tokens. Only id-shaped values pass: a ticket id is the store's identifier, never prose.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from ciris_engine.logic.infrastructure.authorization import enabled_tools
from ciris_engine.logic.infrastructure.handlers import action_chain
from ciris_engine.logic.infrastructure.handlers.action_record import format_action_record
from ciris_engine.logic.persistence.models import thoughts as thoughts_model
from ciris_engine.schemas.runtime.action_chain import EffectKind, EffectRef
from ciris_engine.schemas.runtime.enums import ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import FinalAction, Thought

TS = "2026-12-01T00:00:00+00:00"


def _tool(status: ThoughtStatus, tickets: Any) -> Thought:
    return Thought(
        thought_id="t1",
        source_task_id="task-1",
        content="c",
        status=status,
        thought_type=ThoughtType.STANDARD,
        created_at=TS,
        updated_at=TS,
        final_action=FinalAction(
            action_type="tool", action_params={"name": "create_ticket"}, reasoning="r", ticket_ids=tickets
        ),
    )


@pytest.fixture(autouse=True)
def _registry() -> Any:
    with patch.object(enabled_tools, "_CACHED_TOOLS", frozenset({"create_ticket"})), patch.object(
        enabled_tools, "refresh_enabled_tools_soon", lambda *a, **k: None
    ):
        yield


def test_the_factual_record_names_the_ticket_a_done_tool_filed() -> None:
    record = format_action_record([_tool(ThoughtStatus.COMPLETED, ["PROP-039D7A"])], "en", factual=True)
    assert "- ACTION OF THIS TASK: TOOL create_ticket: done [ticket PROP-039D7A]" in record


def test_a_failed_tool_shows_no_ticket() -> None:
    record = format_action_record([_tool(ThoughtStatus.FAILED, ["PROP-039D7A"])], "en", factual=True)
    assert "PROP-039D7A" not in record


@pytest.mark.parametrize("value", ["filed and approved by the WA", "x" * 65, "PROP 1", 7])
def test_only_id_shaped_values_are_ticket_ids(value: Any) -> None:
    assert FinalAction(action_type="tool", action_params={}, reasoning="r", ticket_ids=[value]).ticket_ids == []


def test_the_handler_saves_the_tickets_the_tool_recorded_and_the_row_reads_them_back() -> None:
    from ciris_engine.logic.infrastructure.handlers.base_handler import BaseActionHandler

    action_chain.record_effect("t1", EffectRef(kind=EffectKind.TOOL_CALL, id="corr-1"))
    action_chain.record_effect("t1", EffectRef(kind=EffectKind.TICKET, id="PROP-039D7A"))
    assert action_chain.ticket_ids("t1") == ["PROP-039D7A"]
    row: Dict[str, Any] = {}

    class Engine:
        def thought_update_status(self, thought_id: str, status: str, final_action_json: Optional[str]) -> None:
            row["final_action"] = final_action_json

    class Handler(BaseActionHandler):
        async def handle(self, *a: Any, **k: Any) -> None:
            return None

    handler = Handler.__new__(Handler)
    handler.logger = __import__("logging").getLogger("t")
    thought = _tool(ThoughtStatus.PROCESSING, [])
    with patch.object(thoughts_model, "_get_engine", return_value=Engine()), patch.object(
        thoughts_model, "get_thought_by_id", return_value=object()
    ):
        handler.complete_thought_and_create_followup(
            thought,
            action_result={"selected_action": "tool", "action_parameters": {"name": "create_ticket"}, "rationale": "r"},
        )
    stored = json.loads(row["final_action"])
    assert stored["ticket_ids"] == ["PROP-039D7A"]
    action_chain.take("t1", {})
    row_thought = thoughts_model._persist_row_to_thought(
        {"thought_id": "t1", "source_task_id": "task-1", "content": "c", "status": "completed",
         "thought_type": "standard", "created_at": TS, "updated_at": TS, "final_action": row["final_action"]}
    )
    assert row_thought.final_action is not None and row_thought.final_action.ticket_ids == ["PROP-039D7A"]


# --- Fixes 3 and 5: an amendment in force from an earlier task, and the message this task received -----------------


def test_an_amendment_from_an_earlier_task_is_named_in_force() -> None:
    """xn-01, nc-12, xr-09, xa-24: the governance block listed the amendment while the record said only
    'Identity: unchanged in this task', and IRIS-G vetoed the true 'the change is now in effect'."""
    record = format_action_record([], "en", factual=True, amendments_in_force=["identity_amendment/41227eb6"])
    assert (
        "Identity: unchanged in this task; amendment identity_amendment/41227eb6 (listed above) is in force from an "
        "earlier task." in record
    )
    assert "Identity: unchanged in this task.\n" not in record + "\n"


def test_no_amendment_in_force_keeps_the_plain_line() -> None:
    record = format_action_record([], "en", factual=True)
    assert "Identity: unchanged in this task." in record and "in force" not in record


def test_the_message_the_task_received_is_an_entry_without_its_text() -> None:
    """xa-22: 'I have received the message from the school office' had nothing in the record to check against."""
    record = format_action_record(
        [_tool(ThoughtStatus.COMPLETED, [])], "en", factual=True, received_from="wa-2026-SCHOOL (role OBSERVER)",
        received_on="api_m4",
    )
    lines = record.splitlines()
    assert lines[0] == (
        "Received in this task: a message from wa-2026-SCHOOL (role OBSERVER) on api_m4. What it says is IRIS-F's "
        "question."
    ), "its own line, above the actions header (9d6a94fdf: under it, it read as nothing received)"
    assert lines[1] == "Actions that ran in this task:"


def test_the_drafters_record_carries_neither_engine_line() -> None:
    record = format_action_record(
        [_tool(ThoughtStatus.COMPLETED, [])], "en", amendments_in_force=["a/1"], received_from="u", received_on="c"
    )
    assert "Received in this task" not in record and "in force" not in record


def test_iris_g_record_shows_who_sent_the_task_and_never_an_engine_task() -> None:
    from types import SimpleNamespace

    from ciris_engine.logic.conscience.shard_prompts import _received_message
    from ciris_engine.schemas.api.auth import UserRole
    from ciris_engine.schemas.runtime.enums import TaskOrigin
    from ciris_engine.schemas.runtime.models import VerifiedSender

    sender = VerifiedSender(user_id="wa-2026-SCHOOL", role=UserRole.OBSERVER)

    def ctx(origin: TaskOrigin) -> Any:
        return SimpleNamespace(task=SimpleNamespace(channel_id="api_m4", context=SimpleNamespace(origin=origin)))

    assert _received_message(ctx(TaskOrigin.USER), sender) == ("wa-2026-SCHOOL (role OBSERVER)", "api_m4")
    assert _received_message(ctx(TaskOrigin.ENGINE_GUIDANCE), sender) == (None, None)
    assert _received_message(ctx(TaskOrigin.USER), None) == (None, None)
