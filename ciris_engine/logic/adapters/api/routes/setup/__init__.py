"""Setup module for CIRIS first-run and reconfiguration.

This module provides the setup wizard endpoints for initial configuration.

MIGRATION STATUS (Phase 3 Complete - Full Modularization):
The monolithic setup.py (4987 lines) has been fully refactored into modules.

Modules:
- status.py: /status endpoint (~35 lines)
- providers.py: /providers, /templates, /adapters endpoints (~70 lines)
- free_tools.py: /free-tools, the adapters that need no key, and whom they ask
- llm_routes.py: /models, /validate-llm, /list-models endpoints (~130 lines)
- device_auth_routes.py: /download-package endpoint (device auth flow moved to the node on :4243)
- config.py: /config GET/PUT endpoints (~90 lines)
- complete.py: /complete endpoint and user creation helpers (~450 lines)
- attestation.py: Verification endpoints delegating to auth service (~560 lines)
- models.py: Pydantic schemas for all setup endpoints (~430 lines)
- helpers.py: Adapter/template/password helpers (~260 lines)
- llm_validation.py: LLM provider/model validation (~620 lines)
- device_auth.py: Portal host allowlist shared with download-package
- dependencies.py: Shared FastAPI dependencies (~25 lines)
- constants.py: Shared constants (~20 lines)

The legacy _setup_legacy.py file has been deleted.
"""

from fastapi import APIRouter

# Import sub-routers
from . import (
    attestation,
    complete,
    config,
    device_auth_routes,
    free_tools,
    llm_routes,
    location,
    providers,
    status,
)

# Complete helpers - imported from complete.py module
from .complete import _create_founding_partnership, _create_setup_users, _save_setup_config

# Helpers - imported from helpers.py module
from .helpers import (
    _create_adapter_from_manifest,
    _get_agent_templates,
    _get_available_adapters,
    _is_setup_allowed_without_auth,
    _should_skip_manifest,
    _validate_system_admin_password,
)

# LLM validation - imported from llm_validation.py module
from .llm_validation import (
    _annotate_models_with_capabilities,
    _build_fallback_response,
    _classify_llm_connection_error,
    _detect_ollama,
    _fetch_live_models,
    _get_llm_providers,
    _get_static_fallback_models,
    _list_models_for_provider,
    _sort_models,
    _validate_api_key_for_provider,
    _validate_llm_connection,
)

# Location models - imported from location.py module
from .location import CountriesResponse, CountryInfo, LocationResult, LocationSearchResponse

# Models - imported from models.py module
from .models import (
    AdapterConfig,
    AgentTemplate,
    AppAttestVerifyRequest,
    ChangePasswordRequest,
    CreateUserRequest,
    DownloadPackageRequest,
    DownloadPackageResponse,
    ListModelsResponse,
    LiveModelInfo,
    LLMProvider,
    LLMValidationRequest,
    LLMValidationResponse,
    PlayIntegrityVerifyRequest,
    SetupCompleteRequest,
    SetupConfigResponse,
    SetupStatusResponse,
    VerifyStatusResponse,
)

# Create the main router and include all sub-routers
router = APIRouter(prefix="/setup", tags=["setup"])

# Include all sub-routers
router.include_router(status.router)
router.include_router(providers.router)
router.include_router(free_tools.router)
router.include_router(llm_routes.router)
router.include_router(device_auth_routes.router)
router.include_router(config.router)
router.include_router(complete.router)
router.include_router(attestation.router, tags=["attestation"])
router.include_router(location.router, tags=["location"])

__all__ = [
    "router",
    # Location models
    "CountriesResponse",
    "CountryInfo",
    "LocationResult",
    "LocationSearchResponse",
    # Models
    "AdapterConfig",
    "AgentTemplate",
    "AppAttestVerifyRequest",
    "ChangePasswordRequest",
    "CreateUserRequest",
    "DownloadPackageRequest",
    "DownloadPackageResponse",
    "ListModelsResponse",
    "LiveModelInfo",
    "LLMProvider",
    "LLMValidationRequest",
    "LLMValidationResponse",
    "PlayIntegrityVerifyRequest",
    "SetupCompleteRequest",
    "SetupConfigResponse",
    "SetupStatusResponse",
    "VerifyStatusResponse",
    # Helper functions (for test compatibility)
    "_classify_llm_connection_error",
    "_create_adapter_from_manifest",
    "_get_agent_templates",
    "_get_available_adapters",
    "_get_llm_providers",
    "_is_setup_allowed_without_auth",
    "_should_skip_manifest",
    "_validate_api_key_for_provider",
    "_validate_llm_connection",
    "_validate_system_admin_password",
    "_detect_ollama",
    "_annotate_models_with_capabilities",
    "_sort_models",
    "_get_static_fallback_models",
    "_build_fallback_response",
    "_list_models_for_provider",
    "_fetch_live_models",
    # Complete helpers (for test compatibility)
    "_save_setup_config",
    "_create_setup_users",
    "_create_founding_partnership",
]
