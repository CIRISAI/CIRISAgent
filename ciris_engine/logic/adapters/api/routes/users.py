"""User management API routes."""

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Dict, Generic, List, Optional, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.logic.utils.node_ownership import read_owner_record
from ciris_engine.schemas.api.auth import AuthContext, PermissionRequestResponse, PermissionRequestUser, UserRole
from ciris_engine.schemas.runtime.api import APIRole
from ciris_engine.schemas.runtime.node_ownership import NodeOwnerRecord
from ciris_engine.schemas.services.authority_core import OAuthIdentityLink, WARole
from ciris_engine.schemas.types import JSONDict

from ..dependencies.auth import check_permissions, get_auth_context, get_auth_service
from ..forwarded import BY_THE_NODE, from_whom
from ..services.auth_service import (
    PERMISSION_MANAGE_USER_PERMISSIONS,
    PERMISSION_USERS_DELETE,
    PERMISSION_USERS_READ,
    PERMISSION_USERS_WRITE,
    APIAuthService,
    User,
)
from ..sign_ins import end_sign_ins
from ._common import (
    RESPONSES_400_404_500,
    RESPONSES_403,
    RESPONSES_404_500,
    RESPONSES_404_500_503,
    RESPONSES_500,
    RESPONSES_500_503,
    AuthDep,
    AuthServiceDep,
)

# Annotated type aliases for permission-checked dependencies (S8410 fix)
CheckUsersReadDep = Annotated[None, Depends(check_permissions([PERMISSION_USERS_READ]))]
CheckUsersWriteDep = Annotated[None, Depends(check_permissions([PERMISSION_USERS_WRITE]))]
CheckUsersDeleteDep = Annotated[None, Depends(check_permissions([PERMISSION_USERS_DELETE]))]
CheckManagePermsDep = Annotated[None, Depends(check_permissions([PERMISSION_MANAGE_USER_PERMISSIONS]))]

# Error message constants
ERROR_USER_NOT_FOUND = "User not found"
ERROR_USERNAME_EXISTS = "Username already exists"
ERROR_CREATE_USER_FAILED = "Failed to create user"
ERROR_CHANGE_PASSWORD_FAILED = "Failed to change password. Check current password."
ERROR_CANNOT_DEMOTE_SELF = "Cannot demote your own role"
ERROR_CANNOT_DEACTIVATE_SELF = "Cannot deactivate your own account"
ERROR_OWNER_RECORD_UNREADABLE = "The node owner's record could not be read"

router = APIRouter(prefix="/users", tags=["users"])

logger = logging.getLogger(__name__)


def _sanitize_for_log(value: Any, max_length: int = 64) -> str:
    """Sanitize user-controlled data for safe logging."""
    if value is None:
        return "<none>"
    val_str = str(value)
    sanitized = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", val_str)
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "..."
    return sanitized


