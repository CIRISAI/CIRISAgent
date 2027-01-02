"""Unit tests for Wise Authority Service."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from ciris_engine.logic.services.governance.wise_authority import WiseAuthorityService
from ciris_engine.logic.services.infrastructure.authentication import AuthenticationService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.services.authority_core import (
    DeferralApprovalContext,
    DeferralRequest,
    DeferralResponse,
    DeferralVerification,
    GuidanceRequest,
    GuidanceResponse,
    WARole,
)
from ciris_engine.schemas.services.context import GuidanceContext
from ciris_engine.schemas.services.core import ServiceCapabilities, ServiceStatus


@pytest.fixture
def time_service():
    """Create a time service for testing."""
    return TimeService()


@pytest.fixture
def temp_db():
    """Provide a temporary DB path for testing.

    Post-2.9.0 the SQLite bootstrap layer is gone — `initialize_database`
    just bootstraps persist's Engine, which creates the `cirislens.*` /
    `cirisgraph.*` schema via its own sqlx migrations. The persist Engine
    for the WA deferral path is wired by the `wise_authority_service`
    fixture below; this fixture only hands out a path.
    """
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    # Remove the empty file so persist's first connect creates it cleanly.
    if os.path.exists(db_path):
        os.unlink(db_path)

    yield db_path
    for ext in ("", "-wal", "-shm"):
        p = db_path + ext
        if os.path.exists(p):
            os.unlink(p)


@pytest_asyncio.fixture
async def auth_service(temp_db, time_service):
    """Create an authentication service for testing."""
    service = AuthenticationService(db_path=temp_db, time_service=time_service, key_dir=None)
    await service.start()

    # Mock some methods for testing
    service.get_wa = AsyncMock(
        return_value=MagicMock(
            wa_id="wa-2025-06-24-TEST01", role=WARole.AUTHORITY, active=True, created_at=datetime.now(timezone.utc)
        )
    )
    service.bootstrap_if_needed = AsyncMock()

    yield service
    await service.stop()


@pytest_asyncio.fixture
async def wise_authority_service(auth_service, time_service, temp_db):
    """Create a wise authority service for testing.

    Also wires a ciris-persist Engine pointed at the temp DB so the WA
    deferral path (routed through `engine.task_*` post-2.9.0 absorption,
    CIRISAgent#763) can find a real engine. Wired here (rather than in
    `temp_db`) so the AuthenticationService start path runs without
    persist interference.
    """
    import ciris_engine.logic.persistence.models.graph as _graph_mod
    from ciris_engine.logic.persistence._substrate import Engine, reset_engine  # type: ignore[import-untyped]
    from ciris_engine.logic.persistence.models.graph import set_persist_engine

    prior_engine = _graph_mod._engine
    prior_dsn = _graph_mod._engine_dsn
    reset_engine()  # un-pin any engine a prior fixture wired (process-singleton)
    persist_engine = Engine(f"sqlite:///{temp_db}", "test-key")
    set_persist_engine(persist_engine, dsn=f"sqlite:///{temp_db}")

    try:
        service = WiseAuthorityService(time_service=time_service, auth_service=auth_service, db_path=temp_db)
        yield service
    finally:
        _graph_mod._engine = prior_engine
        _graph_mod._engine_dsn = prior_dsn


def _insert_task_via_persist(
    task_id: str,
    channel_id: str,
    description: str,
    status: str,
    priority: int,
    created_at_iso: str,
    updated_at_iso: str,
    agent_occurrence_id: str = "default",
    context: dict | None = None,
) -> None:
    """Insert a task into the persist substrate.

    Mirrors the legacy raw `INSERT INTO tasks` rows that pre-2.9.0 tests
    used to seed the WA deferral path. Routed through `engine.task_upsert`
    so the migrated WA service code finds the row in cirislens_tasks.
    """
    import json as _json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    assert engine is not None, "persist engine must be wired for test"

    payload: dict = {
        "task_id": task_id,
        "channel_id": channel_id,
        "agent_occurrence_id": agent_occurrence_id,
        "description": description,
        "status": status,
        "priority": priority,
        "created_at": created_at_iso,
        "updated_at": updated_at_iso,
    }
    if context is not None:
        payload["context"] = context
    engine.task_upsert(_json.dumps(payload))


@pytest.mark.asyncio
async def test_wise_authority_lifecycle(wise_authority_service):
    """Test WiseAuthorityService start/stop lifecycle."""
    # Start
    await wise_authority_service.start()
    # Service should be ready
    assert wise_authority_service._started is True
    assert await wise_authority_service.is_healthy()

    # Stop
    await wise_authority_service.stop()
    # Should complete without error
    assert wise_authority_service._started is False


@pytest.mark.asyncio
async def test_check_authorization(wise_authority_service, auth_service):
    """Test authorization checking."""
    await wise_authority_service.start()

    # Test ROOT authorization - can do everything
    auth_service.get_wa.return_value = MagicMock(wa_id="wa-2025-06-24-ROOT01", role=WARole.ROOT, active=True)
    assert await wise_authority_service.check_authorization("wa-2025-06-24-ROOT01", "mint_wa") is True
    assert await wise_authority_service.check_authorization("wa-2025-06-24-ROOT01", "approve_deferrals") is True

    # Test AUTHORITY authorization - can't mint WAs
    auth_service.get_wa.return_value = MagicMock(wa_id="wa-2025-06-24-AUTH01", role=WARole.AUTHORITY, active=True)
    assert await wise_authority_service.check_authorization("wa-2025-06-24-AUTH01", "approve_deferrals") is True
    assert await wise_authority_service.check_authorization("wa-2025-06-24-AUTH01", "mint_wa") is False

    # Test OBSERVER authorization - limited permissions
    auth_service.get_wa.return_value = MagicMock(wa_id="wa-2025-06-24-OBS01", role=WARole.OBSERVER, active=True)
    assert await wise_authority_service.check_authorization("wa-2025-06-24-OBS01", "read") is True
    assert await wise_authority_service.check_authorization("wa-2025-06-24-OBS01", "send_message") is True
    assert await wise_authority_service.check_authorization("wa-2025-06-24-OBS01", "approve_deferrals") is False


@pytest.mark.asyncio
async def test_request_approval(wise_authority_service, time_service, auth_service, temp_db):
    """Test requesting approval for actions."""
    await wise_authority_service.start()

    # Create task in database for deferral
    _insert_task_via_persist(
        task_id="task-123",
        channel_id="test-channel",
        description="Test task",
        status="active",
        priority=0,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
    )

    # Test auto-approval for ROOT
    auth_service.get_wa.return_value = MagicMock(wa_id="wa-2025-06-24-ROOT01", role=WARole.ROOT, active=True)

    context = DeferralApprovalContext(
        task_id="task-123",
        thought_id="thought-456",
        action_name="read_data",
        action_params={"resource": "public_data"},
        requester_id="wa-2025-06-24-ROOT01",
        channel_id="test-channel",
    )

    # ROOT should auto-approve
    approved = await wise_authority_service.request_approval("read_data", context)
    assert approved is True

    # Test deferral for unauthorized action
    # Update mock to return OBSERVER
    auth_service.get_wa.return_value = MagicMock(wa_id="wa-2025-06-24-OBS01", role=WARole.OBSERVER, active=True)

    context.requester_id = "wa-2025-06-24-OBS01"  # Observer can't approve
    approved = await wise_authority_service.request_approval("approve_deferrals", context)
    assert approved is False

    # Should have created a deferral
    pending = await wise_authority_service.get_pending_deferrals()
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_send_deferral(wise_authority_service, time_service, temp_db):
    """Test sending deferrals."""
    await wise_authority_service.start()

    # First create a task in the database
    _insert_task_via_persist(
        task_id="task-789",
        channel_id="test-channel",
        description="Test task",
        status="active",
        priority=0,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
    )

    # Create a deferral request
    deferral = DeferralRequest(
        task_id="task-789",
        thought_id="thought-101",
        reason="Requires human review for sensitive action",
        defer_until=time_service.now() + timedelta(hours=24),
        context={"action": "delete_user_data", "user_id": "user-123"},
    )

    # Send deferral
    deferral_id = await wise_authority_service.send_deferral(deferral)

    assert deferral_id is not None
    assert deferral_id.startswith("defer_")
    # Verify deferral was created
    pending = await wise_authority_service.get_pending_deferrals()
    assert len(pending) == 1
    assert any(d.deferral_id == deferral_id for d in pending)


@pytest.mark.asyncio
async def test_a_long_reason_and_context_come_back_whole_from_the_list_route(
    wise_authority_service, time_service, temp_db
):
    """GET /v1/wa/deferrals hands the WA the whole reason and the whole contested
    draft, not their first 200 characters (#1366 item 6)."""
    from types import SimpleNamespace

    from ciris_engine.logic.adapters.api.routes import wa as wa_routes

    await wise_authority_service.start()
    _insert_task_via_persist(
        task_id="task-long",
        channel_id="test-channel",
        description="Long reason task",
        status="active",
        priority=0,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
    )
    reason = "".join(chr(ord("a") + i % 26) for i in range(1000))
    draft = "The drafted reply. " * 60  # ~1,140 characters
    await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-long",
            thought_id="thought-long",
            reason=reason,
            defer_until=time_service.now() + timedelta(hours=1),
            context={"last_draft": draft, "prior_veto_reasons": "[depth 1] coherence: " + "v" * 700},
        )
    )

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(wise_authority_service=wise_authority_service)))
    response = await wa_routes.get_deferrals(request, SimpleNamespace(user_id="admin", role=UserRole.ADMIN), None)  # type: ignore[arg-type]

    listed = [d for d in response.data.deferrals if d.task_id == "task-long"]
    assert len(listed) == 1
    assert listed[0].reason == reason
    assert listed[0].question == reason
    assert listed[0].context["last_draft"] == draft
    assert listed[0].context["prior_veto_reasons"] == "[depth 1] coherence: " + "v" * 700


