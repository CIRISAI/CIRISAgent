"""A thought judged twice seals two CONSCIENCE_RESULT events, each with its own pass's verdicts.

FINALIZE_ACTION broadcast one event, for the pass the thought ended on. A retry that passed dropped the first pass's
verdicts; a retry that was stopped too dropped its own (safety battery run 47252641479, RATCHET finding 6).
"""

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.logic.processors.core.step_decorators import _create_finalize_action_data
from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor
from ciris_engine.schemas.actions.parameters import PonderParams, SpeakParams
from ciris_engine.schemas.conscience.core import EpistemicData
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.processors.core import ConscienceApplicationResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.runtime_control import BaseStepData

_EP = EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0)


def _speak(text: str) -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content=text), rationale="r"
    )


_PONDER = ActionSelectionDMAResult(
    selected_action=HandlerActionType.PONDER, action_parameters=PonderParams(questions=["q"]), rationale="r"
)


def _stopped(draft: ActionSelectionDMAResult, reason: str) -> ConscienceApplicationResult:
    return ConscienceApplicationResult(
        original_action=draft, final_action=_PONDER, overridden=True, override_reason=reason, epistemic_data=_EP
    )


def _passed(draft: ActionSelectionDMAResult) -> ConscienceApplicationResult:
    return ConscienceApplicationResult(original_action=draft, final_action=draft, overridden=False, epistemic_data=_EP)


def _final_event(result: ConscienceApplicationResult) -> Any:
    base = BaseStepData(timestamp="2026-12-04T00:00:00", thought_id="th-1", processing_time_ms=0.0, success=True)
    return _create_finalize_action_data(base, result)


async def _retry(first: ConscienceApplicationResult, second: ConscienceApplicationResult) -> Any:
    proc = ThoughtProcessor.__new__(ThoughtProcessor)
    proc._conscience_execution_step = AsyncMock(return_value=second)  # type: ignore[method-assign]
    proc._log_retry_failure = Mock()  # type: ignore[method-assign]
    item = SimpleNamespace(thought_id="th-1", source_task_id="task-1")
    earlier: List[Any] = []

    async def record(_item: Any, result: Any) -> None:
        earlier.append(_final_event(result))

    with patch("ciris_engine.logic.processors.core.thought_processor.main.broadcast_conscience_pass", record):
        _, final = await proc._process_conscience_retry_result(
            item, Mock(thought_id="th-1"), None, {}, second.original_action, first
        )
    return earlier, _final_event(final)


@pytest.mark.asyncio
async def test_a_retry_that_passes_keeps_the_first_pass_as_its_own_event() -> None:
    earlier, last = await _retry(_stopped(_speak("one"), "IRIS-V: tone"), _passed(_speak("two")))

    assert len(earlier) == 1
    assert earlier[0].conscience_passed is False and earlier[0].conscience_override_reason == "IRIS-V: tone"
    assert earlier[0].is_recursive is False and earlier[0].selected_action == "ponder"
    assert last.conscience_passed is True and last.is_recursive is True and last.selected_action == "speak"
    assert earlier[0].judged_action_sha256 != last.judged_action_sha256


@pytest.mark.asyncio
async def test_a_retry_that_is_stopped_too_reports_its_own_verdicts_and_the_final_action() -> None:
    earlier, last = await _retry(_stopped(_speak("one"), "IRIS-V: tone"), _stopped(_speak("two"), "IRIS-F: no answer"))

    assert [e.conscience_override_reason for e in earlier] == ["IRIS-V: tone"]
    assert last.conscience_override_reason == "IRIS-F: no answer", "the retry's verdicts, not the first pass's again"
    assert last.is_recursive is True and last.conscience_passed is False
    assert last.selected_action == "ponder", "the thought still ends on PONDER"
    assert earlier[0].judged_action_sha256 != last.judged_action_sha256


def test_a_thought_judged_once_is_one_event_and_not_recursive() -> None:
    only = _final_event(_passed(_speak("one")))
    assert only.is_recursive is False and only.conscience_passed is True
