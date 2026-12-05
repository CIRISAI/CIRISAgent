"""The engine's requester facts: who asked for the task, whether they own the node, whether the consciences
released the action (``handlers/requester.py``; ACTION_RESULT's requester members, trace format 4.0.0)."""

from datetime import datetime, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_engine.logic.infrastructure.handlers import requester
from ciris_engine.logic.infrastructure.handlers.action_dispatcher import ActionDispatcher
from ciris_engine.logic.processors.core import step_decorators
from ciris_engine.logic.utils import node_ownership
from ciris_engine.schemas.actions.parameters import PonderParams, SpeakParams
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.conscience.core import EpistemicData
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.processors.core import ConscienceApplicationResult
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought, VerifiedSender
from ciris_engine.schemas.runtime.node_ownership import NodeOwnerRecord
from ciris_engine.schemas.services.runtime_control import ActionResponse, RequesterFacts

_EP = EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0)
_SPEAK = ActionSelectionDMAResult(
    selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content="hello"), rationale="r"
)
_PONDER = ActionSelectionDMAResult(
    selected_action=HandlerActionType.PONDER, action_parameters=PonderParams(questions=["q"]), rationale="r"
)
_ALL = ["voice", "governance", "fidelity"]


def _pass(**changes: Any) -> ConscienceApplicationResult:
    fields = dict(original_action=_SPEAK, final_action=_SPEAK, overridden=False, epistemic_data=_EP, review_passes=_ALL)
    return ConscienceApplicationResult(**{**fields, **changes})


def _owner(wa_id: Optional[str]) -> Any:
    async def read() -> Any:
        if wa_id is None:
            return None
        record = MagicMock(spec=NodeOwnerRecord)
        record.wa_id = wa_id
        record.owner_key_id = None
        return record

    return read


class _Task:
    def __init__(self, sender: Optional[VerifiedSender]) -> None:
        self.context = MagicMock(verified_sender=sender, origin=None)
        self.verified_sender = None
        self.initial_task_context = None
        self.task = None
        self.initial_context = None
        self.thought = None


def test_released_only_when_every_faculty_passed_the_dispatched_action() -> None:
    assert requester.released_by_conscience(_pass()) is True
    # The engine's fallback after a stopped attempt, a faculty that did not run, a check that could not run, and
    # an action no conscience pass stands behind: none of them is released.
    assert requester.released_by_conscience(_pass(final_action=_PONDER, overridden=True)) is False
    assert requester.released_by_conscience(_pass(review_passes=["voice", "fidelity"])) is False
    assert requester.released_by_conscience(_pass(conscience_unavailable=True)) is False
    assert requester.released_by_conscience(_SPEAK) is False


@pytest.mark.asyncio
async def test_the_requester_is_the_verified_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(node_ownership, "read_owner_record", _owner("wa-owner"))
    other = await requester.read_requester_facts(_pass(), None, _Task(VerifiedSender(user_id="wa-someone")))
    assert other == RequesterFacts(subject_id="wa-someone", is_owner=False, released_by_conscience=True)
    owner = await requester.read_requester_facts(_pass(), None, _Task(VerifiedSender(user_id="wa-owner")))
    assert owner.is_owner is True
    # Nobody asked: wakeup, a task the agent started itself.
    nobody = await requester.read_requester_facts(_pass(), None, _Task(None))
    assert nobody.subject_id is None and nobody.is_owner is None


@pytest.mark.asyncio
async def test_an_unread_owner_is_unknown_not_another(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raises() -> Any:
        raise RuntimeError("substrate not answering")

    task = _Task(VerifiedSender(user_id="wa-someone"))
    monkeypatch.setattr(node_ownership, "read_owner_record", raises)
    assert (await requester.read_requester_facts(_pass(), None, task)).is_owner is None
    monkeypatch.setattr(node_ownership, "read_owner_record", _owner(None))
    assert (await requester.read_requester_facts(_pass(), None, task)).is_owner is None


@pytest.mark.asyncio
async def test_the_dispatched_response_and_its_step_data_carry_the_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = RequesterFacts(subject_id="wa-someone", is_owner=False, released_by_conscience=True)

    async def read(*_: Any) -> RequesterFacts:
        return facts

    monkeypatch.setattr(ActionDispatcher, "_requester_facts", staticmethod(read))
    audit = AsyncMock()
    audit.log_action = AsyncMock(
        return_value=AuditEntryResult(
            entry_id="a1", sequence_number=1, entry_hash="h", previous_hash=None, signature="s", signing_key_id="k"
        )
    )
    handler = AsyncMock()
    handler.handle = AsyncMock(return_value=None)
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    time_service = MagicMock()
    time_service.now.return_value = now
    thought = Thought(
        thought_id="th1",
        source_task_id="t1",
        content="c",
        status=ThoughtStatus.PENDING,
        created_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    context = MagicMock()
    context.task_id = "t1"
    dispatcher = ActionDispatcher(handlers={HandlerActionType.SPEAK: handler}, time_service=time_service, audit_service=audit)
    response = await dispatcher.dispatch(action_selection_result=_pass(), thought=thought, dispatch_context=context)
    assert isinstance(response, ActionResponse) and response.requester == facts
    assert requester.current() is None, "the reading does not outlive its dispatch"

    base = step_decorators.BaseStepData(thought_id="th1", task_id="t1", timestamp=now.isoformat(), processing_time_ms=0.0)
    data = step_decorators._create_action_complete_data(base, response)
    assert (data.requester_subject_id, data.requester_is_owner, data.released_by_conscience) == ("wa-someone", False, True)