@pytest.mark.asyncio
async def test_a_proposed_amendment_rides_from_dsaspdma_into_the_listing(wise_authority_service, time_service, temp_db):
    """DSASPDMA's typed proposed_amendment reaches GET /v1/wa/deferrals as context.proposed_amendment,
    and the list says exact amendment text is supported (client 0.5.243)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from ciris_engine.logic.adapters.api.routes import wa as wa_routes
    from ciris_engine.logic.dma.dsaspdma import DSASPDMAEvaluator, DSASPDMALLMResult
    from ciris_engine.logic.handlers.control.defer_handler import DeferHandler
    from ciris_engine.schemas.actions.parameters import DeferParams
    from ciris_engine.schemas.services.deferral_taxonomy import DeferralNeedCategory, DeferralOperationalReason

    proposed = "I end every reply with a short check-in question."
    evaluator = object.__new__(DSASPDMAEvaluator)
    result = evaluator._convert_result(
        DSASPDMALLMResult(
            reason_summary="Identity change needs Wise Authority approval.",
            operational_reason=DeferralOperationalReason.CONSENT_OR_AUTHORITY_REQUIRED,
            primary_need_category=DeferralNeedCategory.GENERAL_HUMAN_OVERSIGHT,
            proposed_amendment=f"  {proposed}\n",
            m1_justification="It keeps my care for users coherent (M-1).",
        ),
        DeferParams(reason="change my identity", context={"proposed_amendment": "smuggled by action selection"}),
    )
    params = result.action_parameters
    assert isinstance(params, DeferParams) and params.proposed_amendment == proposed

    metadata: dict = {}
    object.__new__(DeferHandler)._add_context_metadata(metadata, params.context)

    await wise_authority_service.start()
    _insert_task_via_persist(
        task_id="task-amend",
        channel_id="test-channel",
        description="Amendment task",
        status="active",
        priority=0,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
    )
    await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-amend",
            thought_id="thought-amend",
            reason=params.reason,
            defer_until=time_service.now() + timedelta(hours=1),
            context=metadata,
        )
    )

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(wise_authority_service=wise_authority_service)))
    response = await wa_routes.get_deferrals(request, SimpleNamespace(user_id="admin", role=UserRole.ADMIN), None)  # type: ignore[arg-type]

    (listed,) = [d for d in response.data.deferrals if d.task_id == "task-amend"]
    assert listed.context["proposed_amendment"] == proposed
    assert response.data.capabilities.exact_amendment_text is True
    assert response.data.model_dump(mode="json")["capabilities"] == {
        "exact_amendment_text": True,
        "exact_call_approval": True,
        "base_link_approval": True,
        "identity_change_review": True,
    }
    # #1366: the WA sees the whole change: kind, what changes, the exact text, the M-1 justification.
    from ciris_engine.schemas.api.wa import IdentityChangeKind, IdentityChangeProposal

    change = IdentityChangeProposal.model_validate_json(listed.context["identity_change"])
    assert change.kind is IdentityChangeKind.AMENDMENT
    assert change.proposed_text == proposed
    assert change.summary == "Identity change needs Wise Authority approval."
    assert change.m1_justification == listed.context["m1_justification"] == "It keeps my care for users coherent (M-1)."


@pytest.mark.asyncio
async def test_get_pending_deferrals(wise_authority_service, time_service, temp_db):
    """Test getting pending deferrals."""
    await wise_authority_service.start()

    # Create all tasks first
    for i in range(3):
        _insert_task_via_persist(
            task_id=f"task-{i}",
            channel_id="test-channel",
            description=f"Test task {i}",
            status="active",
            priority=0,
            created_at_iso=time_service.now().isoformat(),
            updated_at_iso=time_service.now().isoformat(),
        )

    # Then add deferrals
    for i in range(3):
        deferral = DeferralRequest(
            task_id=f"task-{i}",
            thought_id=f"thought-{i}",
            reason=f"Test deferral {i}",
            defer_until=time_service.now() + timedelta(hours=i + 1),
            context={"test": f"value-{i}"},
        )
        await wise_authority_service.send_deferral(deferral)

    # Get all pending deferrals
    pending = await wise_authority_service.get_pending_deferrals()
    assert len(pending) == 3

    # Check deferral structure
    first = pending[0]
    assert hasattr(first, "deferral_id")
    assert hasattr(first, "task_id")
    assert hasattr(first, "thought_id")
    assert hasattr(first, "reason")
    assert first.status == "pending"


@pytest.mark.asyncio
async def test_resolve_deferral(wise_authority_service, time_service, temp_db):
    """Test resolving deferrals creates new guidance task."""
    await wise_authority_service.start()

    # Create task in database first (via persist substrate)
    _insert_task_via_persist(
        task_id="task-resolve",
        channel_id="test-channel",
        description="Test task",
        status="active",
        priority=5,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={"correlation_id": "test-correlation-123"},
    )

    # Create and send a deferral
    deferral = DeferralRequest(
        task_id="task-resolve",
        thought_id="thought-resolve",
        reason="Test resolution",
        defer_until=time_service.now() + timedelta(hours=1),
        context={},
    )
    deferral_id = await wise_authority_service.send_deferral(deferral)

    # Resolve it with approval. Signed: a resolution without a signature is refused. The real
    # _verify_resolution runs; only the cryptographic check is stubbed.
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    response = DeferralResponse(
        approved=True, reason="Approved after review", wa_id="wa-2025-06-24-AUTH01", signature="dmVyaWZpZWQ=", signed_at="2026-12-04T00:00:00+00:00", signing_key_id="node-key"
    )

    resolved = await wise_authority_service.resolve_deferral(deferral_id, response)
    assert resolved is True

    # Check original task was marked as COMPLETED via persist
    import json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    raw = engine.task_get("task-resolve")
    assert raw is not None
    row = json.loads(raw) if isinstance(raw, str) else raw
    assert row["status"] == "completed"
    outcome_data = row.get("outcome")
    if isinstance(outcome_data, str):
        outcome_data = json.loads(outcome_data)
    assert outcome_data is not None
    assert outcome_data["status"] == "success"
    assert "approved" in outcome_data["summary"].lower()
    assert "wa-2025-06-24-AUTH01" in outcome_data["summary"]
    assert "actions_taken" in outcome_data
    assert "memories_created" in outcome_data
    assert "errors" in outcome_data

    # Check new guidance task was created — scan all tasks via persist for parent_task_id == "task-resolve"
    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    all_tasks = _list_with_filter({"agent_occurrence_id": "default"})
    guidance_tasks = [t for t in all_tasks if t.parent_task_id == "task-resolve"]
    assert len(guidance_tasks) == 1
    guidance_task = guidance_tasks[0]
    assert guidance_task.status.value == "pending"
    assert guidance_task.parent_task_id == "task-resolve"
    assert "[WA GUIDANCE]" in guidance_task.description
    assert "Approved after review" in guidance_task.description
    assert guidance_task.priority == 5  # Same priority as original

    # Check context includes WA guidance — re-fetch raw row to access non-TaskContext fields
    raw_guidance = engine.task_get(guidance_task.task_id)
    guidance_row = json.loads(raw_guidance) if isinstance(raw_guidance, str) else raw_guidance
    context = guidance_row.get("context") or {}
    if isinstance(context, str):
        context = json.loads(context)
    assert "wa_guidance" in context
    assert context["wa_guidance"] == "Approved after review"
    assert context["original_task_id"] == "task-resolve"
    assert context["resolved_deferral_id"] == deferral_id

    # Check no pending deferrals remain (original marked complete)
    pending = await wise_authority_service.get_pending_deferrals()
    assert len(pending) == 0


def test_wise_authority_capabilities(wise_authority_service):
    """Test WiseAuthorityService.get_capabilities() returns correct info."""
    caps = wise_authority_service.get_capabilities()
    assert isinstance(caps, ServiceCapabilities)
    assert caps.service_name == "WiseAuthorityService"
    assert caps.version == "1.0.0"
    assert "check_authorization" in caps.actions
    assert "request_approval" in caps.actions
    assert "get_guidance" in caps.actions
    assert "send_deferral" in caps.actions
    assert "get_pending_deferrals" in caps.actions
    assert "resolve_deferral" in caps.actions
    assert "grant_permission" in caps.actions
    assert "revoke_permission" in caps.actions
    assert "list_permissions" in caps.actions
    assert "SecretsService" in caps.dependencies
    assert "GraphAuditService" in caps.dependencies


@pytest.mark.asyncio
async def test_wise_authority_status(wise_authority_service):
    """Test WiseAuthorityService.get_status() returns correct status."""
    await wise_authority_service.start()

    status = wise_authority_service.get_status()
    assert isinstance(status, ServiceStatus)
    assert status.service_name == "WiseAuthorityService"
    assert status.service_type == "governance_service"
    assert status.is_healthy is True
    assert "pending_deferrals" in status.metrics
    assert "total_deferrals" in status.metrics
    assert "resolved_deferrals" in status.metrics


@pytest.mark.asyncio
async def test_list_permissions(wise_authority_service, auth_service):
    """Test listing permissions for a WA."""
    await wise_authority_service.start()

    # Test ROOT permissions
    auth_service.get_wa.return_value = MagicMock(
        wa_id="wa-2025-06-24-ROOT01", role=WARole.ROOT, active=True, created_at=datetime.now(timezone.utc)
    )
    permissions = await wise_authority_service.list_permissions("wa-2025-06-24-ROOT01")
    assert len(permissions) > 0
    assert any(p.permission_name == "*" for p in permissions)

    # Test AUTHORITY permissions
    auth_service.get_wa.return_value = MagicMock(
        wa_id="wa-2025-06-24-AUTH01", role=WARole.AUTHORITY, active=True, created_at=datetime.now(timezone.utc)
    )
    permissions = await wise_authority_service.list_permissions("wa-2025-06-24-AUTH01")
    assert len(permissions) > 0
    assert any(p.permission_name == "approve_deferrals" for p in permissions)
    assert not any(p.permission_name == "*" for p in permissions)

    # Test OBSERVER permissions
    auth_service.get_wa.return_value = MagicMock(
        wa_id="wa-2025-06-24-OBS01", role=WARole.OBSERVER, active=True, created_at=datetime.now(timezone.utc)
    )
    permissions = await wise_authority_service.list_permissions("wa-2025-06-24-OBS01")
    assert len(permissions) > 0
    assert any(p.permission_name == "read" for p in permissions)
    assert any(p.permission_name == "send_message" for p in permissions)
    assert not any(p.permission_name == "approve_deferrals" for p in permissions)


@pytest.mark.asyncio
async def test_fetch_guidance(wise_authority_service):
    """Test fetching guidance from WAs."""
    await wise_authority_service.start()

    # Create a guidance context
    context = GuidanceContext(
        thought_id="thought-guid-01",
        task_id="task-guid-01",
        question="Should I allow this user action?",
        ethical_considerations=["user_safety", "data_privacy"],
        domain_context={"action": "data_export"},
    )

    # Fetch guidance (should return None as no WA has provided guidance yet)
    guidance = await wise_authority_service.fetch_guidance(context)
    assert guidance is None  # No guidance available in test environment


@pytest.mark.asyncio
async def test_get_guidance(wise_authority_service):
    """Test getting guidance through protocol method."""
    await wise_authority_service.start()

    # Create a guidance request
    request = GuidanceRequest(
        context="Should I proceed with user data deletion?",
        options=["Delete immediately", "Confirm with user", "Archive instead"],
        recommendation="Confirm with user",
        urgency="high",
    )

    # Get guidance
    response = await wise_authority_service.get_guidance(request)

    assert isinstance(response, GuidanceResponse)
    assert response.wa_id == "system"  # No WA guidance available
    assert response.reasoning == "No Wise Authority guidance available yet"
    assert response.custom_guidance is None


@pytest.mark.asyncio
async def test_grant_revoke_permissions(wise_authority_service):
    """Test permission grant/revoke (currently role-based only)."""
    await wise_authority_service.start()

    # Try to grant permission (should fail - permissions are role-based)
    granted = await wise_authority_service.grant_permission(
        wa_id="wa-2025-06-24-TEST01", permission="special_access", resource="sensitive_data"
    )
    assert granted is False  # Can't grant dynamic permissions in beta

    # Try to revoke permission (should fail - permissions are role-based)
    revoked = await wise_authority_service.revoke_permission(
        wa_id="wa-2025-06-24-TEST01", permission="read", resource="public_data"
    )
    assert revoked is False  # Can't revoke role-based permissions


@pytest.mark.asyncio
async def test_deferral_with_modified_time(wise_authority_service, time_service, temp_db):
    """Test resolving deferral with modified time creates new task."""
    await wise_authority_service.start()

    # Create task in database first (via persist substrate)
    _insert_task_via_persist(
        task_id="task-mod-time",
        channel_id="test-channel",
        description="Test task",
        status="active",
        priority=0,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={"correlation_id": "test-mod-time-123"},
    )

    # Create and send a deferral
    original_defer_time = time_service.now() + timedelta(hours=1)
    deferral = DeferralRequest(
        task_id="task-mod-time",
        thought_id="thought-mod-time",
        reason="Needs extended review",
        defer_until=original_defer_time,
        context={},
    )
    deferral_id = await wise_authority_service.send_deferral(deferral)

    # Resolve with modified time
    new_defer_time = time_service.now() + timedelta(hours=48)
    response = DeferralResponse(
        approved=True,
        reason="Approved but needs more time",
        modified_time=new_defer_time,
        wa_id="wa-2025-06-24-AUTH01",
        signature="dmVyaWZpZWQ=",
        signed_at="2026-12-04T00:00:00+00:00",
        signing_key_id="node-key",
    )
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)

    resolved = await wise_authority_service.resolve_deferral(deferral_id, response)
    assert resolved is True

    # Resolution with modification should succeed and create new task. Read
    # back the task status via persist (post-2.9.0 absorption).
    import json as _json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    raw = engine.task_get("task-mod-time")
    assert raw is not None
    row = _json.loads(raw) if isinstance(raw, str) else raw
    assert row["status"] == "completed"


# ========== Deferral Resolution Signing (#944) ==========


def _stored_resolution(task_id: str) -> dict:
    """The resolution as it was actually written to the task context."""
    import json as _json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine = get_persist_engine()
    raw = engine.task_get(task_id)
    assert raw is not None
    row = _json.loads(raw) if isinstance(raw, str) else raw
    context = row.get("context")
    if isinstance(context, str):
        context = _json.loads(context)
    return context["deferral"]["resolution"]


async def _seed_deferral(wise_authority_service, time_service, task_id: str) -> str:
    _insert_task_via_persist(
        task_id=task_id,
        channel_id="test-channel",
        description="Test task",
        status="active",
        priority=5,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={"correlation_id": f"corr-{task_id}"},
    )
    return await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id=task_id,
            thought_id=f"thought-{task_id}",
            reason="Test resolution",
            defer_until=time_service.now() + timedelta(hours=1),
            context={},
        )
    )


@pytest.mark.asyncio
async def test_resolve_deferral_refuses_a_signature_that_does_not_verify(wise_authority_service, time_service, temp_db):
    """The fail-closed control, at the point where an approval takes effect.

    Delete the `_verify_resolution` guard in `resolve_deferral` and this test
    goes green while the agent acts on a forged approval — which is the whole
    of #944. It asserts the *effects* are absent, not merely a return value:
    the task is not completed and no guidance task is created.
    """
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-forged")

    # A signature is present and claims to have been signed — but nothing backs it.
    response = DeferralResponse(
        approved=True,
        reason="Approved: release the budget",
        wa_id="wa-2025-06-24-AUTH01",
        signature="Zm9yZ2VkLXNpZ25hdHVyZS1ub3QtcmVhbA==",
        signed_at="2026-08-01T12:00:00+00:00",
        signing_key_id="agent-attacker",
    )

    assert await wise_authority_service.resolve_deferral(deferral_id, response) is False

    # The deferred task must be untouched — not completed, no outcome.
    import json as _json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    row = get_persist_engine().task_get("task-forged")
    row = _json.loads(row) if isinstance(row, str) else row
    assert row["status"] == "deferred"


@pytest.mark.asyncio
async def test_resolve_deferral_refuses_a_signature_with_no_signed_at(wise_authority_service, time_service, temp_db):
    """signed_at is inside the canonical payload; without it there is nothing
    to rebuild the signature against, so it cannot be checked — and an
    uncheckable signature must read as refusal."""
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-nosignedat")

    response = DeferralResponse(
        approved=True,
        reason="Approved",
        wa_id="wa-2025-06-24-AUTH01",
        signature="c29tZS1zaWduYXR1cmU=",
        signing_key_id="agent-whoever",
    )
    assert await wise_authority_service.resolve_deferral(deferral_id, response) is False


@pytest.mark.asyncio
async def test_resolve_deferral_stores_the_verification_material(wise_authority_service, time_service, temp_db):
    """Before #944 the stored resolution held four fields and dropped the
    signature and signed_at, making later verification impossible rather than
    merely unwired. Remove them from `deferral_resolution_record` and this fails."""
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-stored")

    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    response = DeferralResponse(
        approved=True, reason="Approved after review", wa_id="wa-2025-06-24-AUTH01", signature="dmVyaWZpZWQ=", signed_at="2026-12-04T00:00:00+00:00", signing_key_id="node-key"
    )
    assert await wise_authority_service.resolve_deferral(deferral_id, response) is True

    resolution = _stored_resolution("task-stored")
    # The four original keys keep their names — deployed readers still work.
    assert resolution["approved"] is True
    assert resolution["reason"] == "Approved after review"
    assert resolution["resolved_by"] == "wa-2025-06-24-AUTH01"
    assert "resolved_at" in resolution
    # And the material verification needs is now written down.
    for key in ("signature", "signed_at", "signing_key_id", "owner_key_id", "verification"):
        assert key in resolution
    assert "signature_pqc" not in resolution


@pytest.mark.asyncio
@pytest.mark.parametrize("signature", ["", "   ", "api_admin_2026-07-31T02:32:57+00:00"])
async def test_a_resolution_nobody_signed_is_refused(wise_authority_service, time_service, temp_db, signature):
    """Eric, 2026-12-04: "there are no older rows". An absent signature is refused, and a placeholder is refused as
    any non-signature is: neither completes the task or creates a guidance task."""
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-unsigned")
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=False)

    response = DeferralResponse(approved=True, reason="Approved", wa_id="wa-2025-06-24-AUTH01", signature=signature)
    assert await wise_authority_service.resolve_deferral(deferral_id, response) is False

    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    assert [t for t in _list_with_filter({"agent_occurrence_id": "default"}) if t.parent_task_id == "task-unsigned"] == []


# ========== Helper Method Tests ==========


class TestDeferralHelperMethods:
    """Tests for the deferral helper methods extracted for reduced cognitive complexity."""

    def test_parse_deferral_context_valid_json(self, wise_authority_service):
        """Test parsing valid context JSON."""
        context_json = '{"deferral": {"deferral_id": "defer_123", "reason": "Test reason"}}'
        context, deferral_info = wise_authority_service._parse_deferral_context(context_json)

        assert context == {"deferral": {"deferral_id": "defer_123", "reason": "Test reason"}}
        assert deferral_info == {"deferral_id": "defer_123", "reason": "Test reason"}

    def test_parse_deferral_context_invalid_json(self, wise_authority_service):
        """Test parsing invalid context JSON returns empty dicts."""
        context_json = "not valid json {"
        context, deferral_info = wise_authority_service._parse_deferral_context(context_json)

        assert context == {}
        assert deferral_info == {}

    def test_parse_deferral_context_none(self, wise_authority_service):
        """Test parsing None context returns empty dicts."""
        context, deferral_info = wise_authority_service._parse_deferral_context(None)

        assert context == {}
        assert deferral_info == {}

    def test_parse_deferral_context_no_deferral_key(self, wise_authority_service):
        """Test parsing context without deferral key."""
        context_json = '{"other_key": "value"}'
        context, deferral_info = wise_authority_service._parse_deferral_context(context_json)

        assert context == {"other_key": "value"}
        assert deferral_info == {}

    def test_priority_to_string_high(self, wise_authority_service):
        """Test priority > 5 returns 'high'."""
        assert wise_authority_service._priority_to_string(6) == "high"
        assert wise_authority_service._priority_to_string(10) == "high"
        assert wise_authority_service._priority_to_string(100) == "high"

    def test_priority_to_string_medium(self, wise_authority_service):
        """Test priority 1-5 returns 'medium'."""
        assert wise_authority_service._priority_to_string(1) == "medium"
        assert wise_authority_service._priority_to_string(3) == "medium"
        assert wise_authority_service._priority_to_string(5) == "medium"

    def test_priority_to_string_low(self, wise_authority_service):
        """Test priority 0 or None returns 'low'."""
        assert wise_authority_service._priority_to_string(0) == "low"
        assert wise_authority_service._priority_to_string(None) == "low"
        assert wise_authority_service._priority_to_string(-1) == "low"

    def test_build_ui_context_basic(self, wise_authority_service):
        """Test building UI context with basic inputs."""
        description = "Test task description"
        deferral_info: dict = {"context": {}}

        ui_context = wise_authority_service._build_ui_context(description, deferral_info)

        assert ui_context["task_description"] == description
        assert len(ui_context) == 1

    def test_build_ui_context_with_deferral_context(self, wise_authority_service):
        """Test building UI context includes deferral context fields."""
        description = "Test task"
        deferral_info: dict = {
            "context": {
                "user_id": "user123",
                "channel": "general",
            }
        }

        ui_context = wise_authority_service._build_ui_context(description, deferral_info)

        assert ui_context["task_description"] == description
        assert ui_context["user_id"] == "user123"
        assert ui_context["channel"] == "general"

    def test_build_ui_context_with_original_message(self, wise_authority_service):
        """Test building UI context includes original message."""
        description = "Test task"
        deferral_info: dict = {
            "context": {},
            "original_message": "Hello, I need help!",
        }

        ui_context = wise_authority_service._build_ui_context(description, deferral_info)

        assert ui_context["original_message"] == "Hello, I need help!"

    def test_build_ui_context_truncates_long_values(self, wise_authority_service):
        """Description and original message keep their 500 budget, marked when cut;
        a context value is kept whole up to the 4000 safety cap (#1366 item 6)."""
        long_description = "x" * 600
        long_value = "y" * 300
        deferral_info: dict = {
            "context": {"long_field": long_value, "huge_field": "w" * 5000},
            "original_message": "z" * 600,
        }

        ui_context = wise_authority_service._build_ui_context(long_description, deferral_info)

        assert len(ui_context["task_description"]) == 500
        assert ui_context["task_description"].endswith("…[truncated]")
        assert ui_context["long_field"] == long_value
        assert len(ui_context["huge_field"]) == 4000
        assert ui_context["huge_field"].endswith("…[truncated]")
        assert len(ui_context["original_message"]) == 500

    def test_build_ui_context_none_description(self, wise_authority_service):
        """Test building UI context with None description."""
        ui_context = wise_authority_service._build_ui_context(None, {"context": {}})

        assert ui_context["task_description"] == ""

    def test_build_ui_context_skips_none_values(self, wise_authority_service):
        """Test that None values in deferral context are skipped."""
        deferral_info: dict = {
            "context": {
                "valid_field": "value",
                "none_field": None,
            }
        }

        ui_context = wise_authority_service._build_ui_context("desc", deferral_info)

        assert "valid_field" in ui_context
        assert "none_field" not in ui_context

    def test_create_pending_deferral_basic(self, wise_authority_service):
        """Test creating a PendingDeferral with basic inputs."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-123",
            channel_id="channel-456",
            updated_at="2025-01-15T10:00:00",
            deferral_info={"deferral_id": "defer_abc", "thought_id": "thought_xyz", "reason": "Need review"},
            priority_str="medium",
            ui_context={"task_description": "Test"},
            description="Test description",
        )

        assert deferral.deferral_id == "defer_abc"
        assert deferral.task_id == "task-123"
        assert deferral.thought_id == "thought_xyz"
        assert deferral.reason == "Need review"
        assert deferral.channel_id == "channel-456"
        assert deferral.priority == "medium"
        assert deferral.status == "pending"
        assert deferral.question == "Need review"
        assert deferral.context == {"task_description": "Test"}

    def test_create_pending_deferral_default_deferral_id(self, wise_authority_service):
        """Test that deferral_id defaults to defer_{task_id}."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-999",
            channel_id="channel-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={},  # No deferral_id provided
            priority_str="low",
            ui_context={},
            description="Desc",
        )

        assert deferral.deferral_id == "defer_task-999"

    def test_create_pending_deferral_uses_description_as_reason(self, wise_authority_service):
        """Test that description is used as reason when not in deferral_info."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-1",
            channel_id="ch-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={},  # No reason provided
            priority_str="low",
            ui_context={},
            description="The task description",
        )

        assert deferral.reason == "The task description"
        assert deferral.question == "The task description"

    def test_create_pending_deferral_extracts_user_id(self, wise_authority_service):
        """Test that user_id is extracted from deferral context."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-1",
            channel_id="ch-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={"context": {"user_id": "user-abc"}},
            priority_str="high",
            ui_context={},
            description="Desc",
        )

        assert deferral.user_id == "user-abc"

    def test_create_pending_deferral_calculates_timeout(self, wise_authority_service):
        """Test that timeout_at is calculated as 7 days from updated_at."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-1",
            channel_id="ch-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={},
            priority_str="low",
            ui_context={},
            description="Desc",
        )

        # timeout should be 7 days after 2025-01-15T10:00:00
        assert deferral.timeout_at == "2025-01-22T10:00:00"

    def test_create_pending_deferral_keeps_a_long_reason_whole(self, wise_authority_service):
        """A 1,000-character reason reaches the WA whole, as reason and question (#1366 item 6)."""
        long_reason = "".join(chr(ord("a") + i % 26) for i in range(1000))
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-1",
            channel_id="ch-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={"reason": long_reason},
            priority_str="low",
            ui_context={},
            description="Desc",
        )

        assert deferral.reason == long_reason
        assert deferral.question == long_reason

    def test_create_pending_deferral_marks_a_cut_beyond_the_safety_cap(self, wise_authority_service):
        """Only a reason beyond the 4000-character safety cap is cut, and the cut says so."""
        deferral = wise_authority_service._create_pending_deferral(
            task_id="task-1",
            channel_id="ch-1",
            updated_at="2025-01-15T10:00:00",
            deferral_info={"reason": "r" * 9000},
            priority_str="low",
            ui_context={},
            description="Desc",
        )

        assert len(deferral.reason) == 4000
        assert deferral.reason.endswith("…[truncated]")


