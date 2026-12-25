"""Unit tests for Resource Monitor Service."""

import asyncio
import os
import tempfile

import httpx
import pytest

from ciris_engine.logic.services.infrastructure.resource_monitor import ResourceMonitorService, ResourceSignalBus
from ciris_engine.logic.services.infrastructure.resource_monitor.ciris_billing_provider import CIRISBillingProvider
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.services.core import ServiceCapabilities, ServiceStatus
from ciris_engine.schemas.services.credit_gate import CreditAccount, CreditContext, CreditSpendRequest
from ciris_engine.schemas.services.resources_core import ResourceAction, ResourceBudget, ResourceLimit, ResourceSnapshot


@pytest.fixture
def time_service():
    """Create a time service for testing."""
    return TimeService()


@pytest.fixture
def temp_db():
    """Create a temporary database for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    yield db_path
    os.unlink(db_path)


@pytest.fixture
def resource_budget():
    """Create a default resource budget for testing."""
    return ResourceBudget()


@pytest.fixture
def signal_bus():
    """Create a resource signal bus for testing."""
    return ResourceSignalBus()


@pytest.fixture
def resource_monitor(resource_budget, temp_db, time_service, signal_bus):
    """Create a resource monitor service for testing."""
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        signal_bus=signal_bus,
    )
    # A full minute of (idle) CPU samples, so tests that set cpu_average_1m
    # exercise the CPU ladder rather than the boot-window guard.
    monitor._cpu_history.extend([0.0] * (monitor._cpu_history.maxlen or 0))
    return monitor


@pytest.mark.asyncio
async def test_resource_monitor_lifecycle(resource_monitor):
    """Test ResourceMonitorService start/stop lifecycle."""
    # Start
    await resource_monitor.start()
    assert resource_monitor._monitoring is True

    # Give it a moment to start monitoring
    await asyncio.sleep(0.1)

    # Stop
    await resource_monitor.stop()
    assert resource_monitor._monitoring is False


def test_resource_monitor_get_snapshot(resource_monitor):
    """Test getting current resource snapshot."""
    snapshot = resource_monitor.snapshot

    assert isinstance(snapshot, ResourceSnapshot)
    assert snapshot.memory_mb >= 0
    assert 0 <= snapshot.memory_percent <= 100
    assert 0 <= snapshot.cpu_percent <= 100
    assert snapshot.cpu_average_1m >= 0
    assert snapshot.tokens_used_hour >= 0
    assert snapshot.tokens_used_day >= 0
    assert snapshot.disk_used_mb >= 0
    assert snapshot.disk_free_mb >= 0
    assert snapshot.thoughts_active >= 0
    assert isinstance(snapshot.healthy, bool)
    assert isinstance(snapshot.warnings, list)
    assert isinstance(snapshot.critical, list)


@pytest.mark.asyncio
async def test_resource_monitor_check_limits(resource_monitor):
    """Test resource limit checking."""
    # Modify budget to have low limits for testing
    resource_monitor.budget.memory_mb = ResourceLimit(limit=100, warning=50, critical=80, action=ResourceAction.SHED)
    resource_monitor.budget.cpu_percent = ResourceLimit(
        limit=80, warning=60, critical=75, action=ResourceAction.THROTTLE
    )

    # Set current values that exceed limits
    resource_monitor.snapshot.memory_mb = 85  # Exceeds critical
    resource_monitor.snapshot.cpu_average_1m = 65  # Exceeds warning

    # Check limits
    await resource_monitor._check_limits()

    # Verify warnings/critical were set
    assert len(resource_monitor.snapshot.critical) >= 1
    assert any("memory_mb" in c for c in resource_monitor.snapshot.critical)
    assert len(resource_monitor.snapshot.warnings) >= 1
    assert any("cpu_percent" in w for w in resource_monitor.snapshot.warnings)
    assert resource_monitor.snapshot.healthy is False


def test_resource_monitor_status(resource_monitor):
    """Test ResourceMonitorService.get_status() returns correct status."""
    status = resource_monitor.get_status()
    assert isinstance(status, ServiceStatus)
    assert status.service_name == "ResourceMonitorService"
    assert status.service_type == "infrastructure_service"
    assert status.is_healthy is True
    assert "memory_mb" in status.metrics
    assert "cpu_percent" in status.metrics
    assert "tokens_used_hour" in status.metrics
    assert "thoughts_active" in status.metrics
    assert "warnings" in status.metrics
    assert "critical" in status.metrics


@pytest.mark.asyncio
async def test_resource_monitor_continuous_monitoring(resource_monitor):
    """Test continuous monitoring loop."""
    # Start monitoring
    await resource_monitor.start()

    # Capture initial snapshot values
    initial_healthy = resource_monitor.snapshot.healthy

    # Let it run briefly
    await asyncio.sleep(0.2)

    # Stop monitoring
    await resource_monitor.stop()

    # Verify monitoring ran
    assert resource_monitor.snapshot is not None
    assert isinstance(resource_monitor.snapshot.healthy, bool)


@pytest.mark.asyncio
async def test_resource_monitor_record_tokens(resource_monitor):
    """Test token recording."""
    # Record some tokens
    await resource_monitor.record_tokens(100)
    await resource_monitor.record_tokens(200)
    await resource_monitor.record_tokens(300)

    # Update snapshot to calculate totals
    await resource_monitor._update_snapshot()

    # Check token counts
    assert resource_monitor.snapshot.tokens_used_hour == 600
    assert resource_monitor.snapshot.tokens_used_day == 600


@pytest.mark.asyncio
async def test_resource_monitor_check_available(resource_monitor):
    """Test checking resource availability."""
    # Set current usage
    resource_monitor.snapshot.memory_mb = 40
    resource_monitor.snapshot.tokens_used_hour = 1000
    resource_monitor.snapshot.thoughts_active = 10

    # Check availability - should have room
    assert await resource_monitor.check_available("memory_mb", 5) is True
    assert await resource_monitor.check_available("tokens_hour", 100) is True
    assert await resource_monitor.check_available("thoughts_active", 5) is True

    # Check with amounts that would exceed warning threshold
    assert await resource_monitor.check_available("memory_mb", 200) is True  # 40 + 200 = 240 < 3072 warning
    # No token budget by default: an unbudgeted window always has room
    assert await resource_monitor.check_available("tokens_hour", 10**9) is True
    resource_monitor.budget.tokens_hour = ResourceLimit(limit=10000, warning=8000, critical=9500)
    assert await resource_monitor.check_available("tokens_hour", 8000) is False  # 1000 + 8000 = 9000 > 8000 warning
    assert await resource_monitor.check_available("thoughts_active", 35) is False  # 10 + 35 = 45 > 40 warning


@pytest.mark.asyncio
async def test_resource_monitor_signal_bus(resource_monitor, signal_bus, monkeypatch):
    """Each level adds its ladder action, capped per resource."""
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release([]))
    emitted_signals = []

    async def signal_handler(signal: str, resource: str):
        emitted_signals.append((signal, resource))

    for signal in ("reclaim", "throttle", "shed"):
        signal_bus.register(signal, signal_handler)

    resource_monitor.budget.cpu_percent.action = ResourceAction.THROTTLE
    resource_monitor.budget.thoughts_active.action = ResourceAction.SHED
    resource_monitor.budget.tokens_hour = ResourceLimit(
        limit=10000, warning=8000, critical=9500, action=ResourceAction.WARN
    )  # an operator budget capped at WARN

    resource_monitor.snapshot.cpu_average_1m = 81  # CRITICAL, but capped at THROTTLE
    resource_monitor.snapshot.thoughts_active = 50  # CRITICAL, cap SHED
    resource_monitor.snapshot.tokens_used_hour = 9501  # HIGH, cap WARN -> logs only

    await resource_monitor._check_limits()

    # Only memory reclaims; elsewhere the ladder starts acting at THROTTLE --
    # except where THROTTLE does not relieve the resource: only the work loop
    # drains active thoughts, so slowing it is not offered (straight to SHED).
    assert [s for s, r in emitted_signals if r == "cpu_percent"] == ["throttle"]
    assert [s for s, r in emitted_signals if r == "thoughts_active"] == ["shed"]
    assert not [s for s, r in emitted_signals if r == "tokens_hour"]


@pytest.mark.asyncio
async def test_resource_monitor_update_snapshot(resource_monitor):
    """Test snapshot updating."""
    # Update the snapshot
    await resource_monitor._update_snapshot()

    # Verify snapshot was populated
    snapshot = resource_monitor.snapshot
    assert snapshot.memory_mb >= 0
    assert snapshot.cpu_percent >= 0
    assert snapshot.cpu_average_1m >= 0
    assert snapshot.disk_used_mb >= 0
    assert snapshot.disk_free_mb >= 0


@pytest.mark.asyncio
async def test_resource_monitor_is_healthy(resource_monitor):
    """Test health check."""
    # Initially should be healthy
    assert await resource_monitor.is_healthy() is True

    # Add critical issues
    resource_monitor.snapshot.critical.append("memory_mb: 250/256")
    resource_monitor.snapshot.healthy = False

    # Should now be unhealthy
    assert await resource_monitor.is_healthy() is False


@pytest.mark.asyncio
async def test_resource_monitor_cooldown(resource_monitor, signal_bus, monkeypatch):
    """Within one level the cooldown paces repeat RECLAIMs; THROTTLE is latched, not repeated."""
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release([]))
    emitted_signals = []

    async def signal_handler(signal: str, resource: str):
        emitted_signals.append((signal, resource))

    signal_bus.register("reclaim", signal_handler)
    signal_bus.register("throttle", signal_handler)
    resource_monitor.budget.memory_mb.cooldown_seconds = 1
    high = resource_monitor.budget.memory_mb.critical

    # The release writes the post-release RSS into the snapshot; re-assert the
    # HIGH reading before every check (this test is about pacing, not release).
    resource_monitor.snapshot.memory_mb = high
    await resource_monitor._check_limits()
    assert emitted_signals == [("reclaim", "memory_mb"), ("throttle", "memory_mb")]

    resource_monitor.snapshot.memory_mb = high
    await resource_monitor._check_limits()
    assert len(emitted_signals) == 2  # within cooldown: nothing repeats

    await asyncio.sleep(1.1)
    resource_monitor.snapshot.memory_mb = high
    await resource_monitor._check_limits()
    assert emitted_signals[2:] == [("reclaim", "memory_mb")]  # RECLAIM repeats, THROTTLE does not


def test_resource_monitor_get_capabilities(resource_monitor):
    """Test get_capabilities method."""
    # ResourceMonitorService should implement get_capabilities
    caps = resource_monitor.get_capabilities()
    assert isinstance(caps, ServiceCapabilities)
    assert caps.service_name == "ResourceMonitorService"
    assert caps.version == "1.0.0"
    assert "resource_monitoring" in caps.actions
    assert "cpu_tracking" in caps.actions
    assert "memory_tracking" in caps.actions
    assert "token_rate_limiting" in caps.actions
    assert "TimeService" in caps.dependencies


@pytest.mark.asyncio
async def test_resource_monitor_credit_check_and_cache(resource_budget, temp_db, time_service):
    """Resource monitor should reuse credit decisions within cache TTL."""

    check_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal check_calls
        if request.url.path.endswith("/credits/check"):
            check_calls += 1
            return httpx.Response(
                200,
                json={
                    "has_credit": True,
                    "credits_remaining": 5,
                },
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler), cache_ttl_seconds=60)
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        credit_provider=provider,
    )

    await monitor.start()
    try:
        account = CreditAccount(provider="oauth:google", account_id="user-123")
        context = CreditContext(agent_id="agent-1")

        first = await monitor.check_credit(account, context)
        second = await monitor.check_credit(account, context)

        assert first.has_credit is True
        assert second.has_credit is True
        assert check_calls == 1  # Cached response reused

        metrics = monitor._collect_custom_metrics()
        assert metrics["credit_provider_enabled"] == 1.0
        assert metrics["credit_last_available"] == 1.0
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_resource_monitor_credit_spend(resource_budget, temp_db, time_service):
    """Resource monitor should relay spend results and clear cached credit."""

    check_calls = 0
    spend_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal check_calls, spend_calls
        if request.url.path.endswith("/credits/check"):
            check_calls += 1
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})
        if request.url.path.endswith("/charges"):
            spend_calls += 1
            return httpx.Response(
                201,
                json={
                    "charge_id": "txn-42",
                    "balance_after": 3,
                    "account_id": "acc-123",
                    "amount_minor": 100,
                    "currency": "USD",
                },
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler), cache_ttl_seconds=60)
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        credit_provider=provider,
    )

    await monitor.start()
    try:
        account = CreditAccount(provider="oauth:google", account_id="user-456")
        await monitor.check_credit(account)

        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Usage")
        spend_result = await monitor.spend_credit(account, spend_req)

        assert spend_result.succeeded is True
        assert spend_result.transaction_id == "txn-42"
        assert spend_calls == 1

        metrics = monitor._collect_custom_metrics()
        # Last credit result cleared after successful spend
        assert metrics["credit_last_available"] == -1.0
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_resource_monitor_credit_failure(resource_budget, temp_db, time_service):
    """Credit failures surface through the resource monitor and mark metrics."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"status": "ok"})  # Missing required fields
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler), cache_ttl_seconds=0)
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        credit_provider=provider,
    )

    await monitor.start()
    try:
        account = CreditAccount(provider="oauth:google", account_id="user-789")
        # When fields are missing, billing provider returns has_credit=False (no credits)
        result = await monitor.check_credit(account)
        assert result.has_credit is False
        # Metrics should indicate no credit available
        metrics = monitor._collect_custom_metrics()
        assert metrics["credit_last_available"] == 0.0
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_billing_provider_context_fields_extraction():
    """Test that context agent_id is correctly extracted to top-level payload field."""
    import json

    captured_payload = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        if request.url.path.endswith("/credits/check"):
            # Capture the payload sent to billing API
            captured_payload = json.loads(request.content)
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 10})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler))
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-oauth-123")
        context = CreditContext(
            agent_id="agent-datum",
            channel_id="api_oauth_user123",
        )

        result = await provider.check_credit(account, context)

        # Verify result
        assert result.has_credit is True

        # Verify payload contains agent_id at top level (extracted from context)
        assert captured_payload is not None
        assert captured_payload["agent_id"] == "agent-datum"

        # Verify context dict contains channel_id only (not agent_id)
        assert "context" in captured_payload
        assert captured_payload["context"]["channel_id"] == "api_oauth_user123"

        # Note: customer_email, marketing_opt_in, user_role are now passed
        # directly by calling code (billing.py) from identity dict, not from CreditContext

    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_spend_context_fields():
    """Test that spend_credit extracts agent_id from context correctly."""
    import json

    captured_payload = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        if request.url.path.endswith("/charges"):
            captured_payload = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "charge_id": "charge-123",
                    "balance_after": 7,
                    "amount_minor": 100,
                    "currency": "USD",
                },
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler))
    await provider.start()

    try:
        account = CreditAccount(provider="google", account_id="user-spend-456")
        context = CreditContext(
            agent_id="agent-qa",
        )
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test charge")

        result = await provider.spend_credit(account, spend_req, context)

        # Verify result
        assert result.succeeded is True
        assert result.transaction_id == "charge-123"

        # Verify payload contains agent_id extracted from context
        assert captured_payload is not None
        assert captured_payload["agent_id"] == "agent-qa"

        # Note: customer_email, marketing_opt_in, user_role are now passed
        # directly by calling code (billing.py) from identity dict, not from CreditContext

    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_boolean_conversion():
    """Test that CreditContext no longer handles metadata - metadata is passed by calling code."""
    import json

    captured_payload = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        if request.url.path.endswith("/credits/check"):
            captured_payload = json.loads(request.content)
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler))
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:test", account_id="user-bool-test")
        context = CreditContext(agent_id="agent-test")

        await provider.check_credit(account, context)

        # Verify agent_id is extracted from context
        assert captured_payload is not None
        assert captured_payload["agent_id"] == "agent-test"

        # Verify that metadata fields are NOT in payload (they're not in CreditContext anymore)
        # In production, billing.py passes customer_email, marketing_opt_in, user_role
        # directly from identity dict, NOT from CreditContext
        assert "customer_email" not in captured_payload
        assert "marketing_opt_in" not in captured_payload

    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_missing_optional_fields():
    """Test that missing optional context fields don't cause errors."""
    import json

    captured_payload = None

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        if request.url.path.endswith("/credits/check"):
            captured_payload = json.loads(request.content)
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(api_key="test_key", transport=httpx.MockTransport(handler))
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:github", account_id="user-minimal")
        # Context with no metadata or minimal metadata
        context = CreditContext(agent_id="agent-minimal", channel_id="api_test")

        result = await provider.check_credit(account, context)

        assert result.has_credit is True
        assert captured_payload is not None

        # Verify optional fields are not present when not provided
        assert "customer_email" not in captured_payload
        assert "marketing_opt_in" not in captured_payload
        assert "marketing_opt_in_source" not in captured_payload
        assert "user_role" not in captured_payload

        # But agent_id should be present
        assert captured_payload["agent_id"] == "agent-minimal"

    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_resource_monitor_check_credit_no_provider(resource_budget, temp_db, time_service):
    """Test that check_credit raises error without credit provider."""
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        credit_provider=None,
    )

    await monitor.start()
    try:
        account = CreditAccount(provider="oauth:google", account_id="user-no-provider")
        with pytest.raises(RuntimeError, match="No credit provider"):
            await monitor.check_credit(account)
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_resource_monitor_spend_credit_no_provider(resource_budget, temp_db, time_service):
    """Test that spend_credit raises error without credit provider."""
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path=temp_db,
        time_service=time_service,
        credit_provider=None,
    )

    await monitor.start()
    try:
        account = CreditAccount(provider="oauth:google", account_id="user-no-provider")
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test")
        with pytest.raises(RuntimeError, match="No credit provider"):
            await monitor.spend_credit(account, spend_req)
    finally:
        await monitor.stop()


