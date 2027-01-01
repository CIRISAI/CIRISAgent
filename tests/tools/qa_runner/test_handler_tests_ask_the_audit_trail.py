"""The `handlers` module passes an action only if the audit trail has it (it used to print a line and pass)."""

from types import SimpleNamespace
from typing import Any, List

import pytest
from rich.console import Console

from tools.qa_runner.modules import handler_tests


def _module(actions: List[str]) -> handler_tests.HandlerTestModule:
    async def query_entries(**asked: Any) -> SimpleNamespace:
        assert asked["search"] == "task-1"
        return SimpleNamespace(entries=[SimpleNamespace(action=action) for action in actions])

    client = SimpleNamespace(audit=SimpleNamespace(query_entries=query_entries))
    return handler_tests.HandlerTestModule(client=client, console=Console(quiet=True))


@pytest.mark.asyncio
async def test_an_entry_for_another_action_is_not_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    async def at_once(_seconds: float) -> None: ...

    monkeypatch.setattr(handler_tests.asyncio, "sleep", at_once)
    module = _module(["speak", "task_complete"])
    await module._check_audit_entry("task-1", "speak")
    assert module.audited == ["speak"]
    with pytest.raises(AssertionError, match="no audit entry 'defer'"):
        await module._check_audit_entry("task-1", "defer")
    with pytest.raises(AssertionError, match="no task id"):
        await module._check_audit_entry(None, "speak")
