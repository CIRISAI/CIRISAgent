"""A verb second pass's LLM calls carry VERB_SECOND_PASS_RESULT as their parent.

The second pass runs between PERFORM_ASPDMA and CONSCIENCE_EXECUTION, outside every @streaming_step, so nothing
bound a parent and its LLM_CALLs went out as UNKNOWN_PARENT. TKASPDMA runs on every TASK_COMPLETE, so in 3.0 that
was every task (release build 47751734813: 12 TKASPDMA, 1 TSASPDMA, 1 DSASPDMA, and the streaming check failed).
"""

from __future__ import annotations

import asyncio
from typing import Any, List, Tuple
from unittest.mock import Mock, patch

from ciris_engine.logic.buses.llm_call_context import UNKNOWN_PARENT_EVENT_TYPE, get_parent_event_context
from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor
from ciris_engine.schemas.actions.parameters import TaskCompleteParams
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType


def test_the_second_pass_binds_its_parent_and_releases_it() -> None:
    seen: List[Tuple[str, int]] = []

    async def handler(_self: Any, _item: Any, action_result: Any, _ctx: Any, conscience_feedback: Any = None) -> Any:
        seen.append(get_parent_event_context())
        return action_result

    proc = ThoughtProcessor.__new__(ThoughtProcessor)
    proc._resolve_tool_alias = lambda r: r  # type: ignore[method-assign]
    proc._ponder_if_second_pass_left_it_unfilled = lambda _i, r: r  # type: ignore[method-assign]
    proc._bind_approved_identity_amendment = lambda _i, r, _c: r  # type: ignore[method-assign]
    draft = ActionSelectionDMAResult(
        selected_action=HandlerActionType.TASK_COMPLETE,
        action_parameters=TaskCompleteParams(completion_reason="done"),
        rationale="done",
    )
    with patch.dict(ThoughtProcessor._VERB_SECOND_PASS, {HandlerActionType.TASK_COMPLETE: handler}):
        asyncio.run(proc._run_verb_second_pass(Mock(thought_id="th-1"), draft, None))

    assert seen == [("VERB_SECOND_PASS_RESULT", 0)]
    assert get_parent_event_context()[0] == UNKNOWN_PARENT_EVENT_TYPE