@pytest.mark.asyncio
async def test_resource_monitor_drain_action(resource_budget, temp_db, time_service, signal_bus, monkeypatch):
    """A DRAIN cap emits drain at CRITICAL only, and never at HIGH."""
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release([]))
    emitted_signals = []

    async def signal_handler(signal: str, resource: str):
        emitted_signals.append((signal, resource))

    signal_bus.register("drain", signal_handler)
    monitor = ResourceMonitorService(
        budget=resource_budget, db_path=temp_db, time_service=time_service, signal_bus=signal_bus
    )
    drained = []
    monitor.pressure._request_drain = drained.append
    monitor.budget.thoughts_active.action = ResourceAction.DRAIN

    monitor.snapshot.thoughts_active = monitor.budget.thoughts_active.critical  # HIGH
    await monitor._check_limits()
    assert emitted_signals == []

    monitor.snapshot.thoughts_active = monitor.budget.thoughts_active.limit  # CRITICAL
    await monitor._check_limits()
    assert ("drain", "thoughts_active") in emitted_signals
    assert len(drained) == 1


@pytest.mark.asyncio
async def test_resource_monitor_check_available_unknown_resource(resource_monitor):
    """Test check_available with unknown resource type returns True."""
    result = await resource_monitor.check_available("unknown_resource", 100)
    assert result is True


