"""EVERY NODE IS ALWAYS CLAIMED: an agent does not run on an unowned node.

One reader (`node_ownership.node_owned`) and four gates: the processor start
hold, intake (423), the act gate, and setup completion (409). Each gate test
pairs an unowned case with an owned positive control, so removing a gate fails
its unowned test and a gate that refuses everything fails its control.

The node is mocked throughout: nothing here binds or dials :4243.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from ciris_engine.logic.adapters.api.routes import agent as agent_routes
from ciris_engine.logic.adapters.api.routes.setup import complete
from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteRequest
from ciris_engine.logic.adapters.api.routes.system import health
from ciris_engine.logic.infrastructure.handlers import action_dispatcher as dispatcher_module
from ciris_engine.logic.infrastructure.handlers.action_dispatcher import ActionDispatcher
from ciris_engine.logic.processors.core.main_processor import AgentProcessor
from ciris_engine.logic.utils import node_ownership, path_resolution
from ciris_engine.schemas.actions.parameters import SpeakParams
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.processors.states import AgentState
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.runtime.node_ownership import (
    NODE_UNCLAIMED_ERROR,
    OWNER_NOT_VERIFIABLE_ERROR,
    OWNER_STANDING_MIN_SERVER,
    OWNER_STANDING_NO_NODE,
    OWNER_STANDING_UNAVAILABLE,
    OWNER_STANDING_UNREADABLE,
    NodeOwnership,
    NodeOwnershipReading,
    OwnerStanding,
)

#: The real standing reader, taken before any fixture replaces it.
_REAL_STANDING_READ = node_ownership._read_standing_from_node

#: Every test here drives the reader itself; the conftest "owned" stub is off.
pytestmark = pytest.mark.real_node_ownership

#: Shaped like a real Crockford claim PIN. It must never leave the file.
PIN = "7QK4-ZX9M"


def _ownership(reading: NodeOwnershipReading, owner: Optional[str] = None) -> NodeOwnership:
    return NodeOwnership(
        reading=reading,
        owner_key_id=owner,
        node_key_id="ciris-node-abc",
        read_at=datetime.now(timezone.utc),
        claim_pin_file=node_ownership.claim_pin_file(),
    )


class Node:
    """The node's ownership answer, settable per test."""

    def __init__(self) -> None:
        self.reading = NodeOwnershipReading.UNOWNED
        self.reads = 0

    def own(self) -> None:
        self.reading = NodeOwnershipReading.OWNED

    async def read(self) -> NodeOwnership:
        self.reads += 1
        owner = "owner-eric" if self.reading == NodeOwnershipReading.OWNED else None
        return _ownership(self.reading, owner)

    async def standing(self) -> OwnerStanding:
        """An owned node whose owner verifies; the standing tests replace this with the real reader."""
        if self.reading == NodeOwnershipReading.OWNED:
            return OwnerStanding(identity_ref="owner-eric", verifiable=True)
        return OwnerStanding(verifiable=False, reason="node_unclaimed")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A CIRIS_HOME holding the node's claim PIN file."""
    (tmp_path / "claim_pin").write_text(PIN, encoding="utf-8")
    monkeypatch.setattr(path_resolution, "get_ciris_home", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def node(home: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    n = Node()
    monkeypatch.setattr(node_ownership, "_read_from_node", n.read)
    monkeypatch.setattr(node_ownership, "_read_standing_from_node", n.standing)
    monkeypatch.setattr(node_ownership, "_cached", None)
    monkeypatch.setattr(node_ownership, "_last_owned", None)
    monkeypatch.setattr(node_ownership, "_inflight", None)
    monkeypatch.setattr(node_ownership, "_cached_at", 0.0)
    monkeypatch.setattr(node_ownership, "NODE_OWNERSHIP_CACHE_TTL_SECONDS", 0.0)
    monkeypatch.setattr(node_ownership, "NODE_OWNERSHIP_HOLD_TICK_SECONDS", 0.01)
    # A shutdown flag left set by another test in this worker would end the hold.
    from ciris_engine.logic.utils import shutdown_manager

    monkeypatch.setattr(shutdown_manager, "is_global_shutdown_requested", lambda: False)
    return n


async def _until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- reader


@pytest.fixture
def fold_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setattr(node_fold, "fold_status", lambda: {"folded": True, "reachable": True})
    monkeypatch.setattr(node_fold, "node_booting", lambda: False)
    monkeypatch.setattr(node_ownership, "_cached", None)
    monkeypatch.setattr(node_ownership, "_last_owned", None)
    monkeypatch.setattr(node_ownership, "_inflight", None)


def _substrate(monkeypatch: pytest.MonkeyPatch, key_id: Optional[str], node_owner: Any) -> None:
    """The node names its key and answers its owner (`ciris_server.node_owner()`)."""
    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    from ciris_engine.logic.runtime import edge_runtime

    monkeypatch.setattr(edge_runtime, "get_node_key_id", lambda: key_id)
    monkeypatch.setattr(ciris_server, "node_owner", node_owner, raising=False)


@pytest.mark.asyncio
async def test_an_owner_binding_reads_owned(fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _substrate(monkeypatch, "ciris-node-abc", lambda: "owner-eric")
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.OWNED and not state.unclaimed
    assert state.owner_key_id == "owner-eric" and state.node_key_id == "ciris-node-abc"


@pytest.mark.parametrize(
    "key_id, node_owner, reading",
    [
        ("ciris-node-abc", lambda: None, NodeOwnershipReading.UNOWNED),
        ("ciris-node-abc", lambda: "", NodeOwnershipReading.UNOWNED),
        (None, lambda: "owner-eric", NodeOwnershipReading.NO_NODE_KEY),
    ],
)
@pytest.mark.asyncio
async def test_anything_but_an_owner_is_unclaimed(
    fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch, key_id: Any, node_owner: Any, reading: Any
) -> None:
    _substrate(monkeypatch, key_id, node_owner)
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == reading and state.unclaimed


@pytest.mark.asyncio
async def test_no_owner_while_the_node_starts_is_starting_not_unowned(
    fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A restart names its key from disk before compose reads the owner binding (2026-12-19, server 0.7.4 check):
    the agent still holds, but it must not log "this node has no owner" two seconds before it reads owned."""
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setattr(node_fold, "node_booting", lambda: True)
    _substrate(monkeypatch, "ciris-node-abc", lambda: None)
    with caplog.at_level("INFO", logger=node_ownership.logger.name):
        state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.NODE_STARTING and state.unclaimed
    assert "no owner" not in state.unclaimed_message()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    standing = await node_ownership.binding_in_place(fresh=True)
    assert not standing.verifiable and not standing.checked


@pytest.mark.asyncio
async def test_a_read_error_is_unclaimed(fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ambiguous() -> str:
        raise RuntimeError("federation_ambiguous_node_owner")

    _substrate(monkeypatch, "ciris-node-abc", ambiguous)
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.READ_ERROR and state.unclaimed


@pytest.mark.asyncio
async def test_a_slow_read_is_bounded_and_unclaimed_and_does_not_block_the_loop(
    fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow() -> str:
        time.sleep(0.5)
        return "owner-eric"

    _substrate(monkeypatch, "ciris-node-abc", slow)
    monkeypatch.setattr(node_ownership, "NODE_OWNERSHIP_READ_TIMEOUT_SECONDS", 0.05)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    t = asyncio.create_task(ticker())
    state = await node_ownership.node_owned(fresh=True)
    t.cancel()
    assert state.reading == NodeOwnershipReading.READ_TIMEOUT and state.unclaimed
    assert ticks >= 3, "the substrate call ran on the event loop"


@pytest.mark.asyncio
async def test_fold_off_is_unowned_and_held(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CIRIS_NODE_FOLD=false: no node, no owner. Held, like the halt latch reads it halted; no bypass."""
    from ciris_engine.logic.runtime import node_fold

    monkeypatch.setenv("CIRIS_NODE_FOLD", "false")
    assert node_fold.fold_status() is None
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.NO_NODE
    assert state.unclaimed


@pytest.mark.asyncio
async def test_fold_off_holds_the_processor(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.utils import shutdown_manager

    monkeypatch.setenv("CIRIS_NODE_FOLD", "false")
    monkeypatch.setattr(node_ownership, "NODE_OWNERSHIP_HOLD_TICK_SECONDS", 0.01)
    monkeypatch.setattr(shutdown_manager, "is_global_shutdown_requested", lambda: False)
    fake = _processor()
    task = asyncio.create_task(AgentProcessor.start_processing(fake, num_rounds=1))
    await asyncio.sleep(0.1)
    assert not task.done()
    fake.state_manager.transition_to.assert_not_awaited()
    fake._stop_event.set()
    await asyncio.wait_for(task, timeout=2)


def test_the_owned_answer_comes_only_from_the_pytest_stub() -> None:
    """The reader has no test mode: no pytest, env or flag check can make it say "owned".

    "owned" without a node exists only as the autouse stub in tests/conftest.py.
    """
    import inspect

    source = inspect.getsource(node_ownership)
    for marker in ("pytest", "PYTEST", "TESTING", "environ", "getenv"):
        assert marker not in source, f"the reader consults {marker!r}"
    conftest = (Path(__file__).resolve().parents[3] / "conftest.py").read_text(encoding="utf-8")
    assert "def _stub_node_ownership(" in conftest and "real_node_ownership" in conftest


@pytest.mark.asyncio
async def test_the_conftest_stub_is_lifted_by_the_marker(home: Path) -> None:
    """This module opts out, so the real reader answers: fold-off here is held, not stubbed owned."""
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.NO_NODE


@pytest.mark.asyncio
async def test_a_folded_process_that_cannot_read_its_node_holds(
    fold_on: None, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ciris_engine.logic.runtime import edge_runtime

    def unanswered() -> str:
        raise RuntimeError("no node")

    monkeypatch.setattr(edge_runtime, "get_node_key_id", unanswered)
    state = await node_ownership.node_owned(fresh=True)
    assert state.reading == NodeOwnershipReading.READ_ERROR and state.unclaimed


# --------------------------------------------------------------------------- processor start


def _processor() -> Any:
    fake = MagicMock()
    fake._processing_task = None
    fake._stop_event = asyncio.Event()
    fake._ensure_stop_event = MagicMock()
    fake._come_up_paused_if_owner_paused = AsyncMock()  # the owner pause (b815a23fc) runs before the hold
    fake.state_manager.get_state.return_value = AgentState.SHUTDOWN
    # Recording the transition and then failing it ends start_processing right
    # after the hold: the transition is the first step past the hold.
    fake.state_manager.transition_to = AsyncMock(return_value=False)
    return fake


@pytest.mark.asyncio
async def test_unowned_the_processor_holds_before_wakeup_then_starts_once_claimed(node: Node) -> None:
    fake = _processor()
    task = asyncio.create_task(AgentProcessor.start_processing(fake, num_rounds=1))
    await _until(lambda: node.reads >= 3 or task.done())
    assert not task.done(), "the processor did not hold on an unowned node"
    fake.state_manager.transition_to.assert_not_awaited()

    node.own()
    await asyncio.wait_for(task, timeout=2)
    fake.state_manager.transition_to.assert_awaited()


@pytest.mark.asyncio
async def test_owned_the_processor_starts_at_once(node: Node) -> None:
    node.own()
    fake = _processor()
    await asyncio.wait_for(AgentProcessor.start_processing(fake, num_rounds=1), timeout=2)
    fake.state_manager.transition_to.assert_awaited()


@pytest.mark.asyncio
async def test_a_stop_while_held_never_starts_the_processor(node: Node) -> None:
    fake = _processor()
    task = asyncio.create_task(AgentProcessor.start_processing(fake, num_rounds=1))
    await _until(lambda: node.reads >= 1 or task.done())
    assert not task.done()
    fake._stop_event.set()
    await asyncio.wait_for(task, timeout=2)
    fake.state_manager.transition_to.assert_not_awaited()


# --------------------------------------------------------------------------- intake


def _intake_patches(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(agent_routes, "_check_send_messages_permission", lambda auth, request: None)
    created = AsyncMock(side_effect=AssertionError("a message was created on an unowned node"))
    monkeypatch.setattr(agent_routes, "_create_interaction_message", created)
    return created


@pytest.mark.parametrize("route", ["interact", "submit_message"])
@pytest.mark.asyncio
async def test_unowned_intake_is_423_node_unclaimed(node: Node, monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    created = _intake_patches(monkeypatch)
    body = (agent_routes.InteractRequest if route == "interact" else agent_routes.MessageRequest)(message="hello")
    with pytest.raises(HTTPException) as exc:
        await getattr(agent_routes, route)(MagicMock(), body, MagicMock())
    assert exc.value.status_code == 423
    assert exc.value.detail["error"] == NODE_UNCLAIMED_ERROR
    assert exc.value.detail["claim_pin_file"].endswith("claim_pin")
    assert exc.value.detail["upgrade_claim_routes"] == ["POST /v1/self/identity", "POST /v1/self/upgrade-owner"]
    assert "/v1/self/upgrade-owner" in exc.value.detail["message"]
    created.assert_not_awaited()


@pytest.mark.parametrize("route", ["interact", "submit_message"])
@pytest.mark.asyncio
async def test_owned_intake_admits(node: Node, monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    node.own()
    created = _intake_patches(monkeypatch)
    body = (agent_routes.InteractRequest if route == "interact" else agent_routes.MessageRequest)(message="hello")
    with pytest.raises(AssertionError, match="a message was created"):
        await getattr(agent_routes, route)(MagicMock(), body, MagicMock())
    created.assert_awaited_once()


# --------------------------------------------------------------------------- act gate


@pytest.fixture
def audit() -> MagicMock:
    mock = MagicMock()

    async def log_action(action_type: Any, context: Any, outcome: str) -> AuditEntryResult:
        return AuditEntryResult(
            entry_id=f"audit-{action_type.value}",
            sequence_number=7,
            entry_hash="hash",
            previous_hash=None,
            signature="sig",
            signing_key_id="key",
        )

    mock.log_action = AsyncMock(side_effect=log_action)
    return mock


@pytest.fixture
def handler() -> MagicMock:
    h = MagicMock()
    h.handle = AsyncMock(return_value=None)
    h.dependencies = None
    return h


@pytest.fixture
def thought_status(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    writes: List[Any] = []

    def update(thought_id: str, status: Any, occurrence_id: str = "default", final_action: Any = None) -> bool:
        writes.append((thought_id, status))
        return True

    monkeypatch.setattr(dispatcher_module.persistence, "update_thought_status", update)
    monkeypatch.setattr(dispatcher_module.persistence, "get_thought_by_id", lambda *a, **k: None)
    return writes


@pytest.fixture
def action_results(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    seen: List[Any] = []

    async def complete_step(self: Any, thought_item: Any, dispatch_result: Any, **kwargs: Any) -> Any:
        seen.append(dispatch_result)
        return dispatch_result

    monkeypatch.setattr(ActionDispatcher, "_action_complete_step", complete_step)
    return seen


def _thought() -> Thought:
    now = datetime(2026, 10, 15, tzinfo=timezone.utc).isoformat()
    return Thought(
        thought_id="th-1",
        source_task_id="task-1",
        content="hello",
        status=ThoughtStatus.PROCESSING,
        created_at=now,
        updated_at=now,
    )


def _ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.task_id = "task-1"
    ctx.model_dump.return_value = {"task_id": "task-1", "channel_id": "api_u1"}
    return ctx


def _speak() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content="hi"), rationale="r"
    )


@pytest.mark.asyncio
async def test_unowned_an_act_is_refused_recorded_and_traced(
    node: Node, handler: MagicMock, audit: MagicMock, thought_status: List[Any], action_results: List[Any]
) -> None:
    dispatcher = ActionDispatcher(handlers={HandlerActionType.SPEAK: handler}, audit_service=audit)
    response = await dispatcher.dispatch(_speak(), _thought(), _ctx())

    handler.handle.assert_not_awaited()
    assert response.success is False
    assert response.error == f"{NODE_UNCLAIMED_ERROR}:unowned"
    assert response.action_parameters["node_ownership_reading"] == "unowned"
    assert audit.log_action.await_args.kwargs["outcome"] == f"refused:{NODE_UNCLAIMED_ERROR}:unowned"
    assert audit.log_action.await_args.kwargs["context"].parameters["refused"] == NODE_UNCLAIMED_ERROR
    assert action_results == [response], "a refused act emits exactly one terminal ACTION_RESULT"
    assert thought_status == [("th-1", ThoughtStatus.PENDING)]


@pytest.mark.asyncio
async def test_owned_the_act_runs(
    node: Node, handler: MagicMock, audit: MagicMock, thought_status: List[Any], action_results: List[Any]
) -> None:
    node.own()
    dispatcher = ActionDispatcher(handlers={HandlerActionType.SPEAK: handler}, audit_service=audit)
    response = await dispatcher.dispatch(_speak(), _thought(), _ctx())
    handler.handle.assert_awaited_once()
    assert response.success is True
    assert response.error is None


# --------------------------------------------------------------------------- setup completion


_SETUP = {
    "template_id": "default",
    "enabled_adapters": ["api"],
    "adapter_config": {},
    "admin_username": "owner",
    "admin_password": "Password-12345",
    "system_admin_password": "Admin-67890",
    "llm_provider": "openai",
    "llm_api_key": "sk-test",
}


@pytest.fixture
def setup_rig(home: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """complete_setup with the config write, engine and user creation mocked."""
    from ciris_engine.logic.persistence.models import graph

    config = home / ".env"

    saves: list[Any] = []

    def save(setup: Any) -> Path:
        saves.append(setup)
        config.write_text('CIRIS_CONFIGURED="true"\n', encoding="utf-8")
        return config

    users = AsyncMock()
    monkeypatch.setattr(complete, "_save_and_reload_config", save)
    monkeypatch.setattr(complete, "_create_setup_users", users)
    monkeypatch.setattr(complete, "_schedule_runtime_resume", AsyncMock())
    monkeypatch.setattr(complete, "get_sqlite_db_full_path", lambda cfg: str(home / "ciris_engine.db"))
    monkeypatch.setattr(graph, "get_persist_engine", lambda: SimpleNamespace(local_derived_key_id=lambda: "agent-k"))
    request = MagicMock()
    request.app.state.audit_service = None
    request.app.state.auth_service = None
    request.headers = {}
    monkeypatch.setattr(complete, "_try_get_ingress_user", AsyncMock(return_value=(None, None, None)))
    return SimpleNamespace(config=config, users=users, request=request, saves=saves)


@pytest.mark.asyncio
async def test_unowned_setup_complete_is_409_and_mints_no_root(node: Node, setup_rig: SimpleNamespace) -> None:
    with pytest.raises(HTTPException) as exc:
        await complete.complete_setup(SetupCompleteRequest(**_SETUP), setup_rig.request, MagicMock())
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == NODE_UNCLAIMED_ERROR
    assert exc.value.detail["message"].startswith("node_unclaimed: claim the node first")
    assert exc.value.detail["upgrade_claim_routes"] == ["POST /v1/self/identity", "POST /v1/self/upgrade-owner"]
    setup_rig.users.assert_not_awaited()
    assert setup_rig.saves == [], "the decision is asked before the config is written: a kill cannot strand it"
    assert not setup_rig.config.exists(), "nothing was written, so the next attempt is still first-run"


@pytest.mark.asyncio
async def test_owned_setup_complete_creates_users(node: Node, setup_rig: SimpleNamespace) -> None:
    """Owned: unchanged, so `_create_setup_users` (and its same-name adoption) runs as before."""
    node.own()
    result = await complete.complete_setup(SetupCompleteRequest(**_SETUP), setup_rig.request, MagicMock())
    assert result.data.status == "completed"
    setup_rig.users.assert_awaited_once()


# ----------------------------------------------- setup completion: the owner binding is in place (Eric, 2026-12-04)


class _Server:
    """Stands in for the ciris_server module: `owner_standing` answers, raises, or (when None) is absent."""

    def __init__(self, answer: Any = None, raises: Optional[Exception] = None, present: bool = True) -> None:
        self.calls = 0
        if present:

            def owner_standing() -> Any:
                self.calls += 1
                if raises is not None:
                    raise raises
                return answer

            self.owner_standing = owner_standing


@pytest.fixture
def real_standing(node: Node, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real standing reader over a fake ciris_server, on an OWNED node (so only the standing gate can refuse)."""
    import sys

    from ciris_engine.logic.runtime import node_fold

    node.own()
    monkeypatch.setattr(node_ownership, "_read_standing_from_node", _REAL_STANDING_READ)
    monkeypatch.setattr(node_fold, "fold_status", lambda: object())

    def install(server: _Server) -> _Server:
        monkeypatch.setitem(sys.modules, "ciris_server", server)
        return server

    return install


async def _refused(setup_rig: SimpleNamespace) -> Any:
    with pytest.raises(HTTPException) as exc:
        await complete.complete_setup(SetupCompleteRequest(**_SETUP), setup_rig.request, MagicMock())
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == OWNER_NOT_VERIFIABLE_ERROR
    setup_rig.users.assert_not_awaited()
    assert setup_rig.saves == [], "the decision is asked before the config is written: a kill cannot strand it"
    assert not setup_rig.config.exists(), "setup stays open: nothing was written"
    return exc.value.detail


@pytest.mark.asyncio
async def test_verifiable_owner_lets_setup_complete(real_standing: Any, setup_rig: SimpleNamespace) -> None:
    server = real_standing(_Server({"identity_ref": "owner-eric", "verifiable": True, "reason": None}))
    result = await complete.complete_setup(SetupCompleteRequest(**_SETUP), setup_rig.request, MagicMock())
    assert result.data.status == "completed"
    assert server.calls == 1, "the gate asked the node, once"
    setup_rig.users.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason, identity_ref",
    [
        ("node_unclaimed", None),
        ("verify_unknown_key", "owner-eric"),
        ("verify_signer_revoked", "owner-eric"),
        ("verify_signer_not_covered", "owner-eric"),
        ("verify_signer_waiting", "owner-eric"),
        ("verify_not_identity_ref", "owner-eric"),
    ],
)
async def test_unverifiable_owner_keeps_setup_open_and_says_why(
    reason: str, identity_ref: Optional[str], real_standing: Any, setup_rig: SimpleNamespace
) -> None:
    real_standing(_Server({"identity_ref": identity_ref, "verifiable": False, "reason": reason}))
    detail = await _refused(setup_rig)
    assert detail["reason"] == reason
    assert detail["checked"] is True
    assert detail["owner_identity_ref"] == identity_ref
    assert detail["message"].startswith(f"{reason}: ")


@pytest.mark.asyncio
async def test_a_directory_that_cannot_be_read_is_not_yet(real_standing: Any, setup_rig: SimpleNamespace) -> None:
    real_standing(_Server(raises=RuntimeError("directory read failed")))
    detail = await _refused(setup_rig)
    assert detail["reason"] == OWNER_STANDING_UNREADABLE
    assert detail["checked"] is False, "a raise is 'could not check yet', never a settled no"
    assert "directory read failed" in detail["message"]


@pytest.mark.asyncio
async def test_a_server_without_owner_standing_fails_closed(real_standing: Any, setup_rig: SimpleNamespace) -> None:
    real_standing(_Server(present=False))
    detail = await _refused(setup_rig)
    assert detail["reason"] == OWNER_STANDING_UNAVAILABLE
    assert detail["checked"] is False
    assert f"ciris-server >= {OWNER_STANDING_MIN_SERVER}" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        None,
        "yes",
        {"identity_ref": "owner-eric", "reason": None},
        {"identity_ref": "owner-eric", "verifiable": 1, "reason": None},
        {"identity_ref": "owner-eric", "verifiable": "true", "reason": None},
    ],
)
async def test_only_the_literal_true_is_a_yes(answer: Any, real_standing: Any, setup_rig: SimpleNamespace) -> None:
    """An answer that is not the documented shape is a failed read, not a pass."""
    real_standing(_Server(answer))
    detail = await _refused(setup_rig)
    assert detail["reason"] == OWNER_STANDING_UNREADABLE and detail["checked"] is False


@pytest.mark.asyncio
async def test_no_node_has_no_owner_standing(real_standing: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.runtime import node_fold

    server = real_standing(_Server({"identity_ref": "owner-eric", "verifiable": True, "reason": None}))
    monkeypatch.setattr(node_fold, "fold_status", lambda: None)
    standing = await node_ownership.owner_standing()
    assert standing.verifiable is False and standing.reason == OWNER_STANDING_NO_NODE and standing.checked is False
    assert server.calls == 0


# ------------------------------------- one decision, every path out of setup (Eric, 2026-12-04; binding_in_place)


class _Standing:
    """A settable owner standing on an OWNED node."""

    def __init__(self, node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
        node.own()
        self.answer = OwnerStanding(identity_ref="owner-eric", verifiable=False, reason="verify_unknown_key")
        self.reads = 0
        monkeypatch.setattr(node_ownership, "_read_standing_from_node", self.read)

    async def read(self) -> OwnerStanding:
        self.reads += 1
        return self.answer

    def verify(self) -> None:
        self.answer = OwnerStanding(identity_ref="owner-eric", verifiable=True)


@pytest.fixture
def standing(node: Node, monkeypatch: pytest.MonkeyPatch) -> _Standing:
    return _Standing(node, monkeypatch)


@pytest.mark.asyncio
async def test_the_one_decision_unowned_owned_and_verifiable(node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
    unowned = await node_ownership.binding_in_place()
    assert unowned.verifiable is False and unowned.reason == NODE_UNCLAIMED_ERROR
    assert unowned.claim_message and "has no owner" in unowned.claim_message
    held = _Standing(node, monkeypatch)
    not_yet = await node_ownership.binding_in_place()
    assert not_yet.verifiable is False and not_yet.reason == "verify_unknown_key" and not_yet.claim_message is None
    held.verify()
    assert (await node_ownership.binding_in_place()).verifiable is True


def test_every_path_out_of_setup_asks_the_one_decision() -> None:
    """The four callers, and no second reader of the standing anywhere in the product."""
    import inspect

    from ciris_engine.logic.adapters.api.routes.setup import config as setup_config
    from ciris_engine.logic.setup import wizard

    assert "binding_in_place()" in inspect.getsource(complete.complete_setup)
    assert "binding_in_place()" in inspect.getsource(setup_config.update_config)
    assert "binding_in_place_blocking()" in inspect.getsource(wizard.run_setup_wizard)
    assert "binding_in_place(" in inspect.getsource(node_ownership.hold_until_node_owned)
    root = Path(node_ownership.__file__).resolve().parents[2]
    readers = sorted(
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if "owner_standing(" in p.read_text(encoding="utf-8") and p.name != "node_ownership.py"
    )
    assert readers == [], f"owner standing is read outside the one decision: {readers}"


@pytest.mark.asyncio
async def test_owned_but_not_verifiable_the_processor_holds_then_starts(standing: _Standing) -> None:
    """The start hold is the same decision: an owner whose signature would not verify starts nothing."""
    stop = asyncio.Event()
    held = asyncio.ensure_future(node_ownership.hold_until_node_owned(stop))
    await _until(lambda: standing.reads >= 2)
    assert not held.done(), "owned is not enough: the binding must be verifiable"
    standing.verify()
    assert await asyncio.wait_for(held, timeout=5.0) is True


@pytest.mark.asyncio
async def test_a_stop_while_held_on_the_binding_never_starts(standing: _Standing) -> None:
    stop = asyncio.Event()
    held = asyncio.ensure_future(node_ownership.hold_until_node_owned(stop))
    await _until(lambda: standing.reads >= 1)
    stop.set()
    assert await asyncio.wait_for(held, timeout=5.0) is False


async def _put_config(setup_rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    from ciris_engine.logic.adapters.api.routes.setup import config as setup_config

    def save(setup: Any) -> Path:
        setup_rig.config.write_text('CIRIS_CONFIGURED="true"\n', encoding="utf-8")
        return setup_rig.config

    monkeypatch.setattr(complete, "_save_setup_config", save)
    return await setup_config.update_config(SetupCompleteRequest(**_SETUP), MagicMock())


@pytest.mark.asyncio
async def test_put_config_writes_only_with_the_binding_in_place(
    standing: _Standing, setup_rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(HTTPException) as exc:
        await _put_config(setup_rig, monkeypatch)
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == OWNER_NOT_VERIFIABLE_ERROR and exc.value.detail["reason"] == "verify_unknown_key"
    assert not setup_rig.config.exists(), "nothing was marked configured"
    standing.verify()
    result = await _put_config(setup_rig, monkeypatch)
    assert result.data["status"] == "updated" and setup_rig.config.exists()


@pytest.mark.asyncio
async def test_put_config_on_an_unowned_node_is_409_node_unclaimed(
    node: Node, setup_rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(HTTPException) as exc:
        await _put_config(setup_rig, monkeypatch)
    assert exc.value.status_code == 409 and exc.value.detail["error"] == NODE_UNCLAIMED_ERROR
    assert not setup_rig.config.exists()


def _run_cli_wizard(home: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from ciris_engine.logic.setup import first_run, wizard

    env = home / "cli.env"
    monkeypatch.setattr(first_run, "get_default_config_path", lambda: env)
    monkeypatch.setattr(wizard, "prompt_language_and_location", lambda: ("en", None, None, None))
    monkeypatch.setattr(wizard, "prompt_llm_configuration", lambda: ("openai", "sk-test", "", "gpt-4"))
    assert wizard.run_setup_wizard() == env
    return env.read_text(encoding="utf-8")


def test_the_cli_wizard_marks_configured_only_with_the_binding_in_place(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = OwnerStanding(identity_ref="owner-eric", verifiable=False, reason="verify_signer_waiting")
    monkeypatch.setattr(node_ownership, "binding_in_place_blocking", lambda: answer)
    content = _run_cli_wizard(home, monkeypatch)
    assert "CIRIS_CONFIGURED" not in content, "the settings are saved; the agent is still in setup"
    assert "OPENAI_API_KEY" in content or "sk-test" in content
    out = capsys.readouterr().out
    assert "SETUP IS STILL OPEN" in out and "verify_signer_waiting" in out and "SETUP COMPLETE" not in out

    answer = OwnerStanding(identity_ref="owner-eric", verifiable=True)
    monkeypatch.setattr(node_ownership, "binding_in_place_blocking", lambda: answer)
    (home / "cli.env").unlink()
    assert 'CIRIS_CONFIGURED="true"' in _run_cli_wizard(home, monkeypatch)
    assert "SETUP COMPLETE" in capsys.readouterr().out


def test_the_blocking_decision_never_raises_and_never_says_yes_on_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*, fresh: bool = True) -> OwnerStanding:
        raise RuntimeError("no node here")

    monkeypatch.setattr(node_ownership, "binding_in_place", boom)
    answer = node_ownership.binding_in_place_blocking()
    assert answer.verifiable is False and answer.checked is False and answer.reason == OWNER_STANDING_UNREADABLE


def test_the_env_file_is_not_marked_configured_unless_told(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.setup import first_run, wizard

    monkeypatch.setattr(first_run, "get_default_config_path", lambda: home / "r.env")
    assert "CIRIS_CONFIGURED" not in wizard.render_env_file("openai", "k", "", "m")[1]
    assert 'CIRIS_CONFIGURED="true"' in wizard.render_env_file("openai", "k", "", "m", configured=True)[1]


@pytest.mark.asyncio
async def test_add_device_setup_without_owner_password_completes(node: Node, setup_rig: SimpleNamespace) -> None:
    """Add-device claims carry no owner password and no OAuth (CIRISServer FSD/ADD_DEVICE.md §4.2).

    The node owns the owner's credential, so setup must not refuse for its absence.
    """
    node.own()
    add_device = {k: v for k, v in _SETUP.items() if k not in ("admin_password", "system_admin_password")}
    result = await complete.complete_setup(SetupCompleteRequest(**add_device), setup_rig.request, MagicMock())
    assert result.data.status == "completed"
    setup_rig.users.assert_awaited_once()


@pytest.mark.asyncio
async def test_short_system_admin_password_still_refused(node: Node, setup_rig: SimpleNamespace) -> None:
    """The local admin replacement keeps its minimum length."""
    from fastapi import HTTPException

    node.own()
    with pytest.raises(HTTPException) as exc_info:
        await complete.complete_setup(
            SetupCompleteRequest(**{**_SETUP, "system_admin_password": "short"}), setup_rig.request, MagicMock()
        )
    assert exc_info.value.status_code == 400
    setup_rig.users.assert_not_awaited()


# --------------------------------------------------------------------------- health + the PIN


@pytest.mark.asyncio
async def test_health_names_what_is_missing(node: Node) -> None:
    warnings = await health._node_unclaimed_warnings()
    assert [w.code for w in warnings] == [NODE_UNCLAIMED_ERROR]
    message = warnings[0].message
    assert "claim_pin" in message and "/v1/setup/claim-remote" in message
    assert message.index("/v1/self/identity") < message.index("/v1/self/upgrade-owner"), "both claim paths, in order"
    node.own()
    assert await health._node_unclaimed_warnings() == []


@pytest.mark.asyncio
async def test_the_pin_value_never_appears_in_a_log_or_a_body(
    node: Node,
    setup_rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    handler: MagicMock,
    audit: MagicMock,
    thought_status: List[Any],
    action_results: List[Any],
) -> None:
    caplog.set_level(logging.DEBUG)
    bodies: List[str] = []

    # The real edge-logging reader, over the mocked node.
    monkeypatch.setattr(node_ownership, "_cached", None)
    monkeypatch.setattr(node_ownership, "_last_owned", None)
    monkeypatch.setattr(node_ownership, "_inflight", None)
    await node_ownership.node_owned(fresh=True)

    _intake_patches(monkeypatch)
    with pytest.raises(HTTPException) as intake:
        await agent_routes.interact(MagicMock(), agent_routes.InteractRequest(message="hi"), MagicMock())
    bodies.append(json.dumps(intake.value.detail))

    with pytest.raises(HTTPException) as setup:
        await complete.complete_setup(SetupCompleteRequest(**_SETUP), setup_rig.request, MagicMock())
    bodies.append(json.dumps(setup.value.detail))

    bodies.extend(w.model_dump_json() for w in await health._node_unclaimed_warnings())

    dispatcher = ActionDispatcher(handlers={HandlerActionType.SPEAK: handler}, audit_service=audit)
    refused = await dispatcher.dispatch(_speak(), _thought(), _ctx())
    bodies.append(refused.model_dump_json())

    pin_file = str(node_ownership.claim_pin_file())
    assert (Path(pin_file)).read_text() == PIN  # the PIN is there to be leaked
    assert any("node has no owner" in r.getMessage() and pin_file in r.getMessage() for r in caplog.records)
    for body in bodies[:3]:
        assert pin_file in body, "the body says where the PIN is"
    for text in bodies + [r.getMessage() for r in caplog.records]:
        assert PIN not in text and PIN.replace("-", "") not in text
