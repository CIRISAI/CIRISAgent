"""Unit tests for GraphAuditService."""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator, Generator
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from ciris_engine.logic.services.graph.audit_service import GraphAuditService
from ciris_engine.schemas.runtime.audit import AuditActionContext
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.services.core import ServiceCapabilities, ServiceStatus
from ciris_engine.schemas.services.graph.audit import AuditEventData, VerificationReport
from ciris_engine.schemas.services.graph_core import GraphNode, NodeType


class TestGraphAuditService:
    """Test cases for GraphAuditService."""

    @pytest.fixture
    def mock_time_service(self) -> Mock:
        """Create mock time service."""
        current_time = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        mock_service = Mock()
        mock_service.now.return_value = current_time
        mock_service.now_iso.return_value = current_time.isoformat()
        return mock_service

    @pytest.fixture
    def mock_memory_bus(self) -> Mock:
        """Create mock memory bus."""
        bus = Mock()
        bus.memorize = AsyncMock()
        bus.recall = AsyncMock(return_value=[])
        bus.search = AsyncMock(return_value=[])
        return bus

    @pytest_asyncio.fixture
    async def audit_service(
        self, mock_time_service: Mock, mock_memory_bus: Mock
    ) -> AsyncGenerator[GraphAuditService, None]:
        """Create GraphAuditService instance."""
        import os as _os
        import tempfile

        # A3 cutover / 2.9.7 second-signer removal: wire a real persist
        # engine WITH a local signing identity (mirroring db/core.py's
        # _construct_engine) pointed at a temp DB. The audit service signs
        # via engine.audit_seal_entry — no CIRISVerify mock is needed. Same
        # pattern as test_audit_service.py — capture+restore module-globals
        # on teardown so cross-test isolation is preserved.
        import ciris_engine.logic.persistence.models.graph as _graph_mod
        from ciris_engine.logic.persistence._substrate import Engine, reset_engine  # type: ignore[import-untyped]

        from ciris_engine.logic.persistence.models.graph import set_persist_engine

        _prior_engine = _graph_mod._engine
        _prior_dsn = _graph_mod._engine_dsn
        with tempfile.NamedTemporaryFile(suffix="-persist.db", delete=False) as _pf:
            persist_db_path = _pf.name
        seed_path = persist_db_path + ".seed"
        with open(seed_path, "wb") as _sf:
            _sf.write(_os.urandom(32))
        pqc_seed_path = persist_db_path + ".pqc"
        with open(pqc_seed_path, "wb") as _qf:
            _qf.write(_os.urandom(32))
        reset_engine()  # un-pin any engine a prior fixture wired (process-singleton)
        persist_engine = Engine(
            f"sqlite:///{persist_db_path}",
            "test-audit-key",
            local_key_id="test-audit-key",
            local_key_path=seed_path,
            local_pqc_key_id="test-audit-key-pqc",
            local_pqc_key_path=pqc_seed_path,
        )
        # persist 62: audit_record_entry verifies the entry's composite signature under the signer's held
        # key:record, the node's own included. A node places its own record at boot; the fixture does it here.
        persist_engine.register_self_federation_key("agent")
        set_persist_engine(persist_engine, dsn=f"sqlite:///{persist_db_path}")

        with tempfile.TemporaryDirectory() as temp_dir:
            service = GraphAuditService(
                memory_bus=mock_memory_bus,
                time_service=mock_time_service,
                retention_days=30,
                db_path=f"{temp_dir}/test_audit.db",  # Use temporary database
                export_path=f"{temp_dir}/audit_export.jsonl",  # Provide export path
            )
            yield service
            # Ensure service is stopped if it was started
            try:
                if hasattr(service, "_started") and service._started:
                    if hasattr(service, "_export_task") and service._export_task:
                        service._export_task.cancel()
                        try:
                            await service._export_task
                        except asyncio.CancelledError:
                            pass  # Expected when cancelling
                    service._started = False
            except Exception:
                pass  # Ignore errors during cleanup
        # Restore prior persist engine state (cross-test isolation)
        _graph_mod._engine = _prior_engine
        _graph_mod._engine_dsn = _prior_dsn
        for _p in (persist_db_path, seed_path, pqc_seed_path):
            try:
                _os.unlink(_p)
            except OSError:
                pass

    @pytest.mark.asyncio
    async def test_start_stop(self, audit_service: GraphAuditService) -> None:
        """Test service start and stop."""
        # Start
        await audit_service.start()
        assert hasattr(audit_service, "_started")
        assert audit_service._started is True

        # Stop - cancel export task to prevent teardown issues
        if hasattr(audit_service, "_export_task") and audit_service._export_task:
            audit_service._export_task.cancel()
            try:
                await audit_service._export_task
            except asyncio.CancelledError:
                pass  # Expected when cancelling
        audit_service._started = False
        # Service should be stopped
        assert audit_service._started is False

    @pytest.mark.asyncio
    async def test_log_event_keeps_who_did_what_and_why(
        self, audit_service: GraphAuditService, mock_memory_bus: Mock
    ) -> None:
        """0.6 end-to-end run: the owner's stop and resume were signed into the audit chain with actor "system",
        entity "unknown", reason "event_logged" and no metadata, because the event was rebuilt from members an
        AuditEventData does not have."""
        await audit_service.start()
        event_data = AuditEventData(
            entity_id="runtime",
            actor="urn:ietf:params:oauth:ckt:sha-256:owner",
            action="agent_stopped_by_owner",
            resource="processor",
            reason="drill",
            metadata={"paused_at": "2026-12-05T04:51:00+00:00"},
        )
        await audit_service.log_event(event_type="agent_stopped_by_owner", event_data=event_data)

        dumped = str(mock_memory_bus.memorize.call_args[1]["node"].model_dump())
        assert "urn:ietf:params:oauth:ckt:sha-256:owner" in dumped
        assert "event_logged" not in dumped and "unknown" not in dumped

    @pytest.mark.asyncio
    async def test_log_event(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging an event."""
        await audit_service.start()

        # Log an event
        event_data = AuditEventData(
            entity_id="TestService",
            actor="system",
            outcome="success",
            severity="info",
            action="start",
            resource="service",
            reason="service startup",
            metadata={"version": "1.0.0"},
        )

        await audit_service.log_event(event_type="service_start", event_data=event_data)

        # Should create and store audit entry
        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]
        node = call_args["node"]

        assert isinstance(node, GraphNode)
        # Check the audit entry was created properly
        assert node.type == NodeType.AUDIT_ENTRY
        assert call_args["handler_name"] == "audit_service"

    @pytest.mark.asyncio
    async def test_log_action(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging an action."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        # Log an action
        context = AuditActionContext(
            thought_id="thought123",
            task_id="task123",
            handler_name="auth_handler",
            parameters={"user_id": "user123", "method": "token"},
        )

        await audit_service.log_action(action_type=HandlerActionType.TOOL, context=context, outcome="success")

        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]
        node = call_args["node"]

        assert call_args["handler_name"] == "audit_service"
        assert call_args["metadata"]["immutable"] is True

    @pytest.mark.asyncio
    async def test_log_authentication_failure(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging failed authentication."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        # Log failed auth event
        event_data = AuditEventData(
            entity_id="user123",
            actor="auth_service",
            outcome="failure",
            severity="warning",
            action="authenticate",
            resource="auth",
            reason="Invalid credentials",
            metadata={"method": "password", "ip_address": "192.168.1.1"},
        )

        await audit_service.log_event(event_type="auth_failure", event_data=event_data)

        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]

        assert call_args["handler_name"] == "audit_service"
        assert call_args["metadata"]["immutable"] is True

    @pytest.mark.asyncio
    async def test_log_configuration_change(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging configuration changes."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        event_data = AuditEventData(
            entity_id="ConfigService",
            actor="admin",
            outcome="success",
            severity="info",
            action="update_config",
            resource="config",
            reason="configuration update",
            metadata={"config_key": "max_retries", "old_value": "3", "new_value": "5"},
        )

        await audit_service.log_event(event_type="config_change", event_data=event_data)

        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]

        assert call_args["handler_name"] == "audit_service"

    @pytest.mark.asyncio
    async def test_log_data_access(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging data access events."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        event_data = AuditEventData(
            entity_id="patient_record:12345",
            actor="user123",
            outcome="success",
            severity="info",
            action="read",
            resource="patient_record",
            reason="data access",
            metadata={"resource_type": "patient_record", "resource_id": "12345"},
        )

        await audit_service.log_event(event_type="data_access", event_data=event_data)

        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]

        assert call_args["handler_name"] == "audit_service"

    @pytest.mark.asyncio
    async def test_log_error(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test logging error events."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        event_data = AuditEventData(
            entity_id="DataProcessor",
            actor="system",
            outcome="error",
            severity="error",
            action="process_data",
            resource="data_processor",
            reason="Invalid input format",
            metadata={
                "error_type": "ValidationError",
                "error_message": "Invalid input format",
                "stack_trace": "File x, line y...",
            },
        )

        await audit_service.log_event(event_type="error", event_data=event_data)

        mock_memory_bus.memorize.assert_called_once()
        call_args = mock_memory_bus.memorize.call_args[1]

        assert call_args["handler_name"] == "audit_service"

    @pytest.mark.asyncio
    async def test_query_audit_trail(
        self, audit_service: GraphAuditService, mock_memory_bus: Mock, mock_time_service: Mock
    ) -> None:
        """Test querying audit trail."""
        from ciris_engine.schemas.services.graph.audit import AuditQuery

        await audit_service.start()

        # Mock search to return empty list (since query_audit_trail now uses search)
        mock_memory_bus.search = AsyncMock(return_value=[])

        # Create query object
        query = AuditQuery(
            start_time=mock_time_service.now() - timedelta(hours=1), end_time=mock_time_service.now(), limit=10
        )

        # Query audit trail
        entries = await audit_service.query_audit_trail(query)

        # Should call search
        mock_memory_bus.search.assert_called_once()

        # Should return list (empty in this case)
        assert isinstance(entries, list)

    @pytest.mark.asyncio
    async def test_get_audit_trail(self, audit_service: GraphAuditService, mock_memory_bus: Mock) -> None:
        """Test getting audit trail for entity."""
        await audit_service.start()

        # Mock recall_timeseries
        mock_memory_bus.recall_timeseries = AsyncMock(return_value=[])

        # Get audit trail for specific entity
        entries = await audit_service.get_audit_trail(entity_id="entity123", hours=24)

        # Should call recall_timeseries
        mock_memory_bus.recall_timeseries.assert_called_once()
        call_args = mock_memory_bus.recall_timeseries.call_args

        assert call_args[1]["scope"] == "local"
        assert call_args[1]["handler_name"] == "audit_service"

        # Should return list
        assert isinstance(entries, list)

    @pytest.mark.asyncio
    async def test_verify_audit_integrity(self, audit_service: GraphAuditService) -> None:
        """Test audit integrity verification."""
        await audit_service.start()

        # Hash chain is enabled by default, so with no entries it should verify successfully
        report = await audit_service.verify_audit_integrity()

        assert isinstance(report, VerificationReport)
        assert report.verified is True  # Empty chain verifies successfully
        assert report.total_entries == 0
        assert report.valid_entries == 0
        assert report.invalid_entries == 0
        assert report.chain_intact is True
        assert len(report.errors) == 0

    @pytest.mark.asyncio
    async def test_export_audit_data(self, audit_service, mock_memory_bus):
        """Test exporting audit data."""
        await audit_service.start()

        # Mock query results
        mock_memory_bus.recall_timeseries = AsyncMock(return_value=[])

        # Export should work now that export_path is configured
        result = await audit_service.export_audit_data(
            start_time=datetime.now(timezone.utc) - timedelta(days=1), format="jsonl"
        )
        # Should return a valid path string
        assert result is not None
        assert isinstance(result, str)
        assert "audit_export" in result

    def test_get_capabilities(self, audit_service):
        """Test getting service capabilities."""
        caps = audit_service.get_capabilities()

        assert isinstance(caps, ServiceCapabilities)
        assert caps.service_name == "GraphAuditService"
        assert "log_action" in caps.actions
        assert "log_event" in caps.actions
        assert "query_audit_trail" in caps.actions
        assert caps.version == "2.0.0"  # GraphAuditService is v2

    def test_get_status(self, audit_service):
        """Test getting service status."""
        status = audit_service.get_status()

        assert isinstance(status, ServiceStatus)
        # Service is not started in this test, so it won't be healthy
        assert status.is_healthy is False
        assert "cached_entries" in status.metrics
        assert "pending_exports" in status.metrics
        assert "hash_chain_enabled" in status.metrics

    @pytest.mark.asyncio
    async def test_concurrent_log_events(self, audit_service, mock_memory_bus):
        """Test concurrent event logging."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        # Create multiple events concurrently
        tasks = []
        for i in range(10):
            event_data = AuditEventData(
                entity_id=f"Service{i}",
                actor="system",
                outcome="success",
                severity="info",
                action="data_access",
                metadata={"index": i},
            )
            task = audit_service.log_event(event_type="data_access", event_data=event_data)
            tasks.append(task)

        await asyncio.gather(*tasks)

        # All should succeed
        assert mock_memory_bus.memorize.call_count == 10

    @pytest.mark.asyncio
    async def test_log_with_large_metadata(self, audit_service, mock_memory_bus):
        """Test logging with large metadata objects."""
        await audit_service.start()

        # Reset mock to clear startup entries
        mock_memory_bus.reset_mock()

        # Create large metadata - must be flat dict with primitive values
        large_metadata = {
            "data": "x" * 10000,  # 10KB of data
            "item_count": 100,
            "processing_time": 45.67,
            "is_large": True,
            "nested_level1": "value1",
            "nested_level2": "value2",
        }

        event_data = AuditEventData(
            entity_id="LargeService",
            actor="system",
            outcome="success",
            severity="info",
            action="data_access",
            metadata=large_metadata,
        )

        await audit_service.log_event(event_type="data_access", event_data=event_data)

        # Should handle large data
        mock_memory_bus.memorize.assert_called_once()

    def test_get_node_type(self, audit_service):
        """Test that audit service uses correct node type."""
        node_type = audit_service.get_node_type()
        assert node_type == "AUDIT"
