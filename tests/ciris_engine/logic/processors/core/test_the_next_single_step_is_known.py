"""What the next single step will do can be read before it is taken (CIRISAgent#1483, #1209)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies.auth import require_admin
from ciris_engine.logic.adapters.api.routes.system import runtime as runtime_routes
from ciris_engine.logic.processors.core import step_decorators as steps
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.core.runtime import ProcessorStatus
from ciris_engine.schemas.services.runtime_control import StepPoint


@pytest.fixture(autouse=True)
def stepping():
    steps.enable_single_step_mode()
    yield
    steps.disable_single_step_mode()
    steps._paused_thoughts.clear()
    steps._waiting_at.clear()


class Pipeline:
    @steps.step_point(StepPoint.CONSCIENCE_EXECUTION)
    async def check(self, item, result):
        return result

    @steps.step_point(StepPoint.PERFORM_ACTION)
    async def act(self, item, result, context):
        return result


async def _step(thought: str) -> None:
    await steps.execute_step(thought)
    for _ in range(3):
        await asyncio.sleep(0)


async def test_a_waiting_thought_says_where_and_what() -> None:
    item, chosen = SimpleNamespace(thought_id="t1"), SimpleNamespace(selected_action=HandlerActionType.SPEAK)

    async def thought() -> None:
        await Pipeline().check(item, chosen)
        await Pipeline().act(item, SimpleNamespace(final_action=chosen), {})

    assert steps.next_waiting_step() is None
    task = asyncio.create_task(thought())
    await asyncio.sleep(0)
    waiting = steps.next_waiting_step()
    assert waiting and waiting.step_point is StepPoint.CONSCIENCE_EXECUTION
    assert waiting.selected_action is None, "a check can still turn the action into another one"

    await _step("t1")
    waiting = steps.next_waiting_step()
    assert waiting and (waiting.step_point, waiting.selected_action) == (StepPoint.PERFORM_ACTION, "speak")

    await _step("t1")
    await task
    assert steps.next_waiting_step() is None, "a thought that is through waits nowhere"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(runtime_routes.router, prefix="/v1/system")
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(user_id="owner")
    control = SimpleNamespace(
        get_runtime_status=AsyncMock(
            return_value=SimpleNamespace(processor_status=ProcessorStatus.PAUSED, cognitive_state="WORK")
        ),
        get_processor_queue_status=AsyncMock(return_value=SimpleNamespace(queue_size=2)),
        pause_processing=AsyncMock(),
        resume_processing=AsyncMock(),
    )
    app.state.main_runtime_control_service = control
    return TestClient(app), control


def test_the_state_is_read_with_a_get_and_changes_nothing(client) -> None:
    http, control = client
    steps._waiting_at["t1"] = steps.WaitingStep(step_point=StepPoint.PERFORM_ACTION, selected_action="tool")
    data = http.get("/v1/system/runtime/state").json()["data"]
    assert (data["processor_state"], data["queue_depth"]) == ("paused", 2)
    assert (data["current_step"], data["selected_action"]) == ("perform_action", "tool")
    posted = http.post("/v1/system/runtime/state", json={}).json()["data"]
    assert {k: v for k, v in posted.items() if k != "current_step_schema"} == {
        k: v for k, v in data.items() if k != "current_step_schema"
    }
    control.pause_processing.assert_not_awaited()
    control.resume_processing.assert_not_awaited()


def test_a_running_agent_names_no_step(client) -> None:
    http, control = client
    control.get_runtime_status.return_value.processor_status = ProcessorStatus.RUNNING
    steps._waiting_at["t1"] = steps.WaitingStep(step_point=StepPoint.PERFORM_ACTION, selected_action="tool")
    data = http.get("/v1/system/runtime/state").json()["data"]
    assert (data["processor_state"], data["current_step"], data["selected_action"]) == ("active", None, None)