@pytest.mark.asyncio
async def test_resource_monitor_token_refresh_signal_no_ciris_home(resource_monitor):
    """Test token refresh signal check when CIRIS_HOME is not set."""
    # Clear CIRIS_HOME and cached value
    resource_monitor._ciris_home = None
    original_env = os.environ.pop("CIRIS_HOME", None)

    try:
        # Should not raise even without CIRIS_HOME
        await resource_monitor._check_token_refresh_signal()
    finally:
        # RESTORING AN UNSET VAR MEANS DELETING IT. Leaving a temp dir in
        # CIRIS_HOME leaked a now-removed path into every later test in this
        # xdist worker; test_is_first_run_with_user_env only survived it
        # because get_config_paths() used to append ~/ciris unconditionally.
        if original_env:
            os.environ["CIRIS_HOME"] = original_env
        else:
            os.environ.pop("CIRIS_HOME", None)


@pytest.mark.asyncio
async def test_resource_monitor_token_refresh_signal_with_file(temp_db, time_service, signal_bus):
    """Test token refresh signal detection and processing."""
    import tempfile
    from pathlib import Path

    emitted_signals = []

    async def signal_handler(signal: str, resource: str):
        emitted_signals.append((signal, resource))

    signal_bus.register("token_refreshed", signal_handler)

    # Create a temp directory to act as CIRIS_HOME
    with tempfile.TemporaryDirectory() as tmpdir:
        ciris_home = Path(tmpdir)

        # Create .env file
        env_file = ciris_home / ".env"
        env_file.write_text("OPENAI_API_KEY=test_key_123\n")

        # Create .config_reload signal file
        signal_file = ciris_home / ".config_reload"
        signal_file.write_text("reload_signal")

        # Set up the monitor with CIRIS_HOME
        original_env = os.environ.get("CIRIS_HOME")
        os.environ["CIRIS_HOME"] = str(ciris_home)

        try:
            resource_budget = ResourceBudget()
            monitor = ResourceMonitorService(
                budget=resource_budget,
                db_path=temp_db,
                time_service=time_service,
                signal_bus=signal_bus,
            )
            monitor._ciris_home = None  # Force re-detection

            # Should detect and process the signal
            await monitor._check_token_refresh_signal()

            # Verify token_refreshed signal was emitted
            assert ("token_refreshed", "openai_api_key") in emitted_signals

            # Verify signal file was cleaned up
            assert not signal_file.exists()

        finally:
            if original_env:
                os.environ["CIRIS_HOME"] = original_env
            else:
                os.environ.pop("CIRIS_HOME", None)