# Generic models
T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated response."""

    items: List[T]
    total: int
    page: int
    page_size: int
    pages: int


# Request/Response models
class UserSummary(BaseModel):
    """Summary information about a user."""

    user_id: str
    username: str
    auth_type: str = Field(description="password, oauth, api_key")
    api_role: APIRole
    wa_role: Optional[WARole] = None
    wa_id: Optional[str] = None
    oauth_provider: Optional[str] = None
    oauth_email: Optional[str] = None
    oauth_name: Optional[str] = None  # Full name from OAuth provider
    oauth_picture: Optional[str] = None  # Profile picture URL
    permission_requested_at: Optional[datetime] = None  # Permission request timestamp
    created_at: datetime
    last_login: Optional[datetime] = None
    is_active: bool = True
    linked_oauth_accounts: List["LinkedOAuthAccount"] = Field(default_factory=list)


class UserDetail(UserSummary):
    """Detailed user information."""

    permissions: List[str]
    custom_permissions: Optional[List[str]] = None
    oauth_external_id: Optional[str] = None
    wa_parent_id: Optional[str] = None
    wa_auto_minted: bool = False
    api_keys_count: int = 0


class LinkedOAuthAccount(BaseModel):
    """Linked OAuth identity summary."""

    provider: str
    external_id: str
    account_name: Optional[str] = None
    linked_at: Optional[datetime] = None
    is_primary: bool = False
    metadata: Dict[str, str] = Field(default_factory=dict)


def _build_linked_accounts(user: Any) -> List[LinkedOAuthAccount]:
    accounts: List[LinkedOAuthAccount] = []
    seen = set()

    for link in getattr(user, "oauth_links", []) or []:
        key = (link.provider, link.external_id)
        seen.add(key)
        accounts.append(
            LinkedOAuthAccount(
                provider=link.provider,
                external_id=link.external_id,
                account_name=getattr(link, "account_name", None),
                linked_at=getattr(link, "linked_at", None),
                is_primary=getattr(link, "is_primary", False),
                metadata=getattr(link, "metadata", {}) or {},
            )
        )

    if user.oauth_provider and user.oauth_external_id:
        key = (user.oauth_provider, user.oauth_external_id)
        if key not in seen:
            accounts.append(
                LinkedOAuthAccount(
                    provider=user.oauth_provider,
                    external_id=user.oauth_external_id,
                    account_name=getattr(user, "oauth_name", None),
                    linked_at=None,
                    is_primary=True,
                    metadata={},
                )
            )

    primary_found = False
    for account in accounts:
        if account.is_primary and not primary_found:
            primary_found = True
        else:
            account.is_primary = account.is_primary and primary_found

    if accounts and not any(account.is_primary for account in accounts):
        accounts[0].is_primary = True

    return accounts


def _build_user_detail(user_id: str, user: Any, auth_service: APIAuthService) -> UserDetail:
    """Build UserDetail response from user object (DRY helper)."""
    # Use effective permissions which includes WA role inheritance
    # ROOT WA users get AUTHORITY permissions (including wa.resolve_deferral)
    permissions = auth_service.get_effective_permissions(user)
    api_keys = auth_service.list_user_api_keys(user_id)

    return UserDetail(
        user_id=user_id,
        username=user.name,
        auth_type=user.auth_type,
        api_role=user.api_role,
        wa_role=user.wa_role,
        wa_id=user.wa_id if user.wa_role else None,
        oauth_provider=user.oauth_provider,
        oauth_email=user.oauth_email,
        oauth_name=user.oauth_name,
        oauth_picture=user.oauth_picture,
        permission_requested_at=user.permission_requested_at,
        oauth_external_id=user.oauth_external_id,
        created_at=user.created_at,
        last_login=user.last_login,
        is_active=user.is_active,
        permissions=permissions,
        custom_permissions=user.custom_permissions,
        wa_parent_id=user.wa_parent_id,
        wa_auto_minted=user.wa_auto_minted,
        api_keys_count=len(api_keys),
        linked_oauth_accounts=_build_linked_accounts(user),
    )


async def _read_owner_record_or_503() -> Optional[NodeOwnerRecord]:
    """The node-claimed owner's record, or None (nobody owns this node, or it has no row for them).

    A raise means the record could NOT be read. That is not "no such user", so it
    answers 503, never 404.
    """
    try:
        return await read_owner_record()
    except Exception as exc:  # noqa: BLE001 - an unreadable record is not an absent one
        logger.error("users: the node owner's record could not be read: %s: %s", type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail=ERROR_OWNER_RECORD_UNREADABLE) from None


def _is_owner_id(user_id: str, record: NodeOwnerRecord) -> bool:
    """The owner is named by its wa_id (a substrate session's user_id) or, when bound, its fedID."""
    from ciris_engine.logic.utils.node_ownership import names_owner

    return names_owner(user_id, None, record)


def _owner_as_user(record: NodeOwnerRecord, auth_service: APIAuthService) -> User:
    """The owner record as a `User`, from the record's fields only.

    `auth_type` follows the brain's own convention for a WaCert row
    (APIAuthService: "password" when the cert has a password hash, else
    "certificate"), with "oauth" for an OAuth owner. The record states all three
    facts (CIRISServer#815), so nothing is guessed.
    """
    if record.oauth_provider:
        auth_type = "oauth"
    elif record.has_password:
        auth_type = "password"
    else:
        auth_type = "certificate"
    return User(
        wa_id=record.wa_id,
        name=record.name,
        auth_type=auth_type,
        api_role=auth_service.wa_role_to_api_role(record.role),
        wa_role=record.role,
        oauth_provider=record.oauth_provider,
        created_at=record.created_at,
    )


def _owner_in_table(record: NodeOwnerRecord, auth_service: APIAuthService) -> bool:
    """Whether the brain's user table already holds the owner (then the table answers)."""
    if auth_service.get_user(record.wa_id) is not None:
        return True
    return record.owner_key_id is not None and auth_service.get_user(record.owner_key_id) is not None


def _owner_detail(user_id: str, record: NodeOwnerRecord, owner: User, auth_service: APIAuthService) -> UserDetail:
    """UserDetail for the node-claimed owner. Fields the record does not carry keep their schema defaults."""
    return UserDetail(
        user_id=user_id,
        username=owner.name,
        auth_type=owner.auth_type,
        api_role=owner.api_role,
        wa_role=owner.wa_role,
        wa_id=owner.wa_id,
        oauth_provider=owner.oauth_provider,
        created_at=record.created_at,
        permissions=auth_service.get_effective_permissions(owner),
    )


class UpdateUserRequest(BaseModel):
    """Request to update user information."""

    api_role: Optional[APIRole] = None
    is_active: Optional[bool] = None


class ChangePasswordRequest(BaseModel):
    """Request to change user password."""

    current_password: str
    new_password: str


class PasswordChanged(BaseModel):
    """The new password holds. Whether the account's other sign-ins have ended is said apart."""

    message: str
    others_ended: bool = Field(description="Every other sign-in of the account has ended")


class LinkOAuthAccountRequest(BaseModel):
    """Request payload to link an OAuth account to a user."""

    provider: str = Field(..., description="OAuth provider identifier")
    external_id: str = Field(..., description="Provider-scoped user identifier")
    account_name: Optional[str] = Field(None, description="Display name provided by the provider")
    metadata: Dict[str, str] = Field(default_factory=dict, description="Additional metadata from the provider")
    primary: bool = Field(False, description="Promote this identity to the primary mapping")


class CreateUserRequest(BaseModel):
    """Request to create a new user."""

    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8)
    api_role: APIRole = APIRole.OBSERVER