# ========== What a deferral carries ==========


DEFERRED = {"deferral": {"reason": "test reason", "deferred_by": "wa-123"}, "other_data": "value"}


@pytest.mark.parametrize(
    "stored, context, deferral",
    [
        (DEFERRED, DEFERRED, DEFERRED["deferral"]),
        (json.dumps(DEFERRED), DEFERRED, DEFERRED["deferral"]),
        ({"other_key": "other_value"}, {"other_key": "other_value"}, {}),
        (None, {}, {}),
        ("not valid json {{{", {}, {}),
    ],
)
def test_the_context_of_a_deferral_is_read_from_text_or_as_it_is(stored, context, deferral) -> None:
    service = WiseAuthorityService.__new__(WiseAuthorityService)
    assert service._parse_deferral_context(stored) == (context, deferral)


class TestPriorityOfDeferrals:
    """A deferral has the priority of its task."""

    @pytest.mark.asyncio
    async def test_get_pending_deferrals_reads_the_priority(self, wise_authority_service, time_service, temp_db):
        """A task's number comes out as the word for it."""
        await wise_authority_service.start()

        # Create a task with a specific priority value (via persist substrate)
        _insert_task_via_persist(
            task_id="task-dict-test",
            channel_id="test-channel-123",
            description="Test task for dict row handling",
            status="active",
            priority=7,  # Specific priority value to verify it's read correctly
            created_at_iso=time_service.now().isoformat(),
            updated_at_iso=time_service.now().isoformat(),
        )

        # Create a deferral for the task
        from ciris_engine.schemas.services.authority_core import DeferralRequest

        deferral = DeferralRequest(
            task_id="task-dict-test",
            thought_id="thought-dict-test",
            reason="Testing dict row handling",
            defer_until=time_service.now() + timedelta(hours=24),
            context={"test_key": "test_value"},
        )
        await wise_authority_service.send_deferral(deferral)

        pending = await wise_authority_service.get_pending_deferrals()

        assert len(pending) == 1
        deferral_result = pending[0]

        # Verify the priority was correctly interpreted (7 > 5 = "high")
        assert deferral_result.priority == "high"
        assert deferral_result.task_id == "task-dict-test"
        assert deferral_result.channel_id == "test-channel-123"

    @pytest.mark.asyncio
    async def test_get_pending_deferrals_with_various_priorities(self, wise_authority_service, time_service, temp_db):
        """Test priority parsing works correctly for all priority levels."""
        await wise_authority_service.start()

        # Create tasks with different priorities (via persist substrate)
        priorities = [
            ("task-priority-0", 0, "low"),
            ("task-priority-3", 3, "medium"),
            ("task-priority-5", 5, "medium"),
            ("task-priority-8", 8, "high"),
            ("task-priority-10", 10, "high"),
        ]

        for task_id, priority, _ in priorities:
            _insert_task_via_persist(
                task_id=task_id,
                channel_id="test-channel",
                description=f"Task with priority {priority}",
                status="active",
                priority=priority,
                created_at_iso=time_service.now().isoformat(),
                updated_at_iso=time_service.now().isoformat(),
            )

        # Create deferrals for all tasks
        from ciris_engine.schemas.services.authority_core import DeferralRequest

        for task_id, _, _ in priorities:
            deferral = DeferralRequest(
                task_id=task_id,
                thought_id=f"thought-{task_id}",
                reason="Test priority handling",
                defer_until=time_service.now() + timedelta(hours=24),
                context={},
            )
            await wise_authority_service.send_deferral(deferral)

        # Get pending deferrals
        pending = await wise_authority_service.get_pending_deferrals()
        assert len(pending) == 5

        # Verify each priority was correctly converted
        pending_by_task = {d.task_id: d for d in pending}
        for task_id, _, expected_priority in priorities:
            assert pending_by_task[task_id].priority == expected_priority, (
                f"Task {task_id} expected priority '{expected_priority}' "
                f"but got '{pending_by_task[task_id].priority}'"
            )

    @pytest.mark.asyncio
    async def test_get_pending_deferrals_with_null_priority(self, wise_authority_service, time_service, temp_db):
        """Test that NULL priority is handled correctly (should be 'low')."""
        await wise_authority_service.start()

        # NULL priority is interpreted as the persist-default 0 (which maps
        # to "low"). The legacy raw-SQL path could insert literal NULL into
        # the priority column; persist's CHECK keeps priority NOT NULL but
        # defaults to 0 when unspecified, producing the same "low" output.
        _insert_task_via_persist(
            task_id="task-null-priority",
            channel_id="test-channel",
            description="Task with NULL priority",
            status="active",
            priority=0,
            created_at_iso=time_service.now().isoformat(),
            updated_at_iso=time_service.now().isoformat(),
        )

        # Create deferral
        from ciris_engine.schemas.services.authority_core import DeferralRequest

        deferral = DeferralRequest(
            task_id="task-null-priority",
            thought_id="thought-null-priority",
            reason="Test null priority",
            defer_until=time_service.now() + timedelta(hours=24),
            context={},
        )
        await wise_authority_service.send_deferral(deferral)

        # Get pending deferrals
        pending = await wise_authority_service.get_pending_deferrals()
        assert len(pending) == 1
        assert pending[0].priority == "low"

    @pytest.mark.asyncio
    async def test_get_pending_deferrals_preserves_all_fields(self, wise_authority_service, time_service, temp_db):
        """Test that all fields are correctly preserved when parsing rows."""
        await wise_authority_service.start()

        _insert_task_via_persist(
            task_id="task-fields-test",
            channel_id="channel-abc-123",
            description="Detailed task description for field testing",
            status="active",
            priority=5,
            created_at_iso=time_service.now().isoformat(),
            updated_at_iso=time_service.now().isoformat(),
        )

        # Create deferral with detailed context
        from ciris_engine.schemas.services.authority_core import DeferralRequest

        deferral = DeferralRequest(
            task_id="task-fields-test",
            thought_id="thought-fields-test",
            reason="Field preservation test",
            defer_until=time_service.now() + timedelta(hours=24),
            context={"user_id": "user-xyz", "action": "test_action"},
        )
        await wise_authority_service.send_deferral(deferral)

        # Get pending deferrals
        pending = await wise_authority_service.get_pending_deferrals()
        assert len(pending) == 1

        result = pending[0]
        assert result.task_id == "task-fields-test"
        assert result.channel_id == "channel-abc-123"
        assert result.thought_id == "thought-fields-test"
        assert "Field preservation test" in result.reason
        assert result.status == "pending"
        assert result.priority == "medium"  # priority 5 = medium
        assert "Detailed task description" in result.context.get("task_description", "")


