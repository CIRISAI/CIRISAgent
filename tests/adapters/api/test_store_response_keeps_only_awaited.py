"""A response nobody waits for is not kept (the 3.0.10 Memory Benchmark agent death, #1465).

store_message_response used to keep every response in ``_message_responses``, waiter or not. Async submissions
never register a waiter and never read the dict, so it grew by one entry per message for the life of the process,
and the [STORE_RESPONSE] line printed every key: by message ~800 each line was ~31 KB and the session log rotated
every 25 s, with the event loop stalled in a log flush just before the agent vanished.
"""

import asyncio
import logging

import pytest

from ciris_engine.logic.adapters.api.routes import agent


@pytest.fixture(autouse=True)
def _clean_tracking():
    agent._message_responses.clear()
    agent._response_events.clear()
    agent._message_task_ids.clear()
    yield
    agent._message_responses.clear()
    agent._response_events.clear()
    agent._message_task_ids.clear()


@pytest.mark.asyncio
async def test_a_response_nobody_waits_for_is_not_kept():
    for i in range(500):
        await agent.store_message_response(f"async-{i}", "reply")
    assert agent._message_responses == {}


@pytest.mark.asyncio
async def test_a_waited_for_response_is_kept_and_the_waiter_woken():
    event = asyncio.Event()
    agent._response_events["sync-1"] = event
    await agent.store_message_response("sync-1", "the answer", task_id="t1")
    assert agent._message_responses["sync-1"] == "the answer"
    assert agent._message_task_ids["sync-1"] == "t1"
    assert event.is_set()


@pytest.mark.asyncio
async def test_the_log_line_does_not_grow_with_the_number_of_messages(caplog):
    for i in range(200):
        agent._response_events[f"w-{i}"] = asyncio.Event()
        await agent.store_message_response(f"w-{i}", "x")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=agent.logger.name):
        await agent.store_message_response("last", "x")
    store_lines = [r.getMessage() for r in caplog.records if "[STORE_RESPONSE] occurrence=" in r.getMessage()]
    assert store_lines and all(len(line) < 400 for line in store_lines)
    assert "w-0" not in store_lines[0]