class UpdatePermissionsRequest(BaseModel):
    """Request to update user's custom permissions."""

    model_config = ConfigDict(json_schema_extra={"example": {"permissions": ["send_messages", "custom_permission_1"]}})

    permissions: List[str] = Field(description="List of permission strings to grant")


class DeactivateUserResponse(BaseModel):
    """Response for user deactivation."""

    message: str = Field(..., description="Success message")


class APIKeyInfo(BaseModel):
    """Information about an API key (masked for security)."""

    key_id: str = Field(..., description="Unique key identifier")
    masked_key: str = Field(..., description="Masked version of the key (e.g., 'ciris_****')")
    created_at: datetime = Field(..., description="When the key was created")
    last_used: Optional[datetime] = Field(None, description="When the key was last used")
    is_active: bool = Field(..., description="Whether the key is currently active")
    name: Optional[str] = Field(None, description="Optional name for the key")


class UserSettingsResponse(BaseModel):
    """User's personal settings (user-modifiable preferences)."""

    user_preferred_name: Optional[str] = Field(None, description="User's preferred display name")
    preferred_language: Optional[str] = Field(None, description="ISO 639-1 language code (e.g., 'en', 'am', 'es')")
    location: Optional[str] = Field(None, description="User's location preference")
    interaction_preferences: Optional[str] = Field(None, description="User's custom interaction preferences")
    marketing_opt_in: bool = Field(False, description="User consent for marketing communications")
    marketing_opt_in_source: Optional[str] = Field(None, description="Source of marketing consent (read-only)")


