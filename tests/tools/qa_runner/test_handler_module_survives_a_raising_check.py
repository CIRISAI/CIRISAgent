"""One handler check that raises must not end the module.

An `import traceback` in a branch that rarely runs made `traceback` a local name of the whole of `run()`. On a terminal
the runner prints a trace for a check that raises, so the first such check stopped the module and the checks after it
were never run or reported.
"""

import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from tools.qa_runner.modules import handler_tests


class _NoSSE:
    def __init__(self, *args, **kwargs):
        pass

    def start_monitoring(self):
        pass

    def stop_monitoring(self):
        pass


@pytest.mark.asyncio
async def test_every_verb_is_reported_when_the_first_one_raises(monkeypatch):
    async def passes(self):
        return None

    async def raises(self):
        raise RuntimeError("one check blew up")

    monkeypatch.setattr(handler_tests, "FilterTestHelper", _NoSSE)
    verbs = [name for name in vars(handler_tests.HandlerTestModule) if name.startswith("_test_")]
    for name in verbs:
        monkeypatch.setattr(handler_tests.HandlerTestModule, name, raises if name == "_test_speak" else passes)

    client = SimpleNamespace(_transport=SimpleNamespace(base_url="http://localhost:1", api_key="token"))
    module = handler_tests.HandlerTestModule(client, Console(file=io.StringIO(), force_terminal=True))
    results = await module.run()

    assert len(results) == len(verbs) == 10
    assert ["FAIL" in r["status"] for r in results] == [True] + [False] * 9