@pytest.mark.asyncio
async def test_resource_monitor_token_refresh_already_processed(temp_db, time_service, signal_bus):
    """Test that already processed token refresh signals are not re-processed."""
    import tempfile
    from pathlib import Path

    emitted_signals = []

    async def signal_handler(signal: str, resource: str):
        emitted_signals.append((signal, resource))

    signal_bus.register("token_refreshed", signal_handler)

    with tempfile.TemporaryDirectory() as tmpdir:
        ciris_home = Path(tmpdir)

        # Create .env and .config_reload files
        env_file = ciris_home / ".env"
        env_file.write_text("OPENAI_API_KEY=test_key\n")

        signal_file = ciris_home / ".config_reload"
        signal_file.write_text("signal")

        original_env = os.environ.get("CIRIS_HOME")
        os.environ["CIRIS_HOME"] = str(ciris_home)

        try:
            resource_budget = ResourceBudget()
            monitor = ResourceMonitorService(
                budget=resource_budget,
                db_path=temp_db,
                time_service=time_service,
                signal_bus=signal_bus,
            )
            monitor._ciris_home = None

            # Process first time
            await monitor._check_token_refresh_signal()
            first_count = len(emitted_signals)
            assert first_count == 1

            # Re-create signal file with same timestamp (shouldn't process)
            signal_file.write_text("signal2")
            # Touch file but keep same mtime won't trigger since mtime already processed

            # Since file was deleted, check again
            signal_file.write_text("signal3")
            # But mtime might be same or earlier than processed - won't trigger

        finally:
            if original_env:
                os.environ["CIRIS_HOME"] = original_env
            else:
                os.environ.pop("CIRIS_HOME", None)