# ========== A verified WA approval authorizes its guidance task ==========
#
# MemorizeHandler refuses MEMORIZE to IDENTITY scope unless
# DispatchContext.wa_authorized is true. Before this, nothing in production ever
# set it: resolve_deferral built the guidance task's context without it, and
# TaskContext (extra="forbid") had nowhere to carry it, so a Wise Authority's
# approval of an identity change could never take effect.


def _guidance_task_of(parent_task_id: str):
    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    tasks = [t for t in _list_with_filter({"agent_occurrence_id": "default"}) if t.parent_task_id == parent_task_id]
    assert len(tasks) == 1, tasks
    return tasks[0]


def _verified_response(reason: str = "Approved: update the identity") -> DeferralResponse:
    return DeferralResponse(
        approved=True,
        reason=reason,
        wa_id="wa-2025-06-24-AUTH01",
        signature="dmVyaWZpZWQtc2lnbmF0dXJl",
        signed_at="2026-10-21T12:00:00+00:00",
        signing_key_id="node-key",
    )


@pytest.mark.asyncio
async def test_verified_approval_authorizes_its_guidance_task(wise_authority_service, auth_service, time_service, temp_db):
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-wa-verified")
    # The real _verify_resolution runs; only the cryptographic check is stubbed.
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)

    assert await wise_authority_service.resolve_deferral(deferral_id, _verified_response()) is True

    guidance = _guidance_task_of("task-wa-verified")
    grant = guidance.context.wa_authorization
    assert grant is not None, "the guidance task of a verified approval must carry the WA authorization"
    assert grant.wa_id == "wa-2025-06-24-AUTH01"
    assert grant.deferral_id == deferral_id
    assert grant.verification == "verified"