class UpdateUserSettingsRequest(BaseModel):
    """Request to update user's personal settings."""

    user_preferred_name: Optional[str] = Field(None, description="User's preferred display name")
    preferred_language: Optional[str] = Field(None, description="ISO 639-1 language code (e.g., 'en', 'am', 'es')")
    location: Optional[str] = Field(None, description="User's location preference")
    interaction_preferences: Optional[str] = Field(None, description="User's custom interaction preferences")
    marketing_opt_in: Optional[bool] = Field(None, description="User consent for marketing communications")


@router.get("", responses=RESPONSES_500_503)
async def list_users(
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckUsersReadDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = None,
    auth_type: Optional[str] = None,
    api_role: Optional[APIRole] = None,
    wa_role: Optional[WARole] = None,
    is_active: Optional[bool] = None,
) -> PaginatedResponse[UserSummary]:
    """
    List all users with optional filtering.

    Requires: users.read permission (ADMIN or higher)

    A row says who the account is on this node and what it may do. Its e-mail address, its picture and the sign-ins
    linked to it are in ``GET /users/{user_id}``, one account at a time, and not in a list that pages through everybody
    (CC 2.1, #1202).
    """
    # Get all WA certificates from the auth service
    users = await auth_service.list_users(
        search=search, auth_type=auth_type, api_role=api_role, wa_role=wa_role, is_active=is_active
    )

    # The node-claimed owner is the one user (#1287), and the table holds no row for
    # a node identity. List them from the node's record when the table does not.
    record = await _read_owner_record_or_503()
    if record is not None and not _owner_in_table(record, auth_service):
        owner = _owner_as_user(record, auth_service)
        if auth_service.user_matches_filters(
            owner, search=search, auth_type=auth_type, api_role=api_role, wa_role=wa_role, is_active=is_active
        ):
            users = auth_service.sort_users([*users, (record.wa_id, owner)])

    # Paginate results
    total = len(users)
    start = (page - 1) * page_size
    end = start + page_size

    # Convert to UserSummary objects
    items = []
    for user_id, user in users[start:end]:
        items.append(
            UserSummary(
                user_id=user_id,  # Use the actual user_id key, not wa_id
                username=user.name,
                auth_type=user.auth_type,
                api_role=user.api_role,
                wa_role=user.wa_role,
                wa_id=user.wa_id if user.wa_role else None,
                oauth_provider=user.oauth_provider,
                permission_requested_at=user.permission_requested_at,
                created_at=user.created_at,
                last_login=user.last_login,
                is_active=user.is_active,
            )
        )

    return PaginatedResponse(
        items=items, total=total, page=page, page_size=page_size, pages=(total + page_size - 1) // page_size
    )


@router.post("", responses=RESPONSES_400_404_500)
async def create_user(
    request: CreateUserRequest,
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckUsersWriteDep,
) -> UserDetail:
    """
    Create a new user account.

    Requires: users.write permission (SYSTEM_ADMIN only)
    """
    # Check if username already exists
    existing = auth_service.get_user_by_username(request.username)
    if existing:
        raise HTTPException(status_code=400, detail=ERROR_USERNAME_EXISTS)

    # Create the user
    user = await auth_service.create_user(
        username=request.username, password=request.password, api_role=request.api_role
    )

    if not user:
        raise HTTPException(status_code=500, detail=ERROR_CREATE_USER_FAILED)

    # Return the created user details
    return await get_user(user.wa_id, auth, auth_service, None)


