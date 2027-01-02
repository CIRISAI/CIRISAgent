"""Comprehensive tests for connector management API endpoints."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from ciris_adapters.external_data_sql import connector_routes
from ciris_engine.logic.adapters.api.adapter_routes import serve
from ciris_engine.logic.adapters.api.app import create_app
from tests.fixtures.auth import make_login_request


@pytest.fixture
def client_with_auth(test_db):
    """Create test client with admin authentication.

    Note: CIRIS_TESTING_MODE is set globally in tests/conftest.py
    """
    from ciris_engine.logic.adapters.api.services.auth_service import APIAuthService
    from tests.fixtures.auth import setup_test_admin_user

    app = create_app()
    serve(SimpleNamespace(adapters=[SimpleNamespace(app=app)]), connector_routes.router)
    app.state.auth_service = APIAuthService()
    setup_test_admin_user(app.state.auth_service)

    client = TestClient(app)
    client.auth_headers = make_login_request(client)
    client.app = app

    # An adapter that takes every connector and answers every test, unless a test puts another in its place.
    app.state.tool_bus = _a_tool_bus(success=True)
    connector_routes._connector_registry.clear()
    connector_routes.bind_service(None)

    yield client

    connector_routes.bind_service(None)


def _a_tool_bus(success, error=None):
    bus = MagicMock()
    bus.execute_tool = AsyncMock(return_value=SimpleNamespace(success=success, error=error))
    return bus


def _sql_request(name="Test DB", **changed):
    config = {
        "connector_name": name,
        "database_type": "postgres",
        "host": "localhost",
        "port": 5432,
        "database": "db",
        "username": "user",
        "password": "pass",
    }
    config.update(changed)
    return {"connector_type": "sql", "config": config}


def _register(client, **changed):
    answer = client.post("/v1/connectors/sql", json=_sql_request(**changed), headers=client.auth_headers)
    assert answer.status_code == status.HTTP_200_OK, answer.text
    return answer.json()["data"]["connector_id"]


def _listed(client):
    return client.get("/v1/connectors", headers=client.auth_headers).json()["data"]["connectors"]


class _AService:
    """Stands in for the adapter's SQL service: it holds one connector and says what it was told to forget."""

    def __init__(self, holds):
        self.holds = holds
        self.forgotten = []

    def forget_connector(self, connector_id):
        self.forgotten.append(connector_id)
        if connector_id != self.holds:
            return False
        self.holds = None
        return True