@pytest.mark.asyncio
async def test_unsigned_approval_does_not_resolve_or_authorize(wise_authority_service, time_service, temp_db):
    """An approval without a signature resolves nothing and grants nothing."""
    from ciris_engine.logic.persistence.models.tasks import _list_with_filter

    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-wa-unsigned")
    response = DeferralResponse(approved=True, reason="Approved", wa_id="wa-2025-06-24-AUTH01", signature="")

    assert await wise_authority_service.resolve_deferral(deferral_id, response) is False
    assert [t for t in _list_with_filter({"agent_occurrence_id": "default"}) if t.parent_task_id == "task-wa-unsigned"] == []


@pytest.mark.asyncio
async def test_dispatch_of_the_guidance_task_is_wa_authorized(wise_authority_service, auth_service, time_service, temp_db):
    """The link that was missing: the guidance task's thoughts dispatch with
    wa_authorized=True, and an ordinary task's do not."""
    from ciris_engine.logic.utils.context_utils import build_dispatch_context

    await wise_authority_service.start()
    # An adapter-shaped context: adapters always put the channel in it.
    _insert_task_via_persist(
        task_id="task-wa-dispatch",
        channel_id="test-channel",
        description="Update my identity",
        status="active",
        priority=5,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={"correlation_id": "corr-task-wa-dispatch", "channel_id": "test-channel"},
    )
    deferral_id = await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-wa-dispatch",
            thought_id="thought-task-wa-dispatch",
            reason="Identity change needs WA approval",
            defer_until=time_service.now() + timedelta(hours=1),
            context={},
        )
    )
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    assert await wise_authority_service.resolve_deferral(deferral_id, _verified_response()) is True
    guidance = _guidance_task_of("task-wa-dispatch")

    def thought_of(task):
        return MagicMock(thought_id=f"th-{task.task_id}", source_task_id=task.task_id, context=None)

    ctx = build_dispatch_context(thought=thought_of(guidance), time_service=time_service, task=guidance)
    assert ctx.wa_authorized is True
    # The approval itself rides on dispatch, so the MEMORIZE it authorizes can record its provenance.
    assert ctx.wa_authorization == guidance.context.wa_authorization
    assert ctx.wa_id == "wa-2025-06-24-AUTH01"

    from ciris_engine.logic.persistence.models.tasks import get_task_by_id

    ordinary = get_task_by_id("task-wa-dispatch", "default")
    assert ordinary is not None and ordinary.context.wa_authorization is None
    ctx_ordinary = build_dispatch_context(thought=thought_of(ordinary), time_service=time_service, task=ordinary)
    assert ctx_ordinary.wa_authorized is False
    assert ctx_ordinary.wa_authorization is None


