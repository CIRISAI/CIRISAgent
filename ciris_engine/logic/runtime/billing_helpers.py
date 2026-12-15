"""
Billing provider helpers for CIRISRuntime.

Handles billing provider initialization, token refresh, and LLM service token management
for CIRIS proxy authentication.
"""

import logging
import os
from typing import Any, Callable, Optional

from ciris_engine.config.ciris_services import get_billing_url

logger = logging.getLogger(__name__)

# Domain identifiers for CIRIS proxy services (LLM, billing)
# Includes legacy ciris.ai and new ciris-services infrastructure
CIRIS_PROXY_DOMAINS = ("ciris.ai", "ciris-services")


def is_using_ciris_proxy() -> bool:
    """Check if runtime is configured to use CIRIS proxy."""
    llm_base_url = os.getenv("OPENAI_API_BASE", "")
    return any(domain in llm_base_url for domain in CIRIS_PROXY_DOMAINS)


def create_billing_token_handler(credit_provider: Any) -> Callable[..., Any]:
    """Create handler for billing token refresh signals."""

    async def handle_billing_token_refreshed(signal: str, resource: str) -> None:
        from ciris_engine.logic.utils.token_handshake import read_proxy_token

        new_token, _var = read_proxy_token()
        if new_token and credit_provider:
            credit_provider.update_google_id_token(new_token)
            logger.info("Updated billing provider with refreshed OAuth ID token")

    return handle_billing_token_refreshed


def get_resource_monitor_for_billing(runtime: Any) -> Optional[Any]:
    """Get resource monitor service for billing initialization.

    Returns the resource monitor service or None if not available.
    Uses Any type since we access implementation-specific attributes
    (credit_provider, signal_bus) not in the protocol.
    """
    if not runtime.service_initializer:
        logger.warning("Cannot reinitialize billing - service_initializer not available")
        return None

    resource_monitor = runtime.service_initializer.resource_monitor_service
    if not resource_monitor:
        logger.warning("Cannot reinitialize billing - resource_monitor_service not available")
        return None

    return resource_monitor


def create_billing_provider(google_id_token: str) -> Any:
    """Create and configure the CIRIS billing provider."""
    from ciris_engine.logic.services.infrastructure.resource_monitor import CIRISBillingProvider

    base_url = get_billing_url()
    timeout = float(os.getenv("CIRIS_BILLING_TIMEOUT_SECONDS", "5.0"))
    cache_ttl = int(os.getenv("CIRIS_BILLING_CACHE_TTL_SECONDS", "15"))
    fail_open = os.getenv("CIRIS_BILLING_FAIL_OPEN", "false").lower() == "true"

    def get_fresh_token() -> str:
        # Same selector as everywhere else. A first-non-empty read here handed
        # back the stale Google value when a legacy desktop client had
        # refreshed under its own name, and the provider installed it over the
        # fresh token — undoing the refresh on the next billing request.
        from ciris_engine.logic.utils.token_handshake import read_proxy_token

        token, _var = read_proxy_token()
        return token

    return CIRISBillingProvider(
        google_id_token=google_id_token,
        token_refresh_callback=get_fresh_token,
        base_url=base_url,
        timeout_seconds=timeout,
        cache_ttl_seconds=cache_ttl,
        fail_open=fail_open,
    )


async def reinitialize_billing_provider(runtime: Any) -> None:
    """Reinitialize billing provider after setup completes.

    Called during resume_from_first_run to set up billing now that
    environment variables (OPENAI_API_BASE, CIRIS_BILLING_GOOGLE_ID_TOKEN)
    are available from the newly created .env file.
    """
    resource_monitor = get_resource_monitor_for_billing(runtime)
    if not resource_monitor:
        return

    is_mobile = "ANDROID_DATA" in os.environ or os.environ.get("CIRIS_IOS_FRAMEWORK_PATH", "")
    using_ciris_proxy = is_using_ciris_proxy()

    logger.info(f"Billing provider check: platform_mobile={bool(is_mobile)}, using_ciris_proxy={using_ciris_proxy}")
    logger.info(f"  OPENAI_API_BASE={os.getenv('OPENAI_API_BASE', '')}")

    # Billing is required for ANY client on the CIRIS LLM proxy — desktop
    # Google-OAuth included, not just mobile (#1098 follow-up). The OAuth ID
    # token below is the real gate: no token, no billing provider. The old
    # `is_mobile` requirement silently disabled billing on desktop CIRISProxy,
    # so those LLM calls went out with no billing identity.
    if not using_ciris_proxy:
        logger.info("Billing provider not needed (not using CIRIS proxy)")
        return

    from ciris_engine.logic.utils.token_handshake import read_proxy_token

    google_id_token, _tok_var = read_proxy_token()
    if not google_id_token:
        logger.warning("Using CIRIS LLM proxy without OAuth ID token - billing provider not configured")
        return

    credit_provider = create_billing_provider(google_id_token)
    resource_monitor.credit_provider = credit_provider

    # Register token refresh handlers
    resource_monitor.signal_bus.register("token_refreshed", create_billing_token_handler(credit_provider))
    logger.info("Reinitialized CIRISBillingProvider with JWT auth (CIRIS LLM proxy)")
    logger.info("Registered token_refreshed handler for billing provider")

    # The LLM services are NOT registered here. Each one registers its own handle_token_refreshed where it
    # is created (ServiceInitializer._register_token_refresh). A second handler here pushed the same token
    # into every proxy service again, and into the primary a third time: one signal, three key swaps and
    # three breaker resets on the primary, in any session that ran first-time setup.