@router.post("/request-permissions", responses=RESPONSES_404_500)
async def request_permissions(auth: AuthDep, auth_service: AuthServiceDep) -> PermissionRequestResponse:
    """
    Request communication permissions for the current user.

    Requires: Must be authenticated (any role)
    """
    from ciris_engine.schemas.api.auth import Permission, PermissionRequestResponse

    # Check if user already has SEND_MESSAGES permission
    if auth.has_permission(Permission.SEND_MESSAGES):
        return PermissionRequestResponse(
            success=True, status="already_granted", message="You already have communication permissions."
        )

    # Get the current user
    user = auth_service.get_user(auth.user_id)
    if not user:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)

    # Check if request already pending
    if user.permission_requested_at:
        return PermissionRequestResponse(
            success=True,
            status="already_requested",
            message="Your permission request is pending review.",
            requested_at=user.permission_requested_at,
        )

    # Set permission request timestamp
    user.permission_requested_at = datetime.now()
    # Store the updated user
    auth_service._users[user.wa_id] = user

    logger.info(f"Permission request submitted by user ID: {user.wa_id}")

    return PermissionRequestResponse(
        success=True,
        status="request_submitted",
        message="Your request has been submitted for review.",
        requested_at=user.permission_requested_at,
    )


@router.get("/permission-requests", responses={**RESPONSES_403, **RESPONSES_500})
async def get_permission_requests(
    auth: AuthDep,
    auth_service: AuthServiceDep,
    include_granted: bool = Query(False, description="Include users who already have permissions"),
) -> List[PermissionRequestUser]:
    """
    Get list of users who have requested permissions.

    Requires: ADMIN role or higher
    """
    from ciris_engine.schemas.api.auth import Permission, PermissionRequestUser

    logger.info(f"Permission requests called by {auth.user_id} with role {auth.role}")

    # Check permissions - require ADMIN or higher
    if auth.role not in [UserRole.ADMIN, UserRole.AUTHORITY, UserRole.SYSTEM_ADMIN]:
        logger.error(f"Insufficient permissions for user {auth.user_id} with role {auth.role}")
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    permission_requests = []

    # Check all users for permission requests
    logger.info(f"Checking {len(auth_service._users)} users in _users dict")
    for user_id, user in auth_service._users.items():
        # Skip users without permission requests
        if not user.permission_requested_at:
            continue

        # Check if user has SEND_MESSAGES permission
        has_send_messages = Permission.SEND_MESSAGES.value in (user.custom_permissions or [])

        # Skip users who already have permissions unless include_granted is True
        if has_send_messages and not include_granted:
            continue

        # Add to results
        permission_requests.append(
            PermissionRequestUser(
                id=user.wa_id,
                email=user.oauth_email,
                oauth_name=user.oauth_name,
                oauth_picture=user.oauth_picture,
                role=UserRole.OBSERVER,  # OAuth users are always OBSERVER initially
                permission_requested_at=user.permission_requested_at,
                has_send_messages=has_send_messages,
            )
        )

    # Sort by request date (newest first)
    permission_requests.sort(key=lambda x: x.permission_requested_at, reverse=True)

    return permission_requests


@router.get("/me/settings", responses=RESPONSES_500_503)
async def get_my_settings(
    request: Request,
    auth: AuthDep,
) -> UserSettingsResponse:
    """
    Get the current user's personal settings.

    Requires: Must be authenticated (any role)
    """
    from ciris_engine.schemas.services.graph_core import GraphScope, NodeType
    from ciris_engine.schemas.services.operations import MemoryQuery

    # Get the memory service from app state
    memory_service = getattr(request.app.state, "memory_service", None)
    if not memory_service:
        raise HTTPException(status_code=503, detail="Memory service not available")

    try:
        # Query the user node from the graph
        user_query = MemoryQuery(
            node_id=f"user/{auth.user_id}",
            scope=GraphScope.LOCAL,
            type=NodeType.USER,
            include_edges=False,
            depth=1,
        )
        user_results = await memory_service.recall(user_query)

        if not user_results:
            # User node doesn't exist yet - return defaults
            return UserSettingsResponse()

        user_node = user_results[0]
        attrs = user_node.attributes if isinstance(user_node.attributes, dict) else {}

        # Extract user settings from node attributes
        return UserSettingsResponse(
            user_preferred_name=attrs.get("user_preferred_name"),
            preferred_language=attrs.get("preferred_language"),
            location=attrs.get("location"),
            interaction_preferences=attrs.get("interaction_preferences"),
            marketing_opt_in=attrs.get("marketing_opt_in", False),
            marketing_opt_in_source=attrs.get("marketing_opt_in_source"),
        )

    except Exception as e:
        logger.error(f"Failed to retrieve user settings for {auth.user_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve user settings")


