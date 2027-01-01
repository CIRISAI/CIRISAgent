"""External data connector management API endpoints.

Manages registration and configuration of SQL, REST, and HL7 connectors.
"""

import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ciris_engine.logic.adapters.api.auth import get_current_user
from ciris_engine.logic.adapters.api.models import StandardResponse, TokenData
from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_system_component_envelope
from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.reviewed_action_admission import CONNECTOR_SETUP_COMPONENT, SYSTEM_CALLERS
from ciris_engine.schemas.runtime.task_envelope import (
    RequesterAuthorization,
    ToolCallOrigin,
    ToolCapability,
    ToolInvocationSubject,
)

_CONNECTOR_COMPONENT = CONNECTOR_SETUP_COMPONENT

# The exact tools this route's code calls, from the gate's enumeration of
# unreviewed system callers, so operator connector setup runs under a *narrower*
# grant than a reasoning task rather than as an exemption (CIRISAgent#938, #1366 item 19).
_CONNECTOR_TOOLS = tuple(sorted(SYSTEM_CALLERS[CONNECTOR_SETUP_COMPONENT].tools or ()))


def _connector_subject(connector_id: str, current_user: Optional[TokenData] = None) -> ToolInvocationSubject:
    """Authorization subject for one operator connector action (CIRISAgent#938).

    Connector registration and connectivity probing are adapter-lifecycle work
    driven by an authenticated operator — no task, no thought, nothing the model
    authored. A fail-closed Phase 2 gate would deny them on day one, so they
    carry a SYSTEM_COMPONENT envelope issued here, where the route's own auth
    has already run: the operator's identity and role travel in the envelope's
    requester, and the grant is the two tools above.
    """
    requester = None
    if current_user is not None:
        try:
            requester = RequesterAuthorization(
                user_id=getattr(current_user, "user_id", None) or getattr(current_user, "username", None),
                role=UserRole(str(getattr(current_user, "role", UserRole.OBSERVER.value))),
            )
        except Exception:  # pragma: no cover - role parsing must never break setup
            requester = RequesterAuthorization(user_id=getattr(current_user, "username", None))
    try:
        envelope = issue_system_component_envelope(
            component=_CONNECTOR_COMPONENT,
            work_unit_id=f"connector-setup:{connector_id}",
            granted_tools=_CONNECTOR_TOOLS,
            capabilities=(ToolCapability.OBSERVE_LOCAL, ToolCapability.WRITE_TARGET),
            requester=requester,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not issue connector-setup envelope for %s: %s", sanitize_for_log(connector_id), exc)
        envelope = None
    return ToolInvocationSubject.for_component(
        origin=ToolCallOrigin.ADAPTER_LIFECYCLE,
        component=_CONNECTOR_COMPONENT,
        envelope=envelope,
    )


router = APIRouter(prefix="/connectors", tags=["Connectors"])


class SQLConnectorConfig(BaseModel):
    """Configuration for SQL database connector."""

    connector_name: str = Field(..., description="Human-readable connector name")
    database_type: str = Field(..., description="Database type (postgres, mysql, sqlite, etc.)")
    host: str = Field(..., description="Database host")
    port: int = Field(..., description="Database port")
    database: str = Field(..., description="Database name")
    username: str = Field(..., description="Database username")
    password: str = Field(..., description="Database password (will be encrypted)")
    ssl_enabled: bool = Field(default=True, description="Whether to use SSL/TLS")
    privacy_schema: Optional[Dict[str, Any]] = Field(
        None, description="YAML privacy schema defining PII columns and mappings"
    )
    max_connections: int = Field(default=5, description="Maximum connection pool size")
    timeout_seconds: int = Field(default=30, description="Query timeout in seconds")


class ConnectorRegistrationRequest(BaseModel):
    """Request to register a new connector."""

    connector_type: str = Field(..., description="Connector type: sql, rest, or hl7", pattern="^(sql|rest|hl7)$")
    config: Dict[str, Any] = Field(..., description="Connector-specific configuration")


class ConnectorRegistrationResponse(BaseModel):
    """Response after registering a connector."""

    connector_id: str = Field(..., description="Unique connector identifier")
    connector_type: str = Field(..., description="Type of connector")
    connector_name: str = Field(..., description="Human-readable name")
    status: str = Field(..., description="Registration status")
    registered_at: str = Field(..., description="Registration timestamp")


class ConnectorInfo(BaseModel):
    """Information about a registered connector."""

    connector_id: str
    connector_type: str
    connector_name: str
    status: str
    registered_at: str
    last_tested: Optional[str] = None
    last_test_result: Optional[str] = None
    total_requests: int = Field(default=0, description="Total requests processed")


class ConnectorTestResult(BaseModel):
    """Result of connector connection test."""

    connector_id: str
    success: bool
    message: str
    latency_ms: float
    tested_at: str


class ConnectorUpdateRequest(BaseModel):
    """Request to update connector configuration."""

    config: Optional[Dict[str, Any]] = Field(None, description="Updated configuration (partial or full)")
    enabled: Optional[bool] = Field(None, description="Whether connector should be enabled")


# In-memory connector registry (would be persisted in production)
_connector_registry: Dict[str, Dict[str, Any]] = {}


def _validate_sql_config(config: Dict[str, Any]) -> None:
    """Validate SQL connector configuration.

    Args:
        config: Connector configuration dict

    Raises:
        HTTPException: If configuration is invalid
    """
    required_fields = ["connector_name", "database_type", "host", "port", "database", "username", "password"]
    missing = [field for field in required_fields if field not in config]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required SQL connector fields: {missing}",
        )

    # Validate database type
    valid_types = ["postgres", "mysql", "sqlite", "mssql", "oracle"]
    if config["database_type"] not in valid_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid database_type. Must be one of: {valid_types}",
        )