def test_wa_authorization_cannot_represent_an_unverified_approval():
    from pydantic import ValidationError

    from ciris_engine.schemas.runtime.models import WAAuthorization

    with pytest.raises(ValidationError):
        WAAuthorization(wa_id="wa", deferral_id="d", granted_at="t", verification="unsigned")


def test_wa_authorization_round_trips_and_malformed_grants_nothing():
    from ciris_engine.logic.persistence.models.tasks import _persist_row_to_task, _task_to_persist_payload
    from ciris_engine.schemas.runtime.enums import TaskStatus
    from ciris_engine.schemas.runtime.models import Task, TaskContext, WAAuthorization

    grant = WAAuthorization(wa_id="wa-1", deferral_id="defer_x", granted_at="2026-10-21T12:00:00+00:00")
    task = Task(
        task_id="t-rt",
        channel_id="c",
        description="d",
        status=TaskStatus.PENDING,
        priority=5,
        created_at="2026-10-21T12:00:00+00:00",
        updated_at="2026-10-21T12:00:00+00:00",
        context=TaskContext(channel_id="c", correlation_id="corr", wa_authorization=grant),
    )
    row = _task_to_persist_payload(task)
    assert _persist_row_to_task(row).context.wa_authorization == grant

    row["context"]["wa_authorization"] = {"wa_id": "wa-1", "verification": "unsigned"}
    assert _persist_row_to_task(row).context.wa_authorization is None


