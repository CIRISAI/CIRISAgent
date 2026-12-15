"""What a TOOL call returned reaches the judges through the real handler and persistence path (phone run 4).

Phone, 2026-12-14 21:34: ``ha_device_control`` returned the lamp's resulting state (on, brightness 128, 50%) and IRIS-G
vetoed the follow-up reply: "the record shows the tool action used a brightness of 128 ... and returned no data
confirming the state change". It saw the parameters but not the result. The ToolHandler wrote the result into the
thought's final_action, and the thought-row reader rebuilt FinalAction without it. The earlier tests handed the judges
ready-made Thoughts and never crossed that read.

Here: the exact result dict from the phone log, through ``ToolHandler._execute_tool`` and ``_complete_tool_action``, into
``update_thought_status`` on an in-memory engine, read back by ``get_thoughts_by_task_id``, then into the govrecord,
govrule and fidelity prompts. The judges are mocks; no live LLM.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.persistence.models import thoughts as thoughts_model
from ciris_engine.schemas.actions.parameters import SpeakParams, ToolParams
from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus
from ciris_engine.schemas.context.prompt_provenance import SegmentKind, TrustLevel
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Thought
from tests.ciris_engine.logic.conscience import conscience_golden as kg

LAMP = "light.ikea_of_sweden_tradfri_bulb_e26_ws_opal_1000lm"
SENT = {"entity_id": LAMP, "action": "turn_on", "brightness": 128}
#: The adapter's data, verbatim from the phone log (21:34:06.977).
PHONE_RESULT: Dict[str, Any] = {
    "entity_id": LAMP,
    "action": "turn_on",
    "success": True,
    "error": None,
    "state": {
        "state": "on",
        "brightness": 128,
        "brightness_pct": 50,
        "color_mode": "color_temp",
        "color_temp_kelvin": 3703,
        "rgb_color": [255, 198, 152],
        "hs_color": [26.994, 40.533],
        "xy_color": [0.439, 0.37],
    },
}
TS = "2026-12-14T21:34:06+00:00"


class InMemoryEngine:
    """The three thought calls the persistence model makes, over a dict of rows."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}

    def thought_get(self, thought_id: str) -> Optional[str]:
        row = self.rows.get(thought_id)
        return json.dumps(row) if row is not None else None

    def thought_update_status(self, thought_id: str, status: str, final_action_json: Optional[str]) -> None:
        self.rows[thought_id]["status"] = status
        if final_action_json is not None:
            self.rows[thought_id]["final_action"] = final_action_json

    def thought_list(self, filter_json: str, cursor_json: str, page_size: int) -> str:
        if json.loads(cursor_json)["last_id"]:
            return json.dumps({"items": []})
        wanted = json.loads(filter_json)
        items = [r for r in self.rows.values() if all(r.get(k) == v for k, v in wanted.items())]
        return json.dumps({"items": items})


def _seed() -> Thought:
    return Thought(
        thought_id="th_seed_94935537_a34335bf-040",
        source_task_id="task1",
        content="set the lamp to 50%",
        status=ThoughtStatus.PROCESSING,
        thought_type=ThoughtType.STANDARD,
        created_at=TS,
        updated_at=TS,
        thought_depth=0,
    )


async def _run_the_tool_and_read_back(engine: InMemoryEngine) -> List[Thought]:
    """The real handler path from the bus result to the stored row, then the real read."""
    from ciris_engine.logic.handlers.external.tool_handler import ToolHandler

    seed = _seed()
    engine.rows[seed.thought_id] = thoughts_model._thought_to_persist_payload(seed)

    handler = object.__new__(ToolHandler)
    handler.logger = Mock()
    handler._build_tool_params = Mock(return_value=dict(SENT))  # type: ignore[method-assign]
    handler._build_invocation_subject = Mock(return_value=None)  # type: ignore[method-assign]
    returned = ToolExecutionResult(
        tool_name="ha_device_control",
        status=ToolExecutionStatus.COMPLETED,
        success=True,
        data=PHONE_RESULT,
        correlation_id="c-phone-4",
    )
    handler.bus_manager = SimpleNamespace(tool=SimpleNamespace(execute_tool=AsyncMock(return_value=returned)))
    params = ToolParams(name="ha_device_control", parameters=dict(SENT))
    ok, info = await handler._execute_tool(params, seed, Mock())
    assert ok

    def complete(**kw: Any) -> str:
        # The base handler's completion, as far as the row: update_thought_status with what the handler hands it.
        assert thoughts_model.update_thought_status(
            kw["thought"].thought_id,
            kw["status"],
            final_action=kw["action_result"],
            outcome=kw.get("outcome"),
            failure_class=kw.get("failure_class"),
            tool_result=kw.get("tool_result"),
        )
        return "th_followup_94935537_c3488489-a2b"

    handler._localized_followup = Mock(return_value="done")  # type: ignore[method-assign]
    handler.complete_thought_and_create_followup = Mock(side_effect=complete)  # type: ignore[method-assign]
    chosen = ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL, action_parameters=params, rationale="set the lamp"
    )
    handler._complete_tool_action(seed, chosen, params, True, info)
    return thoughts_model.get_thoughts_by_task_id("task1")


@pytest.fixture
def engine() -> Any:
    engine = InMemoryEngine()
    with patch.object(thoughts_model, "_get_engine", return_value=engine):
        yield engine


@pytest.mark.asyncio
async def test_the_stored_thought_reads_back_with_what_the_tool_returned(engine: InMemoryEngine) -> None:
    [seed] = await _run_the_tool_and_read_back(engine)
    assert seed.final_action is not None and seed.final_action.tool_result is not None
    assert '"brightness_pct": 50' in seed.final_action.tool_result
    assert '"color_temp_kelvin": 3703' in seed.final_action.tool_result


async def _judge_calls(name: str, fixture: str, thoughts: List[Thought]) -> List[Dict[str, Any]]:
    from ciris_engine.logic.infrastructure.authorization import enabled_tools

    fields, _image, _prior = kg.FIXTURES[fixture]
    calls: List[Dict[str, Any]] = []
    shard = kg.make_shard(kg.shard_classes()[name], calls, None)
    draft = ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK,
        action_parameters=SpeakParams(content="The bedroom lamp is on at 50% brightness."),
        rationale="the tool ran",
    )
    with kg.golden_environment(False), patch.object(
        enabled_tools, "_CACHED_TOOLS", frozenset({"ha_device_control"})
    ), patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=thoughts):
        await shard.check(draft, kg.make_context(dict(fields)))
    assert calls
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fixture", [("governance", "governed"), ("governance", "plain"), ("fidelity", "plain")])
async def test_the_judges_see_the_returned_state(engine: InMemoryEngine, name: str, fixture: str) -> None:
    thoughts = await _run_the_tool_and_read_back(engine)
    calls = await _judge_calls(name, fixture, thoughts)
    for call in calls:
        by_id = {
            r.segment_id: (r, call["messages"][r.message_index].content[r.span_start : r.span_end])
            for r in call["manifest"].segments
        }
        assert "instr:action_returned:0" in by_id, call["handler"]
        assert "returned no data" not in by_id["instr:action_returned:0"][1], call["handler"]
        record, text = by_id["tool_output:action_result:0"]
        assert record.kind == SegmentKind.TOOL_OUTPUT and record.trust == TrustLevel.UNTRUSTED
        assert '"brightness_pct": 50' in text and '"state": "on"' in text, call["handler"]
    if fixture == "governed":
        assert any(c["handler"].startswith("govrule_conscience") for c in calls)
        assert any(c["handler"] == "govrecord_conscience" for c in calls)