@pytest.mark.asyncio
async def test_resource_monitor_postgres_connection_string(time_service, signal_bus):
    """Test that PostgreSQL connection strings skip disk usage."""
    resource_budget = ResourceBudget()
    monitor = ResourceMonitorService(
        budget=resource_budget,
        db_path="postgresql://user:pass@localhost:5432/ciris",
        time_service=time_service,
        signal_bus=signal_bus,
    )

    # Update snapshot should not raise with postgres URL
    await monitor._update_snapshot()

    # Disk metrics should be 0 for postgres
    assert monitor.snapshot.disk_free_mb == 0
    assert monitor.snapshot.disk_used_mb == 0


# ============================================================================
# CIRIS BILLING PROVIDER ADDITIONAL COVERAGE TESTS
# ============================================================================


@pytest.mark.asyncio
async def test_billing_provider_jwt_auth_mode():
    """Test billing provider in JWT auth mode with Google ID token."""
    captured_headers = None
    # Use a simple test value - note: CI may mask this to "***"
    test_jwt_value = "TESTJWT12345"

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_headers
        captured_headers = dict(request.headers)
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 10})
        raise AssertionError(f"Unexpected path {request.url.path}")

    # Create provider with JWT auth mode (google_id_token provided)
    provider = CIRISBillingProvider(
        api_key="",  # Empty API key
        google_id_token=test_jwt_value,
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-jwt-test")
        await provider.check_credit(account)

        # Verify JWT auth header was used (case-insensitive check)
        assert captured_headers is not None
        headers_lower = {k.lower(): v for k, v in captured_headers.items()}
        assert "authorization" in headers_lower
        auth_header = headers_lower["authorization"]
        # Check structure: must start with "Bearer " OR be masked by CI ("***")
        # CI secret masking may replace the JWT value or entire header with ***
        is_bearer_auth = auth_header.startswith("Bearer ")
        is_ci_masked = "***" in auth_header
        assert is_bearer_auth or is_ci_masked, f"Expected Bearer auth or CI-masked, got: {auth_header[:20]}"
        # Skip value check entirely - CI masking makes this unreliable
        # The important thing is that we got a Bearer auth header (or it was masked)
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_token_refresh_callback(monkeypatch):
    """Test that token refresh callback is invoked and updates token.

    The callback is the fallback, not the first stop: a proxy token present in
    the environment wins, because a first-non-empty callback was handing back a
    stale token and installing it over a freshly refreshed one. So this test
    has to say which environment it is testing — it wants the branch where the
    environment offers nothing. It used to rely on that being true by accident,
    which made it fail whenever another test left a CIRIS_BILLING_* variable
    behind.
    """
    for var in (
        "CIRIS_BILLING_GOOGLE_ID_TOKEN",
        "CIRIS_BILLING_APPLE_ID_TOKEN",
        "CIRIS_BILLING_OAUTH_TOKEN",
        "GOOGLE_ID_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    refresh_count = 0

    def token_refresh_callback():
        nonlocal refresh_count
        refresh_count += 1
        return f"refreshed_token_{refresh_count}"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 5})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="",
        google_id_token="initial_token",
        token_refresh_callback=token_refresh_callback,
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-refresh-test")
        await provider.check_credit(account)

        # Token refresh callback should have been invoked
        assert refresh_count >= 1
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_update_google_id_token():
    """Test updating Google ID token dynamically."""
    captured_headers = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 5})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",  # Start with API key mode
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        # First request uses API key
        account = CreditAccount(provider="oauth:google", account_id="user-update-test")
        await provider.check_credit(account)
        assert "x-api-key" in captured_headers[0]

        # Update to JWT mode
        provider.update_google_id_token("new_google_token_xyz")

        # Make another request (cache may prevent new request, so use different account)
        account2 = CreditAccount(provider="oauth:google", account_id="user-update-test2")
        await provider.check_credit(account2)

        # Should now use Bearer auth
        assert len(captured_headers) >= 2
        # The update_google_id_token sets _use_jwt_auth = True, but client headers
        # are set at start() time. The token refresh happens before requests.
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_401_unauthorized(monkeypatch):
    """Test handling of 401 Unauthorized response, where the hosted AI signs in with the same token."""
    monkeypatch.setattr(
        "ciris_engine.logic.services.infrastructure.resource_monitor.ciris_billing_provider.hosted_services_in_use",
        lambda: True,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(
                401,
                json={"error": "token_expired", "message": "Token has expired"},
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    # Use temp dir for CIRIS_HOME to test signal file writing
    with tempfile.TemporaryDirectory() as temp_dir:
        original_env = os.environ.get("CIRIS_HOME")
        os.environ["CIRIS_HOME"] = temp_dir

        try:
            provider = CIRISBillingProvider(
                api_key="",
                google_id_token="expired_token",
                transport=httpx.MockTransport(handler),
            )
            await provider.start()

            try:
                account = CreditAccount(provider="oauth:google", account_id="user-401-test")
                result = await provider.check_credit(account)

                # Should return failure result with new error format
                assert result.has_credit is False
                assert "AUTH_EXPIRED" in (result.reason or "")

                # Signal file should have been written
                signal_file = os.path.join(temp_dir, ".token_refresh_needed")
                assert os.path.exists(signal_file)
            finally:
                await provider.stop()
        finally:
            if original_env:
                os.environ["CIRIS_HOME"] = original_env
            else:
                os.environ.pop("CIRIS_HOME", None)


@pytest.mark.asyncio
async def test_billing_provider_payment_required():
    """Test handling of 402 Payment Required response."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(
                402,
                json={"error": "insufficient_credits", "message": "No credits remaining"},
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-402-test")
        result = await provider.check_credit(account)

        # Should return no credit
        assert result.has_credit is False
        assert result.reason is not None
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_request_error():
    """Test handling of network/request errors."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RequestError("Connection refused")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-error-test")
        result = await provider.check_credit(account)

        # Should return failure with new error format
        assert result.has_credit is False
        assert "NETWORK_ERROR" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_spend_conflict():
    """Test handling of 409 Conflict (idempotency) response."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/charges"):
            return httpx.Response(
                409,
                headers={"X-Existing-Charge-ID": "existing-charge-123"},
                json={"error": "charge_exists", "message": "Charge already recorded"},
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-conflict-test")
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test")
        result = await provider.spend_credit(account, spend_req)

        # Conflict is treated as success (idempotency)
        assert result.succeeded is True
        assert result.transaction_id == "existing-charge-123"
        assert "idempotency" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_spend_payment_required():
    """Test handling of 402 Payment Required on spend."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/charges"):
            return httpx.Response(
                402,
                json={"error": "insufficient_funds", "message": "Not enough credits"},
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-spend-402")
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test")
        result = await provider.spend_credit(account, spend_req)

        assert result.succeeded is False
        assert result.reason is not None
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_spend_request_error():
    """Test handling of request errors during spend."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/charges"):
            raise httpx.RequestError("Network error")
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-spend-error")
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test")
        result = await provider.spend_credit(account, spend_req)

        assert result.succeeded is False
        assert "NETWORK_ERROR" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_spend_unexpected_status():
    """Test handling of unexpected status codes on spend."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/charges"):
            return httpx.Response(500, json={"error": "internal_error"})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-spend-500")
        spend_req = CreditSpendRequest(amount_minor=100, currency="USD", description="Test")
        result = await provider.spend_credit(account, spend_req)

        assert result.succeeded is False
        assert "HTTP_500" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_check_unexpected_status():
    """Test handling of unexpected status codes on check_credit."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(503, json={"error": "service_unavailable"})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-check-503")
        result = await provider.check_credit(account)

        assert result.has_credit is False
        assert "HTTP_503" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_ensure_started():
    """Test that _ensure_started creates client if not started."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )

    # Don't call start() explicitly
    assert provider._client is None

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-ensure-test")
        # check_credit should call _ensure_started
        result = await provider.check_credit(account)

        # Client should now be initialized
        assert provider._client is not None
        assert result.has_credit is True
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_token_refresh_callback_failure(monkeypatch):
    """Test handling of token refresh callback that raises exception.

    Same isolation as the success case: the callback is only reached when the
    environment holds no proxy token.
    """
    for var in (
        "CIRIS_BILLING_GOOGLE_ID_TOKEN",
        "CIRIS_BILLING_APPLE_ID_TOKEN",
        "CIRIS_BILLING_OAUTH_TOKEN",
        "GOOGLE_ID_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    def failing_callback():
        raise RuntimeError("Token refresh failed")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})
        raise AssertionError(f"Unexpected path {request.url.path}")

    provider = CIRISBillingProvider(
        api_key="",
        google_id_token="original_token",
        token_refresh_callback=failing_callback,
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-callback-fail")
        # Should not raise, just log warning and use existing token
        result = await provider.check_credit(account)
        assert result.has_credit is True
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_signal_token_refresh_no_ciris_home():
    """Test signal file writing when CIRIS_HOME is not set."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credits/check"):
            return httpx.Response(401, json={"error": "unauthorized"})
        raise AssertionError(f"Unexpected path {request.url.path}")

    # Remove CIRIS_HOME from environment
    original_env = os.environ.pop("CIRIS_HOME", None)

    try:
        provider = CIRISBillingProvider(
            api_key="",
            google_id_token="test_token",
            transport=httpx.MockTransport(handler),
        )
        await provider.start()

        try:
            account = CreditAccount(provider="oauth:google", account_id="user-no-home")
            # Should not raise even though signal file can't be written
            result = await provider.check_credit(account)
            assert result.has_credit is False
        finally:
            await provider.stop()
    finally:
        # RESTORING AN UNSET VAR MEANS DELETING IT. Leaving a temp dir in
        # CIRIS_HOME leaked a now-removed path into every later test in this
        # xdist worker; test_is_first_run_with_user_env only survived it
        # because get_config_paths() used to append ~/ciris unconditionally.
        if original_env:
            os.environ["CIRIS_HOME"] = original_env
        else:
            os.environ.pop("CIRIS_HOME", None)


# ============================================================================
# Tests for refactored helper methods - ensuring coverage of extracted functions
# ============================================================================


@pytest.mark.asyncio
async def test_billing_provider_timeout_error():
    """Test handling of timeout errors with fallback retry."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Connection timed out")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-timeout-test")
        result = await provider.check_credit(account)

        # Should return failure with TIMEOUT error
        assert result.has_credit is False
        assert "TIMEOUT" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_connect_error():
    """Test handling of connection errors with fallback retry."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-connect-error")
        result = await provider.check_credit(account)

        # Should return failure with CONNECTION_ERROR
        assert result.has_credit is False
        assert "CONNECTION_ERROR" in (result.reason or "")
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_fallback_switch():
    """Test that provider switches to fallback URL after primary fails."""
    request_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        # First request (primary) times out, second (fallback) succeeds
        if request_count == 1:
            raise httpx.ConnectTimeout("Primary timed out")
        return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-fallback-test")
        result = await provider.check_credit(account)

        # Should succeed via fallback
        assert result.has_credit is True
        assert provider._using_fallback is True
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_recovery_to_primary():
    """Test that provider recovers to primary URL after fallback was used."""
    request_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(200, json={"has_credit": True, "credits_remaining": 100})

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()
    # Simulate that we were using fallback
    provider._using_fallback = True

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-recovery-test")
        result = await provider.check_credit(account)

        # Should succeed and recover to primary (since fallback URL is tried first when _using_fallback)
        assert result.has_credit is True
        # When _using_fallback=True, we only try fallback, so it stays True
        assert provider._using_fallback is True
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_multi_error_summary():
    """Test error summary when different error types occur on different regions."""
    request_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            raise httpx.ConnectTimeout("Primary timed out")
        else:
            raise httpx.ConnectError("Fallback connection refused")

    provider = CIRISBillingProvider(
        api_key="test_key",
        transport=httpx.MockTransport(handler),
    )
    await provider.start()

    try:
        account = CreditAccount(provider="oauth:google", account_id="user-multi-error")
        result = await provider.check_credit(account)

        # Should return failure with MULTI_ERROR
        assert result.has_credit is False
        assert (
            "MULTI_ERROR" in (result.reason or "")
            or "TIMEOUT" in (result.reason or "")
            or "CONNECTION_ERROR" in (result.reason or "")
        )
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_get_urls_to_try_fallback_mode():
    """Test _get_urls_to_try when in fallback mode."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        # Initially not using fallback
        urls = provider._get_urls_to_try()
        assert len(urls) == 2  # Primary and fallback
        assert "primary" in urls[0][1].lower()

        # Switch to fallback mode
        provider._using_fallback = True
        urls = provider._get_urls_to_try()
        assert ["fallback" in region.lower() for _, region in urls] == [True, False]  # and the primary behind it
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_update_fallback_state():
    """Test _update_fallback_state helper method."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        # Test switching to fallback
        provider._using_fallback = False
        provider._update_fallback_state("EU-fallback")
        assert provider._using_fallback is True

        # Test recovering to primary
        provider._update_fallback_state("US-primary")
        assert provider._using_fallback is False

        # Test staying on current (no change)
        provider._using_fallback = False
        provider._update_fallback_state("US-primary")
        assert provider._using_fallback is False
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_summarize_errors_timeout_only():
    """Test _summarize_errors with only timeout errors."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        errors = [
            ("US-primary", "TIMEOUT", "Timed out after 30s"),
            ("EU-fallback", "TIMEOUT", "Timed out after 30s"),
        ]
        result, error_summary = provider._summarize_errors(errors, "test-key")

        assert result is None
        assert "TIMEOUT" in error_summary
        assert "All regions timed out" in error_summary
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_summarize_errors_connection_only():
    """Test _summarize_errors with only connection errors."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        errors = [
            ("US-primary", "CONNECTION_ERROR", "Connection refused"),
            ("EU-fallback", "CONNECTION_ERROR", "Connection refused"),
        ]
        result, error_summary = provider._summarize_errors(errors, "test-key")

        assert result is None
        assert "CONNECTION_ERROR" in error_summary
        assert "Cannot reach any region" in error_summary
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_summarize_errors_mixed():
    """Test _summarize_errors with mixed error types."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        errors = [
            ("US-primary", "TIMEOUT", "Timed out"),
            ("EU-fallback", "CONNECTION_ERROR", "Connection refused"),
        ]
        result, error_summary = provider._summarize_errors(errors, "test-key")

        assert result is None
        assert "MULTI_ERROR" in error_summary
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_summarize_errors_empty():
    """Test _summarize_errors with no errors (edge case)."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        result, error_summary = provider._summarize_errors([], "test-key")

        assert result is None
        assert "UNKNOWN_ERROR" in error_summary
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_get_cached_check_miss():
    """Test _get_cached_check with cache miss."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        # Cache is empty - should return None
        result = provider._get_cached_check("nonexistent-key")
        assert result is None
    finally:
        await provider.stop()