class TestRegisterSQLConnector:
    """Test SQL connector registration."""

    def test_register_sql_connector_success(self, client_with_auth):
        """Test successful SQL connector registration."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test Postgres DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "test_db",
                "username": "test_user",
                "password": "test_password",
                "ssl_enabled": True,
            },
        }

        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["connector_id"].startswith("sql_postgres_")
        assert data["data"]["connector_type"] == "sql"
        assert data["data"]["connector_name"] == "Test Postgres DB"
        assert data["data"]["status"] == "registered"

    def test_register_sql_connector_missing_fields_fails(self, client_with_auth):
        """Test that missing required fields are rejected."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Incomplete DB",
                "database_type": "postgres",
                # Missing host, port, database, username, password
            },
        }

        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_register_sql_connector_invalid_database_type_fails(self, client_with_auth):
        """Test that invalid database type is rejected."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Invalid DB",
                "database_type": "mongodb",  # Not a valid SQL type
                "host": "localhost",
                "port": 27017,
                "database": "test",
                "username": "user",
                "password": "pass",
            },
        }

        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_register_sql_connector_requires_admin(self, client_with_auth):
        """Test that connector registration requires admin privileges."""
        # Try to register without auth (should get 401)
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "test",
                "username": "user",
                "password": "pass",
            },
        }

        # Test without authentication
        response = client_with_auth.post("/v1/connectors/sql", json=request_data)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_register_non_sql_connector_via_sql_endpoint_fails(self, client_with_auth):
        """Test that non-SQL connectors are rejected at SQL endpoint."""
        request_data = {
            "connector_type": "rest",  # Should use /connectors, not /connectors/sql
            "config": {"connector_name": "REST API", "base_url": "https://api.example.com"},
        }

        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestListConnectors:
    """Test listing connectors."""

    def test_list_empty_connectors(self, client_with_auth):
        """Test listing when no connectors are registered."""
        response = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["total"] == 0
        assert data["data"]["connectors"] == []

    def test_list_connectors_after_registration(self, client_with_auth):
        """Test listing connectors after registering some."""
        # Register 2 connectors
        for i in range(2):
            request_data = {
                "connector_type": "sql",
                "config": {
                    "connector_name": f"Test DB {i+1}",
                    "database_type": "postgres",
                    "host": f"db{i+1}.example.com",
                    "port": 5432,
                    "database": f"db{i+1}",
                    "username": "user",
                    "password": "pass",
                },
            }
            client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)

        # List all
        response = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["data"]["total"] == 2
        assert len(data["data"]["connectors"]) == 2

    def test_list_connectors_filtered_by_type(self, client_with_auth):
        """Test listing connectors filtered by type."""
        # Register SQL connector
        sql_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "SQL DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        client_with_auth.post("/v1/connectors/sql", json=sql_data, headers=client_with_auth.auth_headers)

        # List filtered by SQL
        response = client_with_auth.get("/v1/connectors?connector_type=sql", headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["data"]["total"] == 1
        assert data["data"]["connectors"][0]["connector_type"] == "sql"

    def test_list_connectors_requires_admin(self, client_with_auth):
        """Test that listing requires admin privileges."""
        # Try without auth
        response = client_with_auth.get("/v1/connectors")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestTestConnector:
    """Test connector testing endpoint."""

    def test_test_connector_success(self, client_with_auth):
        """Test testing a connector."""
        # Register connector first
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        register_response = client_with_auth.post(
            "/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers
        )
        connector_id = register_response.json()["data"]["connector_id"]

        # Test connector
        test_response = client_with_auth.post(
            f"/v1/connectors/{connector_id}/test", headers=client_with_auth.auth_headers
        )

        assert test_response.status_code == status.HTTP_200_OK
        data = test_response.json()
        # The adapter answered the test query, so the test ran and passed.
        assert data["data"]["success"] is True and data["data"]["performed"] is True
        assert data["data"]["connector_id"] == connector_id
        assert "message" in data["data"]
        assert "latency_ms" in data["data"]

    def test_test_nonexistent_connector_fails(self, client_with_auth):
        """Test testing non-existent connector."""
        response = client_with_auth.post("/v1/connectors/nonexistent/test", headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestUpdateConnector:
    """Test connector update endpoint."""

    def test_update_connector_config(self, client_with_auth):
        """Test updating connector configuration."""
        # Register connector
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        register_response = client_with_auth.post(
            "/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers
        )
        connector_id = register_response.json()["data"]["connector_id"]

        # Update config
        update_data = {"config": {"host": "newhost.example.com", "port": 5433}}

        update_response = client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json=update_data, headers=client_with_auth.auth_headers
        )

        assert update_response.status_code == status.HTTP_200_OK
        data = update_response.json()
        assert data["success"] is True
        assert data["data"]["connector_id"] == connector_id

    def test_update_connector_enable_disable(self, client_with_auth):
        """Test enabling/disabling connector."""
        # Register connector
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        register_response = client_with_auth.post(
            "/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers
        )
        connector_id = register_response.json()["data"]["connector_id"]

        # Disable
        update_response = client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"enabled": False}, headers=client_with_auth.auth_headers
        )

        assert update_response.status_code == status.HTTP_200_OK
        data = update_response.json()
        assert data["data"]["enabled"] is False
        assert data["data"]["status"] == "disabled"

    def test_update_nonexistent_connector_fails(self, client_with_auth):
        """Test updating non-existent connector."""
        update_data = {"config": {"host": "newhost.example.com"}}

        response = client_with_auth.patch(
            "/v1/connectors/nonexistent", json=update_data, headers=client_with_auth.auth_headers
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestDeleteConnector:
    """Test connector deletion endpoint."""

    def test_delete_connector_success(self, client_with_auth):
        """Test successful connector deletion."""
        # Register connector
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        register_response = client_with_auth.post(
            "/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers
        )
        connector_id = register_response.json()["data"]["connector_id"]

        # Delete
        delete_response = client_with_auth.delete(
            f"/v1/connectors/{connector_id}", headers=client_with_auth.auth_headers
        )

        assert delete_response.status_code == status.HTTP_200_OK
        data = delete_response.json()
        assert data["success"] is True
        assert data["data"]["connector_id"] == connector_id

        # Verify deleted
        list_response = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)
        assert list_response.json()["data"]["total"] == 0

    def test_delete_nonexistent_connector_fails(self, client_with_auth):
        """Test deleting non-existent connector."""
        response = client_with_auth.delete("/v1/connectors/nonexistent", headers=client_with_auth.auth_headers)

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_requires_admin(self, client_with_auth):
        """Test that deletion requires admin privileges."""
        # Try without proper auth
        response = client_with_auth.delete("/v1/connectors/some_id")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestConnectorIntegration:
    """Integration tests for connector management flow."""

    def test_complete_connector_lifecycle(self, client_with_auth):
        """Test complete connector lifecycle: register, list, test, update, delete."""
        # 1. Register
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Lifecycle Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "test_db",
                "username": "test_user",
                "password": "test_password",
            },
        }
        register_response = client_with_auth.post(
            "/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers
        )
        assert register_response.status_code == status.HTTP_200_OK
        connector_id = register_response.json()["data"]["connector_id"]

        # 2. List
        list_response = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)
        assert list_response.status_code == status.HTTP_200_OK
        assert list_response.json()["data"]["total"] == 1

        # 3. Test
        test_response = client_with_auth.post(
            f"/v1/connectors/{connector_id}/test", headers=client_with_auth.auth_headers
        )
        assert test_response.status_code == status.HTTP_200_OK

        # 4. Update
        update_response = client_with_auth.patch(
            f"/v1/connectors/{connector_id}",
            json={"config": {"port": 5433}},
            headers=client_with_auth.auth_headers,
        )
        assert update_response.status_code == status.HTTP_200_OK

        # 5. Delete
        delete_response = client_with_auth.delete(
            f"/v1/connectors/{connector_id}", headers=client_with_auth.auth_headers
        )
        assert delete_response.status_code == status.HTTP_200_OK

        # 6. Verify deleted
        list_response = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)
        assert list_response.json()["data"]["total"] == 0


class TestValidationHelpers:
    """Test validation helper functions directly."""

    def test_validate_rest_config_success(self):
        """Test valid REST config passes validation."""
        config = {"connector_name": "My API", "base_url": "https://api.example.com", "auth_type": "bearer"}
        # Should not raise
        connector_routes._validate_rest_config(config)

    def test_validate_rest_config_missing_fields(self):
        """Test REST config with missing fields raises HTTPException."""
        config = {"connector_name": "My API"}
        with pytest.raises(Exception) as exc_info:
            connector_routes._validate_rest_config(config)
        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST

    def test_validate_rest_config_invalid_auth_type(self):
        """Test REST config with invalid auth type raises HTTPException."""
        config = {"connector_name": "My API", "base_url": "https://api.example.com", "auth_type": "kerberos"}
        with pytest.raises(Exception) as exc_info:
            connector_routes._validate_rest_config(config)
        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST

    def test_validate_sql_config_success(self):
        """Test valid SQL config passes validation."""
        config = {
            "connector_name": "DB",
            "database_type": "postgres",
            "host": "localhost",
            "port": 5432,
            "database": "db",
            "username": "user",
            "password": "pass",
        }
        # Should not raise
        connector_routes._validate_sql_config(config)


class TestConnectionStringGeneration:
    """Test SQL connection string generation for different database types."""

    def test_register_sqlite_connector(self, client_with_auth):
        """Test SQLite connector generates correct connection string path."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "SQLite DB",
                "database_type": "sqlite",
                "host": "localhost",
                "port": 0,
                "database": "/tmp/test.db",
                "username": "user",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["connector_id"].startswith("sql_sqlite_")

    def test_register_mysql_connector(self, client_with_auth):
        """Test MySQL connector registration."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "MySQL DB",
                "database_type": "mysql",
                "host": "localhost",
                "port": 3306,
                "database": "mydb",
                "username": "user",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["connector_id"].startswith("sql_mysql_")

    def test_register_mssql_connector(self, client_with_auth):
        """Test MSSQL connector registration (generic connection string)."""
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "MSSQL DB",
                "database_type": "mssql",
                "host": "localhost",
                "port": 1433,
                "database": "mydb",
                "username": "sa",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["connector_id"].startswith("sql_mssql_")


class TestToolBusIntegration:
    """Test connector registration with tool bus."""

    def test_register_with_tool_bus_success(self, client_with_auth):
        """Test that tool bus registration is attempted when tool_bus is available."""
        mock_tool_bus = MagicMock()
        mock_result = MagicMock()
        mock_result.success = True
        mock_tool_bus.execute_tool = AsyncMock(return_value=mock_result)
        client_with_auth.app.state.tool_bus = mock_tool_bus

        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Bus Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        assert response.status_code == status.HTTP_200_OK
        mock_tool_bus.execute_tool.assert_called_once()

    def test_register_with_tool_bus_failure(self, client_with_auth):
        """The adapter's refusal is the answer."""
        mock_tool_bus = MagicMock()
        mock_result = MagicMock()
        mock_result.success = False
        mock_result.error = "Connection refused"
        mock_tool_bus.execute_tool = AsyncMock(return_value=mock_result)
        client_with_auth.app.state.tool_bus = mock_tool_bus

        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Fail Bus DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        # A connector the adapter did not take is not registered (CIRISAgent#1222).
        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert "Connection refused" in response.json()["detail"]
        assert _listed(client_with_auth) == []

    def test_register_with_tool_bus_exception(self, client_with_auth):
        """A hand-over that raised is a refusal too, without the error's text."""
        mock_tool_bus = MagicMock()
        mock_tool_bus.execute_tool = AsyncMock(side_effect=RuntimeError("Bus unavailable"))
        client_with_auth.app.state.tool_bus = mock_tool_bus

        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Exception Bus DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        response = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        # Nor is one that could not be handed over at all.
        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert "Bus unavailable" not in response.text
        assert _listed(client_with_auth) == []


