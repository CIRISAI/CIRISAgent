"""A service registered as a tool service that offers no tools is named once in a run, not for every thought.

The tools are gathered anew for each thought. The Verify service is registered as a tool service for its licence
checks and has no tools, so every thought wrote the same warning (seen in CIRISAgent#1511).
"""

import logging

import pytest

from ciris_engine.logic.dma.action_selection import action_instruction_generator as generator
from ciris_engine.logic.dma.action_selection.action_instruction_generator import ActionInstructionGenerator


class _NoTools:
    """Registered under the tool type; offers neither way of listing tools."""


class _Registry:
    def __init__(self, services):
        self._services = services

    def get_services_by_type(self, kind):
        assert kind == "tool"
        return self._services


@pytest.fixture(autouse=True)
def _a_new_run(monkeypatch):
    monkeypatch.setattr(generator, "_NAMED_AS_HAVING_NO_TOOLS", set())


def _said(caplog):
    return [r.getMessage() for r in caplog.records if "No get_all_tool_info" in r.getMessage()]


@pytest.mark.asyncio
async def test_it_is_said_once_however_many_thoughts_gather_the_tools(caplog) -> None:
    registry = _Registry([_NoTools()])
    with caplog.at_level(logging.WARNING):
        for _ in range(3):  # one generator for each thought, as the engine makes them
            assert await ActionInstructionGenerator(service_registry=registry).pre_cache_tools() == 0
    assert len(_said(caplog)) == 1
    assert "_NoTools" in _said(caplog)[0]


@pytest.mark.asyncio
async def test_each_such_service_is_named(caplog) -> None:
    class _Another:
        pass

    registry = _Registry([_NoTools(), _Another()])
    with caplog.at_level(logging.WARNING):
        await ActionInstructionGenerator(service_registry=registry).pre_cache_tools()
        await ActionInstructionGenerator(service_registry=registry).pre_cache_tools()
    assert sorted(message.split(":")[0] for message in _said(caplog)) == [
        "[TOOL_CACHE] _Another",
        "[TOOL_CACHE] _NoTools",
    ]