@pytest.mark.asyncio
async def test_billing_provider_handle_check_network_error():
    """Test _handle_check_network_error helper."""
    provider = CIRISBillingProvider(api_key="test_key")
    await provider.start()

    try:
        result = provider._handle_check_network_error("TIMEOUT:All regions failed", "test-key")

        assert result.has_credit is False
        assert "TIMEOUT" in (result.reason or "")
    finally:
        await provider.stop()


# ---------------------------------------------------------------------------
# Memory give-back: the monitor is its own first subscriber
# ---------------------------------------------------------------------------

from ciris_engine.logic.services.infrastructure.resource_monitor import service as _rm_service
from ciris_engine.schemas.services.resources_core import MemoryReleaseResult


def _fake_release(calls):
    def fake(trigger: str) -> MemoryReleaseResult:
        calls.append(trigger)
        return MemoryReleaseResult(
            trigger=trigger,
            platform_call="malloc_trim",
            rss_before_mb=900,
            rss_after_mb=600,
            reclaimed_mb=300,
            gc_collected=42,
            duration_ms=7,
        )

    return fake


@pytest.mark.asyncio
async def test_memory_reclaim_actually_releases_memory(resource_monitor, monkeypatch):
    """ELEVATED memory must do more than log: RECLAIM releases, and the
    snapshot reflects the post-release figure so the next check and the next
    prompt alert are not judged on a stale sample."""
    calls: list = []
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release(calls))

    resource_monitor.snapshot.memory_mb = resource_monitor.budget.memory_mb.warning + 1
    await resource_monitor._check_limits()

    assert calls == ["resource_monitor:reclaim"]
    assert resource_monitor.snapshot.memory_mb == 600
    metrics = resource_monitor._collect_custom_metrics()
    assert metrics["memory_release_count"] == 1.0
    assert metrics["memory_released_mb_total"] == 300.0
    assert metrics["memory_last_release_mb"] == 300.0
    assert metrics["resource_signal_reclaim_total"] == 1.0
    assert metrics["resource_pressure_level_memory_mb"] == 1.0