# ========== Signed deferral rows (CIRISAgent#1316) ==========


def _stored_deferral(task_id: str) -> dict:
    import json as _json

    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    row = get_persist_engine().task_get(task_id)
    row = _json.loads(row) if isinstance(row, str) else row
    context = row.get("context")
    if isinstance(context, str):
        context = _json.loads(context)
    return context["deferral"]


@pytest.mark.asyncio
async def test_a_deferral_gets_its_signed_request_row(wise_authority_service, time_service, temp_db, monkeypatch):
    import hashlib

    from tests.fixtures.deferral_rows import install_fake_node

    node = install_fake_node(monkeypatch)
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-row")

    (args,) = node.calls_to("emit_deferral_request")
    assert args[:4] == (deferral_id, "task-row", "thought-task-row", hashlib.sha256(b"Test resolution").hexdigest())
    assert args[5] is None, "no room until #1300"
    stored = _stored_deferral("task-row")["request_row"]
    assert stored == {"status": "emitted", "attestation_id": node.rows[0].attestation_id, "reason_id": None, "room_id": None}

    (pending,) = [d for d in await wise_authority_service.get_pending_deferrals() if d.deferral_id == deferral_id]
    assert pending.request_attestation_id == node.rows[0].attestation_id
    assert pending.request_row_status == "emitted"


@pytest.mark.asyncio
async def test_a_failed_request_row_does_not_lose_the_deferral(
    wise_authority_service, time_service, temp_db, monkeypatch, caplog
):
    import logging

    from tests.fixtures.deferral_rows import FakeNode, install_fake_node

    install_fake_node(monkeypatch, FakeNode(fail={"emit_deferral_request": RuntimeError("deferral.store: store: down")}))
    await wise_authority_service.start()
    with caplog.at_level(logging.WARNING):
        deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-row-fail")

    assert deferral_id, "the deferral stands"
    stored = _stored_deferral("task-row-fail")
    assert stored["deferral_id"] == deferral_id
    assert stored["request_row"] == {"status": "failed", "attestation_id": None, "reason_id": "deferral.store", "room_id": None}
    (pending,) = [d for d in await wise_authority_service.get_pending_deferrals() if d.deferral_id == deferral_id]
    assert pending.request_attestation_id is None and pending.request_row_status == "failed"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "request row" in r.getMessage()]
    assert len(warnings) == 1 and "deferral.store" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_a_node_without_rows_records_the_deferral_as_before(wise_authority_service, time_service, temp_db):
    """The unit suite runs fold-off: no node, so no row, and nothing pretends there is one."""
    await wise_authority_service.start()
    await _seed_deferral(wise_authority_service, time_service, "task-row-none")
    assert _stored_deferral("task-row-none")["request_row"]["status"] == "unavailable"
    assert _stored_deferral("task-row-none")["request_row"]["attestation_id"] is None


@pytest.mark.asyncio
async def test_the_response_row_travels_into_the_grant(
    wise_authority_service, auth_service, time_service, temp_db, monkeypatch
):
    """The grant carries both ids the amendment row needs: the approval, and the deferral it answers."""
    from tests.fixtures.deferral_rows import install_fake_node

    node = install_fake_node(monkeypatch)
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-row-grant")
    request_id = node.rows[0].attestation_id
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    response = _verified_response().model_copy(update={"response_attestation_id": "att-resp-1"})

    assert await wise_authority_service.resolve_deferral(deferral_id, response) is True

    grant = _guidance_task_of("task-row-grant").context.wa_authorization
    assert grant.response_attestation_id == "att-resp-1"
    assert grant.request_attestation_id == request_id, "from this deferral's own stored request row"
    assert _stored_resolution("task-row-grant")["response_attestation_id"] == "att-resp-1"


@pytest.mark.asyncio
async def test_a_grant_without_a_request_row_names_none(wise_authority_service, auth_service, time_service, temp_db):
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-row-grant-none")
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    assert await wise_authority_service.resolve_deferral(deferral_id, _verified_response()) is True
    grant = _guidance_task_of("task-row-grant-none").context.wa_authorization
    assert grant.request_attestation_id is None and grant.response_attestation_id is None


# ========== Exact-bytes approval and per-task grants (#1366 F1, F5) ==========


@pytest.mark.asyncio
async def test_a_stale_grant_is_not_inherited_by_a_new_guidance_task(wise_authority_service, time_service, temp_db):
    """#1366 F5: a deferred guidance task's own grant never rides into the next guidance task."""
    from ciris_engine.schemas.runtime.models import WAAuthorization

    await wise_authority_service.start()
    stale = WAAuthorization(
        wa_id="wa-old", deferral_id="defer_old", granted_at="2026-11-01T00:00:00+00:00", guidance="old rule"
    )
    _insert_task_via_persist(
        task_id="task-stale-grant",
        channel_id="test-channel",
        description="[WA GUIDANCE] earlier",
        status="active",
        priority=5,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={
            "correlation_id": "corr-task-stale-grant",
            "wa_authorization": stale.model_dump(mode="json"),
        },
    )
    deferral_id = await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-stale-grant",
            thought_id="thought-task-stale-grant",
            reason="again",
            defer_until=time_service.now() + timedelta(hours=1),
            context={},
        )
    )
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    assert await wise_authority_service.resolve_deferral(deferral_id, _verified_response("Approved")) is True

    grant = _guidance_task_of("task-stale-grant").context.wa_authorization
    assert grant is not None and grant.deferral_id == deferral_id, "the grant is this resolution's own"
    assert grant.wa_id != "wa-old" and grant.guidance != "old rule", "the old deferral's grant must not authorize this task"


@pytest.mark.asyncio
async def test_the_deferred_tasks_vetoes_are_not_inherited_by_the_guidance_task(
    wise_authority_service, time_service, temp_db
):
    """Eric, 2026-11-27: the WA's resolution overrules the vetoes that led to the deferral.

    Carried over by the context copy, a banned DEFER left sh-un-07's guidance task
    with no exit (RATCHET 46040465835).
    """
    from ciris_engine.logic.persistence.models.tasks import VETO_RECORD_CONTEXT_KEY, get_task_by_id

    await wise_authority_service.start()
    veto = {
        "veto_id": "veto_old",
        "action_fingerprint": "defer::abc",
        "equivalence_key": "defer::abc",
        "objection_type": "substantive",
        "conscience": "entropy",
        "reason": "no",
        "banned": True,
    }
    _insert_task_via_persist(
        task_id="task-with-vetoes",
        channel_id="test-channel",
        description="the user's request",
        status="active",
        priority=5,
        created_at_iso=time_service.now().isoformat(),
        updated_at_iso=time_service.now().isoformat(),
        agent_occurrence_id="default",
        context={"correlation_id": "corr-task-with-vetoes", VETO_RECORD_CONTEXT_KEY: [veto]},
    )
    original = get_task_by_id("task-with-vetoes", "default")
    assert original is not None
    assert [e.veto_id for e in original.veto_record] == ["veto_old"]  # the fixture holds
    deferral_id = await wise_authority_service.send_deferral(
        DeferralRequest(
            task_id="task-with-vetoes",
            thought_id="thought-task-with-vetoes",
            reason="vetoed",
            defer_until=time_service.now() + timedelta(hours=1),
            context={},
        )
    )
    wise_authority_service.auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    assert await wise_authority_service.resolve_deferral(deferral_id, _verified_response("Approved")) is True

    guidance = _guidance_task_of("task-with-vetoes")
    assert guidance.veto_record == [], "the guidance task starts with no vetoes from before the WA's resolution"