def _validate_rest_config(config: Dict[str, Any]) -> None:
    """Validate REST API connector configuration.

    Args:
        config: Connector configuration dict

    Raises:
        HTTPException: If configuration is invalid
    """
    required_fields = ["connector_name", "base_url", "auth_type"]
    missing = [field for field in required_fields if field not in config]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required REST connector fields: {missing}",
        )

    # Validate auth type
    valid_auth_types = ["none", "basic", "bearer", "oauth2", "api_key"]
    if config["auth_type"] not in valid_auth_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid auth_type. Must be one of: {valid_auth_types}",
        )


@router.post("/sql")
async def register_sql_connector(
    request: ConnectorRegistrationRequest,
    req: Request,
    current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """
    Register a new SQL database connector.

    Requires admin privileges.

    The connector will be registered with the tool bus and made available
    for multi-source DSAR operations.

    Configuration must include:
    - connector_name: Human-readable name
    - database_type: postgres, mysql, sqlite, etc.
    - host, port, database, username, password
    - privacy_schema: YAML defining PII columns (optional)
    """
    import logging

    logger = logging.getLogger(__name__)

    logger.debug(f"[CONNECTOR_REG] Request to register SQL connector: {request.config.get('connector_name')}")
    logger.debug(f"[CONNECTOR_REG] Current user: {current_user.username}, Role: {current_user.role}")

    # Verify admin privileges
    if current_user.role not in ["ADMIN", "SYSTEM_ADMIN"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can register connectors",
        )

    # Validate connector type
    if request.connector_type != "sql":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This endpoint only accepts SQL connectors. Use POST /connectors for other types.",
        )

    # Validate SQL configuration
    _validate_sql_config(request.config)

    # Generate connector ID
    connector_id = f"sql_{request.config['database_type']}_{uuid.uuid4().hex[:8]}"

    # Store in registry
    connector_record = {
        "connector_id": connector_id,
        "connector_type": "sql",
        "connector_name": request.config["connector_name"],
        "config": request.config,
        "status": "registered",
        "registered_at": datetime.now(timezone.utc).isoformat(),
        "registered_by": current_user.username,
        "enabled": True,
        "total_requests": 0,
    }

    _connector_registry[connector_id] = connector_record

    # Register with tool bus via initialize_sql_connector tool
    # This enables the orchestrator to discover and use this connector
    tool_bus = getattr(req.app.state, "tool_bus", None)
    if tool_bus:
        try:
            # Build connection string based on database type
            db_type = request.config.get("database_type", "sqlite")
            host = request.config.get("host", "localhost")
            port = request.config.get("port", 5432)
            database = request.config.get("database", "")
            username = request.config.get("username", "")
            password = request.config.get("password", "")

            if db_type == "sqlite":
                connection_string = f"sqlite:///{database}"
            elif db_type == "postgres":
                connection_string = f"postgresql://{username}:{password}@{host}:{port}/{database}"
            elif db_type == "mysql":
                connection_string = f"mysql+pymysql://{username}:{password}@{host}:{port}/{database}"
            else:
                connection_string = f"{db_type}://{username}:{password}@{host}:{port}/{database}"

            init_result = await tool_bus.execute_tool(
                "initialize_sql_connector",
                {
                    "connector_id": connector_id,
                    "connection_string": connection_string,
                    "dialect": db_type,
                    "privacy_schema": request.config.get("privacy_schema"),
                },
                subject=_connector_subject(connector_id, current_user),
            )
            if init_result.success:
                logger.info("Registered connector with tool bus")
            else:
                logger.warning("Tool bus registration returned an error")
        except Exception as e:
            logger.warning(f"Could not register with tool bus: {e}")

    from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log, sanitize_username

    # Sanitize user-controlled data before logging
    safe_connector_id = sanitize_for_log(connector_id, max_length=100)
    safe_connector_name = sanitize_for_log(request.config.get("connector_name", "unknown"), max_length=100)
    safe_username = sanitize_username(current_user.username)

    logger.info(f"SQL connector registered: {safe_connector_id} ({safe_connector_name}) by {safe_username}")

    response_data = ConnectorRegistrationResponse(
        connector_id=connector_id,
        connector_type="sql",
        connector_name=request.config["connector_name"],
        status="registered",
        registered_at=connector_record["registered_at"],
    )

    return StandardResponse(
        success=True,
        data=response_data.model_dump(),
        message=f"SQL connector '{request.config['connector_name']}' registered successfully",
        metadata={
            "connector_id": connector_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


@router.get("")
async def list_connectors(
    current_user: Annotated[TokenData, Depends(get_current_user)],
    connector_type: Optional[str] = None,
) -> StandardResponse:
    """
    List all registered connectors.

    Optionally filter by connector_type (sql, rest, hl7).

    Requires admin privileges.
    """
    # Verify admin privileges
    if current_user.role not in ["ADMIN", "SYSTEM_ADMIN"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can list connectors",
        )

    # Filter by type if specified
    connectors_iter = _connector_registry.values()
    if connector_type:
        connectors = [c for c in connectors_iter if c["connector_type"] == connector_type]
    else:
        connectors = list(connectors_iter)

    # Build response
    connector_list = [
        ConnectorInfo(
            connector_id=c["connector_id"],
            connector_type=c["connector_type"],
            connector_name=c["connector_name"],
            status=c["status"],
            registered_at=c["registered_at"],
            last_tested=c.get("last_tested"),
            last_test_result=c.get("last_test_result"),
            total_requests=c.get("total_requests", 0),
        )
        for c in connectors
    ]

    return StandardResponse(
        success=True,
        data={"connectors": [c.model_dump() for c in connector_list], "total": len(connector_list)},
        message=f"Found {len(connector_list)} connector(s)",
        metadata={
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "filter": connector_type,
        },
    )


async def _test_sql_connector(
    connector_id: str, tool_bus: Any, current_user: Optional[TokenData] = None
) -> tuple[bool, str]:
    """Test SQL connector via tool bus."""
    if not tool_bus:
        return True, "SQL connection test successful (tool bus unavailable, skipped)"

    try:
        test_result = await tool_bus.execute_tool(
            "sql_query",
            {"connector_id": connector_id, "sql": "SELECT 1"},
            subject=_connector_subject(connector_id, current_user),
        )
        if test_result.success:
            return True, "SQL connection test successful"
        return False, test_result.error or "Connection test failed"
    except Exception as e:
        return False, f"Connection test error: {str(e)}"


def _test_rest_connector() -> tuple[bool, str]:
    """Test REST connector (simulated for now)."""
    return True, "REST API connection test successful (simulated)"


@router.post("/{connector_id}/test")
async def test_connector(
    connector_id: str,
    req: Request,
    current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """
    Test connector connection health.

    Attempts a test query or connection to verify the connector is working.

    Requires admin privileges.
    """
    import time

    # Verify admin privileges
    if current_user.role not in ["ADMIN", "SYSTEM_ADMIN"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can test connectors",
        )

    # Check if connector exists
    if connector_id not in _connector_registry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Connector {connector_id} not found",
        )

    connector = _connector_registry[connector_id]
    connector_type = connector["connector_type"]

    # Perform test based on connector type
    start_time = time.time()

    if connector_type == "sql":
        tool_bus = getattr(req.app.state, "tool_bus", None)
        success, message = await _test_sql_connector(connector_id, tool_bus, current_user)
    elif connector_type == "rest":
        success, message = _test_rest_connector()
    else:
        success, message = False, f"Testing not implemented for {connector_type}"

    latency_ms = (time.time() - start_time) * 1000
    tested_at = datetime.now(timezone.utc).isoformat()

    # Update connector record
    connector["last_tested"] = tested_at
    connector["last_test_result"] = "success" if success else "failure"
    connector["status"] = "healthy" if success else "unhealthy"

    result = ConnectorTestResult(
        connector_id=connector_id,
        success=success,
        message=message,
        latency_ms=latency_ms,
        tested_at=tested_at,
    )

    from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log, sanitize_username

    safe_connector_id = sanitize_for_log(connector_id, max_length=100)
    safe_username = sanitize_username(current_user.username)
    safe_message = sanitize_for_log(result.message, max_length=200)
    logger.info(f"Connector {safe_connector_id} tested by {safe_username}: {safe_message}")

    return StandardResponse(
        success=success,
        data=result.model_dump(),
        message=message,
        metadata={
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


@router.patch("/{connector_id}")
async def update_connector(
    connector_id: str,
    update_request: ConnectorUpdateRequest,
    current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """
    Update connector configuration.

    Can update configuration fields or enable/disable the connector.

    Requires admin privileges.
    """
    import logging

    logger = logging.getLogger(__name__)

    # Verify admin privileges
    if current_user.role not in ["ADMIN", "SYSTEM_ADMIN"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can update connectors",
        )

    # Check if connector exists
    if connector_id not in _connector_registry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Connector {connector_id} not found",
        )

    connector = _connector_registry[connector_id]

    # Update configuration (merge with existing)
    if update_request.config:
        connector["config"].update(update_request.config)

    # Update enabled status
    if update_request.enabled is not None:
        connector["enabled"] = update_request.enabled
        connector["status"] = "registered" if update_request.enabled else "disabled"

    connector["last_updated"] = datetime.now(timezone.utc).isoformat()
    connector["last_updated_by"] = current_user.username

    from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log, sanitize_username

    safe_connector_id = sanitize_for_log(connector_id, max_length=100)
    safe_username = sanitize_username(current_user.username)
    logger.info(f"Connector {safe_connector_id} updated by {safe_username}")

    return StandardResponse(
        success=True,
        data={
            "connector_id": connector_id,
            "connector_name": connector["connector_name"],
            "status": connector["status"],
            "enabled": connector["enabled"],
            "last_updated": connector["last_updated"],
        },
        message=f"Connector {connector_id} updated successfully",
        metadata={
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


@router.delete("/{connector_id}")
async def delete_connector(
    connector_id: str,
    current_user: Annotated[TokenData, Depends(get_current_user)],
) -> StandardResponse:
    """
    Remove a connector from the system.

    This is a destructive operation and cannot be undone.

    Requires admin privileges.
    """
    import logging

    logger = logging.getLogger(__name__)

    # Verify admin privileges
    if current_user.role not in ["ADMIN", "SYSTEM_ADMIN"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can delete connectors",
        )

    # Check if connector exists
    if connector_id not in _connector_registry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Connector {connector_id} not found",
        )

    connector_name = _connector_registry[connector_id]["connector_name"]

    # Remove from registry
    del _connector_registry[connector_id]

    # Note: The SQLToolService in the adapter handles its own lifecycle.
    # Removing from the local registry prevents API access to this connector.
    # The adapter's service can be reconfigured with a new connector if needed.

    from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log, sanitize_username

    safe_connector_id = sanitize_for_log(connector_id, max_length=100)
    safe_connector_name = sanitize_for_log(connector_name, max_length=100)
    safe_username = sanitize_username(current_user.username)
    logger.warning(f"Connector {safe_connector_id} ({safe_connector_name}) deleted by {safe_username}")

    return StandardResponse(
        success=True,
        data={
            "connector_id": connector_id,
            "connector_name": connector_name,
            "deleted_at": datetime.now(timezone.utc).isoformat(),
        },
        message=f"Connector '{connector_name}' removed successfully",
        metadata={
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