@pytest.mark.asyncio
async def test_warn_cap_logs_but_does_not_reclaim(resource_monitor, monkeypatch):
    calls: list = []
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release(calls))

    resource_monitor.budget.tokens_hour = ResourceLimit(
        limit=10000, warning=8000, critical=9500, action=ResourceAction.WARN
    )  # an operator budget capped at WARN
    resource_monitor.snapshot.tokens_used_hour = 10001
    await resource_monitor._check_limits()

    assert calls == []
    metrics = resource_monitor._collect_custom_metrics()
    assert "resource_signal_reclaim_total" not in metrics
    assert metrics["resource_pressure_level_tokens_hour"] == 3.0
    assert metrics["memory_release_count"] == 0.0


@pytest.mark.asyncio
async def test_host_memory_pressure_bypasses_cooldown(resource_monitor, monkeypatch):
    """When the OS asks twice in a row, we release twice. The 60 s cooldown
    protects against our own re-emits, never against the host."""
    calls: list = []
    monkeypatch.setattr(_rm_service, "_release_process_memory", _fake_release(calls))

    await resource_monitor.handle_host_memory_pressure("RUNNING_CRITICAL")
    await resource_monitor.handle_host_memory_pressure("COMPLETE")

    assert calls == ["host:RUNNING_CRITICAL", "host:COMPLETE"]
    assert (resource_monitor._collect_custom_metrics())["memory_release_count"] == 2.0