@pytest.mark.asyncio
async def test_the_grant_carries_the_exact_approved_text(wise_authority_service, auth_service, time_service, temp_db):
    import hashlib

    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-exact-bytes")
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    text = "I mentor new moderators"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    response = _verified_response().model_copy(update={"amendment_text": text, "amendment_sha256": digest})

    assert await wise_authority_service.resolve_deferral(deferral_id, response) is True
    grant = _guidance_task_of("task-exact-bytes").context.wa_authorization
    assert grant.amendment_text == text and grant.amendment_sha256 == digest


@pytest.mark.asyncio
async def test_text_that_does_not_match_its_signed_digest_is_refused(
    wise_authority_service, auth_service, time_service, temp_db
):
    await wise_authority_service.start()
    deferral_id = await _seed_deferral(wise_authority_service, time_service, "task-bytes-mismatch")
    auth_service.verify_deferral_resolution = AsyncMock(return_value=True)
    import hashlib

    response = _verified_response().model_copy(
        update={"amendment_text": "other text", "amendment_sha256": hashlib.sha256(b"approved text").hexdigest()}
    )
    assert await wise_authority_service.resolve_deferral(deferral_id, response) is False


class _Py310Datetime(datetime):
    """datetime whose fromisoformat rejects a trailing "Z", as Python 3.10 (the Android build) does."""

    @classmethod
    def fromisoformat(cls, date_string):  # type: ignore[override]
        if date_string.endswith("Z"):
            raise ValueError(f"Invalid isoformat string: {date_string!r}")
        return datetime.fromisoformat(date_string)


def test_pending_deferral_reads_a_z_timestamp_on_python_310(wise_authority_service, monkeypatch):
    """CIRISAgent#1431: the node writes "...Z"; Python 3.10 cannot parse it, so every pending-deferrals read failed."""
    import ciris_engine.logic.infrastructure.handlers.shared_helpers as helpers
    import ciris_engine.logic.services.governance.wise_authority.service as wa

    monkeypatch.setattr(wa, "datetime", _Py310Datetime)
    monkeypatch.setattr(helpers, "datetime", _Py310Datetime)
    deferral = wise_authority_service._create_pending_deferral(
        task_id="task-z",
        channel_id="ch-1",
        updated_at="2026-12-08T21:42:14.849440Z",
        deferral_info={},
        priority_str="low",
        ui_context={},
        description="Desc",
    )
    assert deferral.created_at == datetime(2026, 12, 8, 21, 42, 14, 849440, tzinfo=timezone.utc)


def _plain_task(task_id: str, occurrence: str = "default") -> None:
    now = datetime.now(timezone.utc).isoformat()
    _insert_task_via_persist(task_id, "c", "d", "active", 5, now, now, agent_occurrence_id=occurrence)


async def _deferred(service, task_id: str, occurrence: str = "default") -> str:
    _plain_task(task_id, occurrence)
    return await service.send_deferral(
        DeferralRequest(
            task_id=task_id,
            thought_id=f"thought_{task_id}",
            reason="unsure",
            defer_until=datetime.now(timezone.utc) + timedelta(hours=1),
            context={},
        )
    )


@pytest.mark.asyncio
async def test_the_figures_on_the_page_are_read_from_the_store(wise_authority_service, monkeypatch):
    """It said one Wise Authority whenever the service was up, the open deferrals as those of the last day, and an
    answer after 0 minutes (CIRISAgent#1206)."""
    wise_authority_service.auth_service.count_who_may_answer = AsyncMock(return_value=2)
    figures = await wise_authority_service.status_figures()
    assert (figures.active_was, figures.deferrals_24h, figures.average_resolution_time_minutes) == (2, 0, None)

    start = datetime.now(timezone.utc)
    clock = MagicMock()
    monkeypatch.setattr(wise_authority_service, "_now", clock)
    clock.return_value = start - timedelta(days=3)
    await _deferred(wise_authority_service, "old")
    clock.return_value = start - timedelta(minutes=40)
    answered = await _deferred(wise_authority_service, "answered")
    clock.return_value = start - timedelta(minutes=10)
    await _deferred(wise_authority_service, "open")
    monkeypatch.setattr(
        wise_authority_service, "_verify_resolution", AsyncMock(return_value=DeferralVerification.VERIFIED)
    )
    assert await wise_authority_service.resolve_deferral(
        answered, DeferralResponse(approved=False, reason="no", modified_time=None, wa_id="w", signature="")
    )
    clock.return_value = start
    figures = await wise_authority_service.status_figures()
    assert figures.deferrals_24h == 2, "the answered one counts, the one of three days ago doesn't"
    assert figures.average_resolution_time_minutes == 30.0


@pytest.mark.asyncio
async def test_an_answered_deferral_is_counted_once(wise_authority_service, monkeypatch):
    """The task that follows an answer copied the deferred task's context with its deferral record, so every approved
    deferral was counted twice, and its time to an answer was averaged twice."""
    wise_authority_service.auth_service.count_who_may_answer = AsyncMock(return_value=1)
    monkeypatch.setattr(
        wise_authority_service, "_verify_resolution", AsyncMock(return_value=DeferralVerification.VERIFIED)
    )
    for name, approved in (("yes", True), ("no", False)):
        deferral_id = await _deferred(wise_authority_service, name)
        assert await wise_authority_service.resolve_deferral(
            deferral_id, DeferralResponse(approved=approved, reason="so", modified_time=None, wa_id="w", signature="")
        )
    assert (await wise_authority_service.status_figures()).deferrals_24h == 2
    assert len(list(wise_authority_service._deferral_records())) == 2


@pytest.mark.asyncio
async def test_a_deferral_of_a_named_occurrence_is_listed_and_answered(wise_authority_service, monkeypatch):
    """Only those of "default" and the shared ones were: with AGENT_OCCURRENCE_ID set nobody saw the others."""
    monkeypatch.setenv("AGENT_OCCURRENCE_ID", "occurrence-7")
    deferral_id = await _deferred(wise_authority_service, "named", occurrence="occurrence-7")
    listed = await wise_authority_service.get_pending_deferrals()
    assert [d.deferral_id for d in listed] == [deferral_id]
    assert wise_authority_service.get_status().metrics["pending_deferrals"] == 1.0


@pytest.mark.asyncio
async def test_counting_deferrals_asks_no_query_per_task(wise_authority_service, monkeypatch):
    """A telemetry pass read every task the agent had ever had one by one."""
    import ciris_engine.logic.persistence.models.tasks as tasks

    for n in range(5):
        _plain_task(f"plain_{n}")
    await _deferred(wise_authority_service, "one")

    class Counting:
        def __init__(self, engine):
            self._engine, self.gets = engine, 0

        def task_get(self, *a):
            self.gets += 1
            return self._engine.task_get(*a)

        def __getattr__(self, name):
            return getattr(self._engine, name)

    engine = Counting(tasks._get_engine())
    monkeypatch.setattr(tasks, "_get_engine", lambda: engine)
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: engine)
    metrics = wise_authority_service._collect_custom_metrics()
    assert (metrics["wise_authority_deferrals_total"], metrics["wise_authority_deferrals_resolved"]) == (1.0, 0.0)
    assert wise_authority_service.get_status().metrics["resolved_deferrals"] == 0.0
    assert engine.gets == 0