@router.put("/me/settings", responses=RESPONSES_500_503)
async def update_my_settings(
    http_request: Request,
    request: UpdateUserSettingsRequest,
    auth: AuthDep,
) -> UserSettingsResponse:
    """
    Update the current user's personal settings.

    Requires: Must be authenticated (any role)

    Note: This endpoint bypasses the MANAGED_USER_ATTRIBUTES protection
    because users are allowed to modify their own settings.

    `preferred_language` is stored for the caller. From ADMIN on it also becomes the language the agent works in,
    which is everybody's; on a person's own device that person is its owner.
    """
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
    from ciris_engine.schemas.services.operations import MemoryQuery

    # Get the memory service from app state
    memory_service = getattr(http_request.app.state, "memory_service", None)
    if not memory_service:
        raise HTTPException(status_code=503, detail="Memory service not available")

    try:
        # Query the user node from the graph
        user_query = MemoryQuery(
            node_id=f"user/{auth.user_id}",
            scope=GraphScope.LOCAL,
            type=NodeType.USER,
            include_edges=False,
            depth=1,
        )
        user_results = await memory_service.recall(user_query)

        # Prepare attributes to update (only include fields that were provided)
        attrs_to_update: JSONDict = {}
        if request.user_preferred_name is not None:
            attrs_to_update["user_preferred_name"] = request.user_preferred_name
        if request.preferred_language is not None:
            attrs_to_update["preferred_language"] = request.preferred_language
        if request.location is not None:
            attrs_to_update["location"] = request.location
        if request.interaction_preferences is not None:
            attrs_to_update["interaction_preferences"] = request.interaction_preferences
        if request.marketing_opt_in is not None:
            attrs_to_update["marketing_opt_in"] = request.marketing_opt_in
            # Update marketing_opt_in_source when user changes their preference
            attrs_to_update["marketing_opt_in_source"] = "settings_api"

        if user_results:
            # User node exists - update it
            user_node = user_results[0]
            existing_attrs = user_node.attributes if isinstance(user_node.attributes, dict) else {}

            # Merge existing attributes with updates
            updated_attrs = {**existing_attrs, **attrs_to_update}

            # Create updated node
            updated_node = GraphNode(
                id=f"user/{auth.user_id}",
                type=NodeType.USER,
                scope=GraphScope.LOCAL,
                attributes=updated_attrs,
            )

            # Save the updated node directly (bypassing MANAGED_USER_ATTRIBUTES check)
            await memory_service.memorize(updated_node)

        else:
            # User node doesn't exist - create it with the settings
            new_node = GraphNode(
                id=f"user/{auth.user_id}",
                type=NodeType.USER,
                scope=GraphScope.LOCAL,
                attributes={**attrs_to_update, "created_by": "UserSettings"},
            )

            # Save the new node
            await memory_service.memorize(new_node)

        # The agent's own language (env, .env and the prompts) is not one person's to change on a shared agent.
        if request.preferred_language is not None and auth.role.has_permission(UserRole.ADMIN):
            from ciris_engine.logic.utils.path_resolution import sync_language_preference

            try:
                sync_language_preference(request.preferred_language)
                logger.info(
                    f"Synced language preference '{_sanitize_for_log(request.preferred_language)}' for user {_sanitize_for_log(auth.user_id)}"
                )
            except ValueError as e:
                # Invalid language code - return 400 Bad Request
                raise HTTPException(status_code=400, detail=str(e))

        # Return the updated settings
        final_attrs = {**attrs_to_update}
        if user_results:
            user_node = user_results[0]
            existing_attrs = user_node.attributes if isinstance(user_node.attributes, dict) else {}
            final_attrs = {**existing_attrs, **attrs_to_update}

        return UserSettingsResponse(
            user_preferred_name=final_attrs.get("user_preferred_name"),
            preferred_language=final_attrs.get("preferred_language"),
            location=final_attrs.get("location"),
            interaction_preferences=final_attrs.get("interaction_preferences"),
            marketing_opt_in=final_attrs.get("marketing_opt_in", False),
            marketing_opt_in_source=final_attrs.get("marketing_opt_in_source"),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update user settings for {auth.user_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to update user settings")


@router.get("/{user_id}", responses=RESPONSES_404_500_503)
async def get_user(
    user_id: str,
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckUsersReadDep,
) -> UserDetail:
    """
    Get detailed information about a specific user.

    Requires: users.read permission (ADMIN or higher)
    """
    user = auth_service.get_user(user_id)
    if not user:
        # The node-claimed owner is a node identity the table does not hold;
        # the node's own record answers for them.
        record = await _read_owner_record_or_503()
        if record is not None and _is_owner_id(user_id, record):
            return _owner_detail(user_id, record, _owner_as_user(record, auth_service), auth_service)
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)

    return _build_user_detail(user_id, user, auth_service)


@router.put("/{user_id}", responses=RESPONSES_400_404_500)
async def update_user(
    user_id: str,
    request: UpdateUserRequest,
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckUsersWriteDep,
) -> UserDetail:
    """
    Update user information (role, active status).

    Requires: users.write permission (SYSTEM_ADMIN only)
    """
    # Prevent self-demotion
    if user_id == auth.user_id and request.api_role:
        if request.api_role.value < auth.role.value:
            raise HTTPException(status_code=400, detail=ERROR_CANNOT_DEMOTE_SELF)

    # Update user
    user = await auth_service.update_user(user_id=user_id, api_role=request.api_role, is_active=request.is_active)

    if not user:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)
    if user_id != auth.user_id and (request.api_role is not None or request.is_active is False):
        await end_sign_ins(user_id)  # they were given for the role before

    # Return updated user details
    return await get_user(user_id, auth, auth_service, None)


