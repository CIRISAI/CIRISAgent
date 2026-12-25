"""
Authentication utilities for API routes.
"""

from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer

from .models import TokenData
from ciris_engine.logic.adapters.api.dependencies.auth import (
    SUBSTRATE_SESSION_PREFIX,
    resolve_substrate_session_off_loop,
)

# HTTP Bearer token security scheme
security = HTTPBearer(auto_error=False)


def _extract_token_string(token: Optional[str]) -> str:
    """Extract token string from HTTPBearer object or raw string."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.credentials if hasattr(token, "credentials") else str(token)


def _get_auth_services(request: Request) -> tuple[Optional[Any], Optional[Any]]:
    """Get authentication services from app state."""
    wa_auth_service = getattr(request.app.state, "authentication_service", None)
    api_auth_service = getattr(request.app.state, "auth_service", None)
    return wa_auth_service, api_auth_service


def _ensure_auth_services_available(wa_auth_service: Optional[Any], api_auth_service: Optional[Any]) -> None:
    """Fail closed when authentication backends are unavailable."""
    if wa_auth_service is not None or api_auth_service is not None:
        return

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Authentication service unavailable",
    )


def _try_api_key_validation(token_str: str, api_auth_service: Optional[Any], logger: Any) -> Optional[TokenData]:
    """Try to validate token as an API key. Returns TokenData if valid, None otherwise."""
    if not token_str.startswith("ciris_"):
        return None

    logger.debug("[AUTH] Detected API key format - attempting API key validation")

    if not api_auth_service:
        logger.warning("[AUTH] API auth service not available for API key validation")
        return None

    stored_key = api_auth_service.validate_api_key(token_str)
    logger.debug(f"[AUTH] API key validation result: {stored_key is not None}")

    if not stored_key:
        logger.warning("[AUTH] API key validation failed - invalid or expired")
        return None

    # Get user from API auth service
    user = api_auth_service.get_user(stored_key.user_id)
    if not user or not user.is_active:
        return None

    logger.debug(f"[AUTH] API key validated for user: {user.name}, role: {user.api_role.value}")
    return TokenData(
        username=user.name,
        user_id=stored_key.user_id,
        email=user.oauth_email,
        role=user.api_role.value,
        exp=stored_key.expires_at,
    )


async def _try_jwt_validation(token_str: str, wa_auth_service: Optional[Any], logger: Any) -> Optional[TokenData]:
    """Try to validate token as a JWT. Returns TokenData if valid, None otherwise."""
    if not wa_auth_service:
        return None

    logger.debug("[AUTH] Attempting JWT token verification")

    verification = await wa_auth_service.verify_token(token_str)
    logger.debug(
        f"[AUTH] JWT verification result: valid={verification.valid if verification else None}, role={verification.role if verification else None}"
    )

    if not verification or not verification.valid:
        return None

    # Convert WA role to API role format
    role_mapping = {
        "OBSERVER": "OBSERVER",
        "ADMIN": "ADMIN",
        "AUTHORITY": "AUTHORITY",
        "SYSTEM_ADMIN": "SYSTEM_ADMIN",
    }

    api_role = role_mapping.get(verification.role, "OBSERVER")

    return TokenData(
        username=verification.name or verification.wa_id,
        user_id=verification.wa_id,
        email=None,  # WA tokens don't include email
        role=api_role,
        exp=verification.expires_at,
    )


async def get_current_user(request: Request, token: Optional[str] = Depends(security)) -> TokenData:
    """
    Get the current authenticated user from the token.

    Validates both API keys and JWT tokens.
    """
    import logging

    logger = logging.getLogger(__name__)

    logger.debug(f"[AUTH] get_current_user called, token present: {token is not None}")

    # Extract and validate token
    token_str = _extract_token_string(token)
    logger.debug("[AUTH] Token extracted: %d characters", len(token_str) if token_str else 0)

    # Get authentication services
    wa_auth_service, api_auth_service = _get_auth_services(request)
    logger.debug(
        f"[AUTH] WA auth service available: {wa_auth_service is not None}, API auth service available: {api_auth_service is not None}"
    )

    # Fail closed if no auth services available
    _ensure_auth_services_available(wa_auth_service, api_auth_service)

    # A SUBSTRATE-minted session token is verified by the substrate, before the
    # local strategies are tried. This module authenticates a different family of
    # routes (/v1/partnership, /v1/dsar, /v1/my_data, /v1/connectors) than
    # dependencies/auth.py, and when only that one learned about node-issued
    # tokens these answered 401 "Invalid or expired token" for a credential the
    # rest of the API accepted. Same resolver, so the two cannot drift.
    if token_str.startswith(SUBSTRATE_SESSION_PREFIX):
        resolved = await resolve_substrate_session_off_loop(token_str)
        return TokenData(
            username=resolved.get("name") or resolved["wa_id"],
            user_id=resolved["wa_id"],
            email=None,
            role=resolved.get("role") or "OBSERVER",
            exp=None,
        )

    try:
        # Try API key validation first
        api_key_result = _try_api_key_validation(token_str, api_auth_service, logger)
        if api_key_result:
            return api_key_result

        # Try JWT validation as fallback
        jwt_result = await _try_jwt_validation(token_str, wa_auth_service, logger)
        if jwt_result:
            return jwt_result

        # Both validation methods failed
        logger.warning("[AUTH] Both API key and JWT validation failed")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.debug(f"[AUTH] Exception during token validation: {type(e).__name__}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token validation failed: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def optional_current_user(request: Request, token: Optional[str] = Depends(security)) -> Optional[TokenData]:
    """The caller of a route that is open to anybody: None without a session. A session that does not hold is refused."""
    return await get_current_user(request, token) if token else None
