"""An agent with no AI key starts, says so, and starts its AI when a key arrives (Eric, 2026-12-22).

It used to exit at start, so a person whose key was gone could not open CIRIS to give it a new one.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ciris_engine.logic.adapters.api.routes import agent as agent_routes
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
from ciris_engine.logic.runtime.ciris_runtime_helpers import setup_runtime_monitoring_tasks
from ciris_engine.logic.services.infrastructure.resource_monitor.service import ResourceSignalBus
from ciris_engine.schemas.api.auth import UserRole


@pytest.fixture
def runtime():
    r = CIRISRuntime.__new__(CIRISRuntime)
    r._start_ai_lock = asyncio.Lock()
    r._resume_in_progress = False
    r._boot_first_run = False
    r.agent_processor = None
    r.waits_for_an_ai_key = False
    r.modules_to_load = []
    bus = ResourceSignalBus()
    init = SimpleNamespace(llm_service=None, resource_monitor_service=SimpleNamespace(signal_bus=bus), key=None)

    async def initialize(config, modules):
        init.llm_service = init.key

    init._initialize_llm_services = AsyncMock(side_effect=initialize)
    r.service_initializer = init
    r.bus = bus
    r.runs = []

    async def build():
        await asyncio.sleep(0)
        r.agent_processor = object()

    async def run():
        r.runs.append(1)

    r._build_components = AsyncMock(side_effect=build)
    r._prime_tool_envelope_grant = AsyncMock()
    r._resume_reinject_adapters = MagicMock()
    r._create_agent_processor_when_ready = run
    r._ensure_config = MagicMock()
    return r


@pytest.mark.asyncio
async def test_a_saved_key_starts_the_ai_once(runtime):
    runtime._start_ai_when_a_key_arrives()
    await runtime.bus.emit("token_refreshed", "openai_api_key")
    assert runtime.agent_processor is None and not runtime.runs  # a reload with still no key
    assert runtime.waits_for_an_ai_key is True

    runtime.service_initializer.key = object()
    await asyncio.gather(*(runtime.bus.emit("token_refreshed", "openai_api_key") for _ in range(3)))
    await runtime._agent_task
    assert runtime.agent_processor is not None and runtime.runs == [1]
    assert runtime.waits_for_an_ai_key is False
    runtime._build_components.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_keeps_its_own_start(runtime):
    runtime.service_initializer.key = object()
    runtime._boot_first_run = True
    assert await runtime.start_ai() is False
    runtime._boot_first_run, runtime._resume_in_progress = False, True
    assert await runtime.start_ai() is False
    runtime._build_components.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_run_loop_watches_the_adapters_alone():
    task = asyncio.create_task(asyncio.sleep(5))
    r = SimpleNamespace(
        _adapter_tasks=[task],
        _first_run_this_boot=lambda: False,
        _resume_in_progress=False,
        agent_processor=None,
        _ensure_shutdown_event=lambda: None,
        _shutdown_event=None,
    )
    agent_task, _, every = setup_runtime_monitoring_tasks(r)
    assert agent_task is None and task in every
    r.agent_processor = object()  # one that was built and has no task is still an error
    with pytest.raises(RuntimeError):
        setup_runtime_monitoring_tasks(r)
    for t in every:
        t.cancel()


@pytest.mark.parametrize("role,key", [(UserRole.SYSTEM_ADMIN, "LLM Settings"), (UserRole.OBSERVER, "administrator")])
def test_a_message_is_answered_at_once_in_words(role, key):
    def request(runtime):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=runtime)))

    def waiting(processor):
        return SimpleNamespace(agent_processor=processor, waits_for_an_ai_key=True)

    with patch("ciris_engine.logic.utils.localization.get_preferred_language", return_value="en"):
        said = agent_routes._no_ai_notice(request(waiting(None)), SimpleNamespace(role=role))
    assert said and key in said
    assert agent_routes._no_ai_notice(request(waiting(object())), SimpleNamespace(role=role)) is None
    # Still starting, with its key: 40 messages were turned away with "no provider" (Memory Benchmark 51179606582).
    starting = SimpleNamespace(agent_processor=None, waits_for_an_ai_key=False)
    assert agent_routes._no_ai_notice(request(starting), SimpleNamespace(role=role)) is None
    assert agent_routes._no_ai_notice(request(None), SimpleNamespace(role=role)) is None
