"""External data connector management API endpoints.

Manages registration and configuration of SQL, REST, and HL7 connectors.
"""

import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, NamedTuple, Optional, Protocol
from urllib.parse import quote_plus

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError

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
    performed: bool = Field(
        default=True,
        description="False when no test could run. Then `success` is false and says nothing about the connection.",
    )
    message: str
    latency_ms: float
    tested_at: str


class ConnectorUpdateRequest(BaseModel):
    """Request to update connector configuration."""

    config: Optional[Dict[str, Any]] = Field(None, description="Updated configuration (partial or full)")
    enabled: Optional[bool] = Field(None, description="Whether connector should be enabled")


# In-memory connector registry (would be persisted in production)
_connector_registry: Dict[str, Dict[str, Any]] = {}


class HoldsTheConnection(Protocol):
    """What these routes ask of the adapter's SQL service beyond its tools."""

    def forget_connector(self, connector_id: str) -> bool: ...


#: The adapter's own SQL service; the adapter sets it when it starts. Closing a connection is the adapter's own
#: lifecycle and not a tool: nothing that takes a connector away is offered to the model.
_sql_service: Optional[HoldsTheConnection] = None


def bind_service(service: Optional[HoldsTheConnection]) -> None:
    """The adapter says which service holds the connections these routes manage, and None when it stops."""
    global _sql_service
    _sql_service = service


def _close_the_connection(connector_id: str) -> bool:
    """Has the adapter close the connection to `connector_id`. False when it holds none to it."""
    return _sql_service.forget_connector(connector_id) if _sql_service is not None else False


class _Tried(NamedTuple):
    """What a connection test came to. A test that could not run is not a success and not a failure."""

    performed: bool
    success: bool
    message: str


def _typed(config: Dict[str, Any]) -> SQLConnectorConfig:
    try:
        return SQLConnectorConfig(**config)
    except ValidationError as e:
        fields = sorted({str(error["loc"][0]) for error in e.errors() if error.get("loc")})
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid SQL connector fields: {fields}",
        ) from e


def _connection_string(config: SQLConnectorConfig) -> str:
    """The address the adapter connects to. The name and the password are quoted: one with an `@` or a `/` in it
    would otherwise be read as part of the address."""
    if config.database_type == "sqlite":
        return f"sqlite:///{config.database}"
    scheme = {"postgres": "postgresql", "mysql": "mysql+pymysql"}.get(config.database_type, config.database_type)
    who = f"{quote_plus(config.username)}:{quote_plus(config.password)}"
    return f"{scheme}://{who}@{config.host}:{config.port}/{config.database}"


def _without_the_password(text: str, config: SQLConnectorConfig) -> str:
    """A reason the database or its driver gave, fit to be shown: some of them repeat the address they were given."""
    for secret in {config.password, quote_plus(config.password)}:
        if secret:
            text = text.replace(secret, "***")
    return text


async def _hand_to_the_adapter(
    req: Request, connector_id: str, config: SQLConnectorConfig, current_user: TokenData
) -> None:
    """Gives the SQL adapter the connection, and raises when it is not taken.

    A connector the adapter did not take is not registered: the answer used to be `registered` whatever happened here
    (CIRISAgent#1222).
    """
    tool_bus = getattr(req.app.state, "tool_bus", None)
    if not tool_bus:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The SQL adapter's tools are not available, so the connector was not taken.",
        )
    try:
        taken = await tool_bus.execute_tool(
            "initialize_sql_connector",
            {
                "connector_id": connector_id,
                "connection_string": _connection_string(config),
                "dialect": config.database_type,
                "privacy_schema": config.privacy_schema,
            },
            subject=_connector_subject(connector_id, current_user),
        )
    except Exception as e:
        logger.warning("The connector could not be handed to the SQL adapter (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The connector could not be handed to the SQL adapter, so it was not taken.",
        ) from e
    if not taken.success:
        reason = _without_the_password(str(taken.error or "no reason was given"), config)
        logger.warning("The SQL adapter did not take the connector")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The database did not accept the connection, so the connector was not taken: {reason}",
        )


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
            detail="This endpoint only accepts SQL connectors.",
        )

    # Validate SQL configuration
    _validate_sql_config(request.config)
    config = _typed(request.config)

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

    # The adapter gets the connection first. Only a connector it took is kept and answered as registered.
    await _hand_to_the_adapter(req, connector_id, config, current_user)
    _connector_registry[connector_id] = connector_record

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


async def _test_sql_connector(connector_id: str, tool_bus: Any, current_user: Optional[TokenData] = None) -> _Tried:
    """Test SQL connector via tool bus."""
    if not tool_bus:
        return _Tried(False, False, "The test could not run: the SQL adapter's tools are not available.")

    try:
        test_result = await tool_bus.execute_tool(
            "sql_query",
            {"connector_id": connector_id, "sql": "SELECT 1"},
            subject=_connector_subject(connector_id, current_user),
        )
        if test_result.success:
            return _Tried(True, True, "SQL connection test successful")
        return _Tried(True, False, test_result.error or "Connection test failed")
    except Exception as e:
        return _Tried(True, False, f"Connection test error: {str(e)}")


def _test_rest_connector() -> _Tried:
    """There is no test for a REST connector. It used to answer success without trying anything."""
    return _Tried(False, False, "The test could not run: there is no test for a REST connector yet.")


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
        tried = await _test_sql_connector(connector_id, tool_bus, current_user)
    elif connector_type == "rest":
        tried = _test_rest_connector()
    else:
        tried = _Tried(False, False, f"The test could not run: there is no test for a {connector_type} connector.")
    performed, success, message = tried

    latency_ms = (time.time() - start_time) * 1000
    tested_at = datetime.now(timezone.utc).isoformat()

    # Only a test that ran says something about the connector. One that could not run leaves the record as it was:
    # it used to be stored as `healthy` (CIRISAgent#1222).
    if performed:
        connector["last_tested"] = tested_at
        connector["last_test_result"] = "success" if success else "failure"
        connector["status"] = "healthy" if success else "unhealthy"

    result = ConnectorTestResult(
        connector_id=connector_id,
        success=success,
        performed=performed,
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
    req: Request,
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

    # What is asked for reaches the adapter before the record says so: a changed address is connected to, a switched-on
    # connector is handed over again, and a switched-off one has its connection closed. Neither the changed fields nor
    # the switch had any effect on the tools before (CIRISAgent#1222).
    merged = {**connector["config"], **(update_request.config or {})}
    enabled = connector["enabled"] if update_request.enabled is None else update_request.enabled
    if connector["connector_type"] == "sql":
        if enabled and (update_request.config or not connector["enabled"]):
            await _hand_to_the_adapter(req, connector_id, _typed(merged), current_user)
        elif not enabled and connector["enabled"]:
            _close_the_connection(connector_id)

    connector["config"] = merged
    if update_request.enabled is not None:
        connector["enabled"] = enabled
        connector["status"] = "registered" if enabled else "disabled"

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

    # Remove from registry, and have the adapter close the connection: it used to keep it, and the tools with it,
    # until the next start (CIRISAgent#1222).
    del _connector_registry[connector_id]
    connection_closed = _close_the_connection(connector_id)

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
            "connection_closed": connection_closed,
            "deleted_at": datetime.now(timezone.utc).isoformat(),
        },
        message=f"Connector '{connector_name}' removed successfully",
        metadata={
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
