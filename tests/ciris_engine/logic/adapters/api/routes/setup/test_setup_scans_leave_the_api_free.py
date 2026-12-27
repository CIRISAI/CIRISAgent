"""While the setup looks through the adapters, the API goes on answering.

Looking through them imports them all. On the test phone the first look took 6.4 s, and nothing else was answered in
that time: the app's question whether the agent is well waited three seconds for its answer.
"""

import asyncio
import threading
from typing import Any, List

import pytest

from ciris_engine.logic.adapters.api.routes.setup import helpers, providers
from ciris_engine.logic.services.tool import discovery_service, tool_disclosure
from ciris_engine.schemas.adapters.tools import ToolDisclosureReport


class TheLook:
    """Stands for every look through the adapters: it is over only when the main loop has turned meanwhile."""

    def __init__(self) -> None:
        self.loop_turned = threading.Event()
        self.saw_it_turn: List[bool] = []

    def look(self) -> None:
        self.saw_it_turn.append(self.loop_turned.wait(3))

    async def for_the_list(self, **_: Any) -> List[Any]:
        self.look()
        return []

    async def for_the_report(self, *_: Any, **__: Any) -> ToolDisclosureReport:
        self.look()
        return ToolDisclosureReport()


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["list_adapters", "list_tool_disclosure", "list_available_adapters_for_setup"])
async def test_the_api_answers_while_the_setup_looks_through_the_adapters(
    page: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    the = TheLook()
    monkeypatch.setattr(helpers, "discover_adapters", the.for_the_list)
    monkeypatch.setattr(tool_disclosure, "build_tool_disclosure", the.for_the_report)
    monkeypatch.setattr(discovery_service.AdapterDiscoveryService, "get_discovery_report", the.for_the_report)

    asyncio.get_running_loop().call_soon(the.loop_turned.set)
    answer = await getattr(providers, page)()

    assert answer.data is not None
    assert the.saw_it_turn == [True], "the main loop stood still until the look was over"