class TestTestConnectorTypes:
    """Test connector testing for different connector types."""

    def test_test_connector_updates_status(self, client_with_auth):
        """Test that testing a connector updates its status fields."""
        # Register
        request_data = {
            "connector_type": "sql",
            "config": {
                "connector_name": "Status Test DB",
                "database_type": "postgres",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "user",
                "password": "pass",
            },
        }
        reg = client_with_auth.post("/v1/connectors/sql", json=request_data, headers=client_with_auth.auth_headers)
        connector_id = reg.json()["data"]["connector_id"]

        # Test it
        test_resp = client_with_auth.post(f"/v1/connectors/{connector_id}/test", headers=client_with_auth.auth_headers)
        assert test_resp.status_code == status.HTTP_200_OK
        data = test_resp.json()["data"]
        assert data["success"] is True
        assert data["tested_at"] is not None
        assert data["latency_ms"] >= 0

        # Verify status was updated in registry
        list_resp = client_with_auth.get("/v1/connectors", headers=client_with_auth.auth_headers)
        connector = list_resp.json()["data"]["connectors"][0]
        assert connector["last_tested"] is not None
        assert connector["last_test_result"] == "success"

    def test_test_connector_requires_admin(self, client_with_auth):
        """Test that testing requires admin auth."""
        response = client_with_auth.post("/v1/connectors/some_id/test")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_update_connector_requires_admin(self, client_with_auth):
        """Test that updating requires admin auth."""
        response = client_with_auth.patch("/v1/connectors/some_id", json={"enabled": False})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestHelperFunctions:
    """Test internal helper functions."""

    @pytest.mark.asyncio
    async def test_test_sql_connector_no_tool_bus(self):
        """Test SQL connector test when tool bus is not available."""
        performed, success, message = await connector_routes._test_sql_connector("test_id", None)
        assert performed is False and success is False  # a test that could not run is not a success
        assert "could not run" in message.lower()

    @pytest.mark.asyncio
    async def test_test_sql_connector_with_tool_bus_success(self):
        """Test SQL connector test with successful tool bus query."""
        mock_bus = MagicMock()
        mock_result = MagicMock()
        mock_result.success = True
        mock_bus.execute_tool = AsyncMock(return_value=mock_result)

        performed, success, message = await connector_routes._test_sql_connector("test_id", mock_bus)
        assert performed is True and success is True
        assert "successful" in message.lower()

    @pytest.mark.asyncio
    async def test_test_sql_connector_with_tool_bus_failure(self):
        """Test SQL connector test with failed tool bus query."""
        mock_bus = MagicMock()
        mock_result = MagicMock()
        mock_result.success = False
        mock_result.error = "Connection refused"
        mock_bus.execute_tool = AsyncMock(return_value=mock_result)

        performed, success, message = await connector_routes._test_sql_connector("test_id", mock_bus)
        assert performed is True and success is False

    @pytest.mark.asyncio
    async def test_test_sql_connector_with_tool_bus_exception(self):
        """Test SQL connector test with tool bus exception."""
        mock_bus = MagicMock()
        mock_bus.execute_tool = AsyncMock(side_effect=RuntimeError("Error"))

        performed, success, message = await connector_routes._test_sql_connector("test_id", mock_bus)
        assert performed is True and success is False
        assert "error" in message.lower()

    def test_test_rest_connector(self):
        """Test REST connector test (simulated)."""
        performed, success, message = connector_routes._test_rest_connector()
        assert performed is False and success is False  # nothing is tried for a REST connector
        assert "rest" in message.lower()