@router.put("/{user_id}/password", responses=RESPONSES_400_404_500)
async def change_password(
    user_id: str,
    request: ChangePasswordRequest,
    asked: Request,
    auth: AuthDep,
    auth_service: AuthServiceDep,
) -> PasswordChanged:
    """
    Change user password. Every other sign-in of the account ends.

    Users can change their own password.
    SYSTEM_ADMIN can change any password without knowing current.
    """
    # Check permissions
    if user_id != auth.user_id:
        # Only SYSTEM_ADMIN can change other users' passwords
        await check_permissions([PERMISSION_USERS_WRITE])(auth, auth_service)
        # SYSTEM_ADMIN doesn't need to provide current password
        success = await auth_service.change_password(
            user_id=user_id, new_password=request.new_password, skip_current_check=True
        )
    else:
        # Users changing their own password must provide current
        success = await auth_service.change_password(
            user_id=user_id, new_password=request.new_password, current_password=request.current_password
        )

    if not success:
        raise HTTPException(status_code=400, detail=ERROR_CHANGE_PASSWORD_FAILED)

    ended = await end_sign_ins(user_id, keep=_asked_with(asked) if user_id == auth.user_id else None)
    return PasswordChanged(message="Password changed successfully", others_ended=ended)


def _asked_with(asked: Request) -> Optional[Dict[str, str]]:
    """What the node is asked with for this person: their sign-in, and where they are."""
    kind, _, token = asked.headers.get("authorization", "").partition(" ")
    if kind.lower() != "bearer" or not token.strip():
        return None
    taken = ("authorization", "x-forwarded-for", BY_THE_NODE)
    return from_whom({name: value for name, value in asked.headers.items() if name.lower() in taken}, asked.client)