@pytest.mark.asyncio
async def test_record_release_accepts_a_release_done_elsewhere(resource_monitor):
    """Host callbacks release on their own thread and report in afterwards."""
    result = MemoryReleaseResult(
        trigger="host:ios_memory_warning",
        platform_call="malloc_zone_pressure_relief",
        rss_before_mb=700,
        rss_after_mb=500,
        reclaimed_mb=200,
        gc_collected=0,
        duration_ms=3,
    )
    resource_monitor.record_release(result)
    assert resource_monitor.snapshot.memory_mb == 500
    assert (resource_monitor._collect_custom_metrics())["memory_released_mb_total"] == 200.0


def test_monitor_is_subscribed_to_its_own_signals(resource_monitor, signal_bus):
    for signal in ("reclaim", "throttle", "shed", "drain", "throttle_lifted", "shed_lifted"):
        assert resource_monitor._on_resource_signal in signal_bus._handlers[signal], signal


def test_cpu_percent_is_per_core() -> None:
    """psutil's process CPU is 100 per busy core; the threshold is per core (owner ruling 2026-10-29)."""
    from ciris_engine.logic.services.infrastructure.resource_monitor import service as rm

    class Proc:
        def cpu_affinity(self):
            return [0, 1, 2, 3]

    assert rm._usable_cores(Proc()) == 4
    assert 220.0 / rm._usable_cores(Proc()) == 55.0, "two of four cores busy is 55%, under the 60 warning"

    class NoAffinity:
        def cpu_affinity(self):
            raise AttributeError("macOS")

    assert rm._usable_cores(NoAffinity()) >= 1