class TestWhatHappenedIsWhatIsSaid:
    """CIRISAgent#1222: a connector was answered as registered, healthy, switched off or deleted whatever the adapter
    had done with it."""

    def test_without_the_adapters_tools_nothing_is_registered(self, client_with_auth):
        client_with_auth.app.state.tool_bus = None
        answer = client_with_auth.post("/v1/connectors/sql", json=_sql_request(), headers=client_with_auth.auth_headers)
        assert answer.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _listed(client_with_auth) == []

    def test_a_refusal_is_shown_without_the_password(self, client_with_auth):
        said = "could not connect to postgresql://user:p%40ss%2Fword@localhost:5432/db (tried p@ss/word)"
        client_with_auth.app.state.tool_bus = _a_tool_bus(success=False, error=said)
        answer = client_with_auth.post(
            "/v1/connectors/sql", json=_sql_request(password="p@ss/word"), headers=client_with_auth.auth_headers
        )
        assert answer.status_code == status.HTTP_502_BAD_GATEWAY
        detail = answer.json()["detail"]
        assert "could not connect to postgresql://user:***@localhost:5432/db (tried ***)" in detail
        assert "p@ss" not in detail and "p%40ss" not in detail

    def test_the_name_and_the_password_are_quoted_in_the_address(self, client_with_auth):
        _register(client_with_auth, username="a@b", password="p@ss/word")
        handed = client_with_auth.app.state.tool_bus.execute_tool.call_args.args[1]
        assert handed["connection_string"] == "postgresql://a%40b:p%40ss%2Fword@localhost:5432/db"
        assert handed["dialect"] == "postgres"

    def test_a_field_of_the_wrong_kind_is_a_400(self, client_with_auth):
        answer = client_with_auth.post(
            "/v1/connectors/sql", json=_sql_request(port="not a number"), headers=client_with_auth.auth_headers
        )
        assert answer.status_code == status.HTTP_400_BAD_REQUEST
        assert "port" in answer.json()["detail"]
        client_with_auth.app.state.tool_bus.execute_tool.assert_not_called()

    def test_a_test_that_could_not_run_is_not_stored_as_healthy(self, client_with_auth):
        connector_id = _register(client_with_auth)
        client_with_auth.app.state.tool_bus = None
        answer = client_with_auth.post(f"/v1/connectors/{connector_id}/test", headers=client_with_auth.auth_headers)
        assert answer.status_code == status.HTTP_200_OK
        assert answer.json()["success"] is False
        data = answer.json()["data"]
        assert data["performed"] is False and data["success"] is False
        (connector,) = _listed(client_with_auth)
        assert connector["status"] == "registered"
        assert connector["last_tested"] is None and connector["last_test_result"] is None

    def test_a_test_that_ran_and_failed_is_stored_as_unhealthy(self, client_with_auth):
        connector_id = _register(client_with_auth)
        client_with_auth.app.state.tool_bus = _a_tool_bus(success=False, error="no route to host")
        answer = client_with_auth.post(f"/v1/connectors/{connector_id}/test", headers=client_with_auth.auth_headers)
        data = answer.json()["data"]
        assert data["performed"] is True and data["success"] is False and data["message"] == "no route to host"
        (connector,) = _listed(client_with_auth)
        assert connector["status"] == "unhealthy" and connector["last_test_result"] == "failure"

    def test_a_rest_connector_has_no_test_and_says_so(self, client_with_auth):
        connector_routes._connector_registry["rest_1"] = {
            "connector_id": "rest_1",
            "connector_type": "rest",
            "connector_name": "An API",
            "config": {},
            "status": "registered",
            "registered_at": "2027-01-01T00:00:00+00:00",
            "enabled": True,
        }
        answer = client_with_auth.post("/v1/connectors/rest_1/test", headers=client_with_auth.auth_headers)
        data = answer.json()["data"]
        assert data["performed"] is False and data["success"] is False
        assert connector_routes._connector_registry["rest_1"]["status"] == "registered"

    def test_a_deleted_connector_has_its_connection_closed(self, client_with_auth):
        connector_id = _register(client_with_auth)
        service = _AService(holds=connector_id)
        connector_routes.bind_service(service)
        answer = client_with_auth.delete(f"/v1/connectors/{connector_id}", headers=client_with_auth.auth_headers)
        assert answer.status_code == status.HTTP_200_OK
        assert answer.json()["data"]["connection_closed"] is True
        assert service.forgotten == [connector_id] and service.holds is None

    def test_a_delete_says_when_there_was_no_connection_to_close(self, client_with_auth):
        connector_id = _register(client_with_auth)
        answer = client_with_auth.delete(f"/v1/connectors/{connector_id}", headers=client_with_auth.auth_headers)
        assert answer.json()["data"]["connection_closed"] is False  # no adapter is bound in this test
        connector_id = _register(client_with_auth)
        connector_routes.bind_service(_AService(holds="another"))
        answer = client_with_auth.delete(f"/v1/connectors/{connector_id}", headers=client_with_auth.auth_headers)
        assert answer.json()["data"]["connection_closed"] is False

    def test_switching_off_closes_the_connection_and_switching_on_hands_it_over_again(self, client_with_auth):
        connector_id = _register(client_with_auth)
        service = _AService(holds=connector_id)
        connector_routes.bind_service(service)
        bus = client_with_auth.app.state.tool_bus
        assert bus.execute_tool.call_count == 1

        off = client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"enabled": False}, headers=client_with_auth.auth_headers
        )
        assert off.json()["data"]["status"] == "disabled"
        assert service.forgotten == [connector_id] and bus.execute_tool.call_count == 1

        on = client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"enabled": True}, headers=client_with_auth.auth_headers
        )
        assert on.json()["data"]["status"] == "registered"
        assert bus.execute_tool.call_count == 2
        assert bus.execute_tool.call_args.args[0] == "initialize_sql_connector"
        assert bus.execute_tool.call_args.args[1]["connector_id"] == connector_id

    def test_a_changed_address_is_connected_to(self, client_with_auth):
        connector_id = _register(client_with_auth)
        bus = client_with_auth.app.state.tool_bus
        changed = client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"config": {"host": "db2"}}, headers=client_with_auth.auth_headers
        )
        assert changed.status_code == status.HTTP_200_OK
        assert bus.execute_tool.call_args.args[1]["connection_string"] == "postgresql://user:pass@db2:5432/db"

    def test_a_change_the_database_refuses_leaves_the_connector_as_it_was(self, client_with_auth):
        connector_id = _register(client_with_auth)
        client_with_auth.app.state.tool_bus = _a_tool_bus(success=False, error="no such host")
        refused = client_with_auth.patch(
            f"/v1/connectors/{connector_id}",
            json={"config": {"host": "nowhere"}},
            headers=client_with_auth.auth_headers,
        )
        assert refused.status_code == status.HTTP_502_BAD_GATEWAY
        assert connector_routes._connector_registry[connector_id]["config"]["host"] == "localhost"

    def test_a_connector_that_is_off_takes_a_change_without_connecting(self, client_with_auth):
        connector_id = _register(client_with_auth)
        bus = client_with_auth.app.state.tool_bus
        client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"enabled": False}, headers=client_with_auth.auth_headers
        )
        client_with_auth.patch(
            f"/v1/connectors/{connector_id}", json={"config": {"host": "db3"}}, headers=client_with_auth.auth_headers
        )
        assert bus.execute_tool.call_count == 1
        assert connector_routes._connector_registry[connector_id]["config"]["host"] == "db3"