@router.post("/{user_id}/oauth-links", responses=RESPONSES_404_500)
async def link_oauth_account(
    user_id: str,
    request: LinkOAuthAccountRequest,
    auth: AuthDep,
    auth_service: AuthServiceDep,
) -> UserDetail:
    """
    Link an OAuth identity to an existing user.

    Only SYSTEM_ADMIN, to one's own account too: this route takes the identity as it is written, and nothing here
    shows that it is the caller's. A person links their own account by signing in with it (the node does that).
    """
    await check_permissions([PERMISSION_USERS_WRITE])(auth, auth_service)

    user = await auth_service.link_user_oauth(
        wa_id=user_id,
        provider=request.provider,
        external_id=request.external_id,
        account_name=request.account_name,
        metadata=request.metadata,
        primary=request.primary,
    )

    if not user:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)

    return _build_user_detail(user_id, user, auth_service)


@router.delete("/{user_id}/oauth-links/{provider}/{external_id}", responses=RESPONSES_404_500)
async def unlink_oauth_account(
    user_id: str,
    provider: str,
    external_id: str,
    asked: Request,
    auth: AuthDep,
    auth_service: AuthServiceDep,
) -> UserDetail:
    """
    Remove a linked OAuth identity from a user.

    Users can unlink accounts from themselves without special permissions.
    Only SYSTEM_ADMIN can unlink accounts from other users.
    """
    # Check permissions: users can unlink from their own account, SYSTEM_ADMIN can unlink from any
    if user_id != auth.user_id:
        await check_permissions([PERMISSION_USERS_WRITE])(auth, auth_service)

    user = await auth_service.unlink_user_oauth(user_id, provider, external_id)
    if not user:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)
    # Whoever came in by it must not stay in.
    await end_sign_ins(user_id, keep=_asked_with(asked) if user_id == auth.user_id else None)

    return _build_user_detail(user_id, user, auth_service)


@router.delete("/{user_id}", responses=RESPONSES_400_404_500)
async def deactivate_user(
    user_id: str,
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckUsersDeleteDep,
) -> DeactivateUserResponse:
    """
    Deactivate a user account.

    Requires: users.delete permission (SYSTEM_ADMIN only)
    """
    # Prevent self-deactivation
    if user_id == auth.user_id:
        raise HTTPException(status_code=400, detail=ERROR_CANNOT_DEACTIVATE_SELF)

    success = await auth_service.deactivate_user(user_id)

    if not success:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)
    await end_sign_ins(user_id)

    return DeactivateUserResponse(message="User deactivated successfully")


@router.get("/{user_id}/api-keys", responses=RESPONSES_500)
async def list_user_api_keys(
    user_id: str,
    auth: AuthDep,
    auth_service: AuthServiceDep,
) -> List[APIKeyInfo]:
    """
    List API keys for a user.

    Users can view their own keys.
    ADMIN+ can view any user's keys.
    """
    # Check permissions
    if user_id != auth.user_id:
        await check_permissions([PERMISSION_USERS_READ])(auth, auth_service)

    keys = auth_service.list_user_api_keys(user_id)

    # Mask the actual key values for security
    return [
        APIKeyInfo(
            key_id=key.key_id,
            masked_key=key.key_value[:8] + "****" if len(key.key_value) > 8 else "****",
            created_at=key.created_at,
            last_used=key.last_used,
            is_active=key.is_active,
            name=getattr(key, "name", None),
        )
        for key in keys
    ]


@router.put("/{user_id}/permissions", responses=RESPONSES_404_500)
async def update_user_permissions(
    user_id: str,
    request: UpdatePermissionsRequest,
    auth: AuthDep,
    auth_service: AuthServiceDep,
    _: CheckManagePermsDep,
) -> UserDetail:
    """
    Update user's custom permissions.

    Requires: users.permissions permission (AUTHORITY or higher)

    This allows granting specific permissions to users beyond their role defaults.
    For example, granting SEND_MESSAGES permission to an OBSERVER.
    """
    # Update user permissions
    user = await auth_service.update_user_permissions(user_id=user_id, permissions=request.permissions)

    if not user:
        raise HTTPException(status_code=404, detail=ERROR_USER_NOT_FOUND)
    if user_id != auth.user_id:
        await end_sign_ins(user_id)

    # Return updated user details
    return await get_user(user_id, auth, auth_service, None)
