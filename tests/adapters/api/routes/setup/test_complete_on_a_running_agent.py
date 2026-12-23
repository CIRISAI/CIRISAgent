"""POST /v1/setup/complete on an agent that is already running, or already starting after an earlier setup.

THE FIRST BUG. An `import asyncio` inside the "persist engine is not wired yet" branch made `asyncio` a local name of
the whole of `complete_setup`. A running agent has its engine wired, so that branch did not run, and has its audit
service, so the audit call further down raised UnboundLocalError: HTTP 500 with the settings already saved. A first
run never got there: the audit service starts only after setup.

THE SECOND. Every completed setup started the agent. The second start left two of each background service running, and
two processing loops when both setups finished before the boot had. Only a boot that was a first run is started by
setup; an agent that came up without an AI key (3.1.0) needs only its AI.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from ciris_engine.logic import persistence
from ciris_engine.logic.adapters.api.routes.setup import complete as C
from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteRequest, SetupCompleteResponse
from ciris_engine.logic.persistence.models import graph
from ciris_engine.schemas.runtime.node_ownership import OwnerStanding
from ciris_engine.schemas.services.graph.audit import AuditEventData

KEY_ID = "agent-key"


class Agent:
    """What `complete_setup` sees of the process it runs in."""

    def __init__(
        self,
        engine_wired: bool = True,
        first_run: bool = False,
        processor: bool = False,
        waits_for_an_ai_key: bool = False,
        key_works: bool = True,
    ) -> None:
        self.engine = SimpleNamespace(local_derived_key_id=lambda: KEY_ID)
        self.wired: Optional[SimpleNamespace] = self.engine if engine_wired else None
        self.audit = SimpleNamespace(log_event=AsyncMock())
        self.runtime = SimpleNamespace(
            essential_config=None,
            agent_processor=object() if processor else None,
            waits_for_an_ai_key=waits_for_an_ai_key,
            _first_run_this_boot=lambda: first_run,
            _resume_in_progress=False,
            _resume_started_at=None,
            resume_from_first_run=AsyncMock(),
            start_ai=AsyncMock(return_value=key_works),
        )

    def wire(self) -> None:
        self.wired = self.engine

    async def complete_setup(self) -> SetupCompleteResponse:
        request = MagicMock()
        request.app.state = SimpleNamespace(audit_service=self.audit, auth_service=None, runtime=self.runtime)
        setup = SetupCompleteRequest(
            llm_provider="local", llm_api_key="", template_id="default", admin_username="owner"
        )
        return (await C.complete_setup(setup, request, MagicMock())).data

    async def starts(self) -> int:
        """How often setup started the agent, once everything it scheduled has run."""
        await asyncio.gather(*C._background_tasks)
        return self.runtime.resume_from_first_run.await_count


@pytest.fixture(autouse=True)
def setup_writes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def owned() -> OwnerStanding:
        return OwnerStanding(identity_ref="owner", verifiable=True)

    monkeypatch.setattr(C, "binding_in_place", owned)
    monkeypatch.setattr(C, "_save_and_reload_config", lambda setup: tmp_path / ".env")
    monkeypatch.setattr(C, "_try_get_ingress_user", AsyncMock(return_value=(None, None, None)))
    monkeypatch.setattr(C, "_create_setup_users", AsyncMock())
    monkeypatch.setattr(C, "_trace_capture_choice", lambda setup: None)
    monkeypatch.setattr(C, "get_sqlite_db_full_path", lambda config: str(tmp_path / "ciris_engine.db"))


def _use(monkeypatch: pytest.MonkeyPatch, agent: Agent) -> Agent:
    monkeypatch.setattr(graph, "get_persist_engine", lambda: agent.wired)
    monkeypatch.setattr(persistence, "initialize_database", agent.wire)
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_wired", [True, False], ids=["engine_wired", "engine_wired_by_setup"])
async def test_the_signing_key_is_audited(monkeypatch: pytest.MonkeyPatch, engine_wired: bool) -> None:
    agent = _use(monkeypatch, Agent(engine_wired=engine_wired, processor=True))

    assert (await agent.complete_setup()).status == "completed"

    agent.audit.log_event.assert_awaited_once()
    event_type, event = agent.audit.log_event.await_args.args
    assert event_type == "signing_key_initialized"
    assert isinstance(event, AuditEventData)
    assert event.details is not None and event.details["key_id"] == KEY_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent",
    [Agent(processor=True), Agent(processor=False), Agent(first_run=True, processor=True)],
    ids=["running", "still_starting", "running_after_a_first_run"],
)
async def test_an_agent_that_starts_by_itself_is_not_started_again(
    monkeypatch: pytest.MonkeyPatch, agent: Agent
) -> None:
    answer = await _use(monkeypatch, agent).complete_setup()

    assert await agent.starts() == 0
    agent.runtime.start_ai.assert_not_awaited()
    assert "next start" in answer.message
    assert "Restart the agent" in answer.next_steps


@pytest.mark.asyncio
async def test_setup_sent_twice_starts_the_agent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _use(monkeypatch, Agent(first_run=True))

    answers: List[SetupCompleteResponse] = [await agent.complete_setup(), await agent.complete_setup()]

    assert await agent.starts() == 1
    assert "Starting agent processor" in answers[0].message
    assert "next start" in answers[1].message


@pytest.mark.asyncio
@pytest.mark.parametrize("key_works,said", [(True, "Starting agent processor"), (False, "next start")])
async def test_an_agent_that_waits_for_its_key_gets_only_its_ai(
    monkeypatch: pytest.MonkeyPatch, key_works: bool, said: str
) -> None:
    agent = _use(monkeypatch, Agent(waits_for_an_ai_key=True, key_works=key_works))

    answer = await agent.complete_setup()

    agent.runtime.start_ai.assert_awaited_once()
    assert await agent.starts() == 0
    assert said in answer.message
