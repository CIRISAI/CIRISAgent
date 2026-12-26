"""CIRIS Billing-backed credit gate provider for the resource monitor."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

import httpx

from ciris_engine.config.ciris_services import get_billing_url
from ciris_engine.logic.utils.tls_context import shared_ssl_context
from ciris_engine.protocols.services.infrastructure.credit_gate import CreditGateProtocol
from ciris_engine.schemas.services.credit_gate import (
    CreditAccount,
    CreditCheckResult,
    CreditContext,
    CreditSpendRequest,
    CreditSpendResult,
)

logger = logging.getLogger(__name__)


def _read_proxy_token(current: str = "", callback_token: str = "") -> str:
    """The freshest proxy token, chosen exactly as the LLM side chooses it."""
    from ciris_engine.logic.utils.token_handshake import read_proxy_token

    token, _var = read_proxy_token(current=current, callback_token=callback_token)
    return token


#: For this long billing is not asked again with a token it has refused.
REFUSED_AGAIN_AFTER_S = 600.0


def hosted_services_in_use() -> bool:
    """Does something in this process use CIRIS's hosted services, its AI or its tools? They sign in with this token."""
    from ciris_engine.config.ciris_services import is_ciris_proxy_url
    from ciris_engine.logic.registries.base import get_global_registry
    from ciris_engine.schemas.runtime.enums import ServiceType

    services = get_global_registry()._services
    for provider in services.get(ServiceType.LLM, []):
        address = getattr(getattr(provider.instance, "openai_config", None), "base_url", None)
        if isinstance(address, str) and is_ciris_proxy_url(address):
            return True
    return any(
        type(provider.instance).__name__ == "CIRISHostedToolService" for provider in services.get(ServiceType.TOOL, [])
    )


class CIRISBillingProvider(CreditGateProtocol):
    """Async credit provider that gates interactions via self-hosted CIRIS Billing API.

    Supports two auth modes:
    1. API Key auth (server-to-server): Uses X-API-Key header
    2. JWT auth (Android/mobile): Uses Authorization: Bearer {google_id_token}
       - Token is refreshed automatically via token_refresh_callback
       - Format matches CIRIS LLM proxy: Bearer google:{user_id} or raw ID token

    Includes automatic failover to EU fallback (ciris-services-2.ai) on connection errors.
    """

    def __init__(
        self,
        *,
        api_key: str = "",
        google_id_token: str = "",
        token_refresh_callback: Optional[Callable[[], str]] = None,
        base_url: Optional[str] = None,
        timeout_seconds: float = 5.0,
        cache_ttl_seconds: int = 15,
        fail_open: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Initialize CIRIS Billing Provider.

        Args:
            api_key: API key for server-to-server auth (uses X-API-Key header)
            google_id_token: Google ID token for JWT auth (uses Authorization: Bearer)
            token_refresh_callback: Optional callback to refresh google_id_token when expired
            base_url: CIRIS Billing API base URL (defaults to central config)
            timeout_seconds: HTTP request timeout
            cache_ttl_seconds: Credit check cache TTL
            fail_open: If True, allow requests when billing backend is unavailable
            transport: Optional custom HTTP transport for testing
        """
        # Read from env as fallback if not passed directly
        self._api_key = api_key or os.environ.get("CIRIS_BILLING_API_KEY", "")
        self._google_id_token = (
            google_id_token
            # Same selector the LLM side uses: billing that keeps reading only
            # the Google/Apple names goes on sending the stale setup-time token
            # after a legacy-desktop client refreshed under its own name, so
            # AUTH_EXPIRED keeps gating every interaction even once the LLM key
            # has recovered.
            or _read_proxy_token()
        )
        self._token_refresh_callback = token_refresh_callback
        # Use provided URL or get from central config
        self._base_url = (base_url or get_billing_url()).rstrip("/")
        self._fallback_url = get_billing_url(use_fallback=True).rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._cache_ttl = max(cache_ttl_seconds, 0)
        self._fail_open = fail_open
        self._transport = transport
        self._using_fallback = False

        # Determine auth mode: prefer explicit api_key if provided, otherwise use JWT if available
        # This ensures that explicitly passing api_key takes precedence over env-sourced google_id_token
        if api_key:
            # Explicit API key passed - use API key auth
            self._use_jwt_auth = False
        else:
            # No explicit API key - use JWT if we have a google_id_token
            self._use_jwt_auth = bool(self._google_id_token)

        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._cache: dict[str, tuple[CreditCheckResult, datetime]] = {}
        #: The token billing last refused, and when. It is not asked again with the same one for a while.
        self._refused_token = ""
        self._refused_at = 0.0

    def _get_current_token(self) -> str:
        """Get the current Google ID token, checking environment for updates.

        Token refresh flow:
        1. Billing request fails with 401 → writes .token_refresh_needed
        2. Android detects signal, refreshes Google token silently
        3. Android updates .env with new GOOGLE_ID_TOKEN
        4. Android writes .config_reload signal
        5. ResourceMonitor reloads .env (via load_dotenv override=True)
        6. This method reads the updated GOOGLE_ID_TOKEN from environment
        """
        # THE SHARED SELECTOR DECIDES, AND IT GOES FIRST.
        #
        # This used to consult the injected callback first and return the
        # moment that callback produced anything different. The callback is a
        # first-non-empty read of the Google/Apple names, so when a legacy
        # desktop client had refreshed under its own name — leaving a stale
        # Google value beside a fresh one — the callback handed back the STALE
        # token, installed it over the fresh one the refresh handler had just
        # set, and returned before this method ever reached the selector. The
        # fix upstream was undone on the very next billing request, and billing
        # kept answering AUTH_EXPIRED while the LLM key looked healthy.
        #
        # The selector also needs to know what we are holding: with opaque
        # tokens it cannot rank by expiry, and "the copy that is not the one
        # currently being rejected" is the only signal left.
        # ASK THE CALLBACK, THEN RANK IT WITH EVERYTHING ELSE.
        #
        # This has now been wrong in both directions. Consulting the callback
        # FIRST and returning on any difference let a stale value overwrite a
        # fresh one — the refresh was undone on the next billing request.
        # Skipping the callback whenever the environment held anything fixed
        # that but silently disabled callers who fetch credentials from secure
        # storage or some other external source, which is exactly what the
        # parameter is documented for. So the callback is neither first nor
        # last: it is a candidate, and the selector ranks it.
        callback_token = ""
        if self._token_refresh_callback:
            try:
                callback_token = self._token_refresh_callback() or ""
            except Exception as exc:
                logger.warning("[TOKEN_HANDSHAKE] billing token refresh callback failed: %s", exc)

        selected = _read_proxy_token(current=self._google_id_token, callback_token=callback_token)
        if selected:
            if selected != self._google_id_token:
                logger.info(
                    "[TOKEN_HANDSHAKE] billing token updated: %d chars -> %d chars",
                    len(self._google_id_token) if self._google_id_token else 0,
                    len(selected),
                )
                self._google_id_token = selected
            return self._google_id_token

        env_token = os.environ.get("GOOGLE_ID_TOKEN", "")
        if env_token and env_token != self._google_id_token:
            old_len = len(self._google_id_token) if self._google_id_token else 0
            new_len = len(env_token)
            logger.info("[BILLING_TOKEN] Token updated from environment: %d chars -> %d chars", old_len, new_len)
            self._google_id_token = env_token

        return self._google_id_token

    def _build_auth_headers(self) -> dict[str, str]:
        """Build authentication headers based on auth mode."""
        headers = {"User-Agent": "CIRIS-Agent-CreditGate/1.0"}

        if self._use_jwt_auth:
            # JWT auth mode (Android/mobile) - use Authorization: Bearer
            token = self._get_current_token()
            headers["Authorization"] = f"Bearer {token}"
            logger.debug("Using JWT auth mode with Google ID token")
        else:
            # API key auth mode (server-to-server)
            headers["X-API-Key"] = self._api_key
            logger.debug("Using API key auth mode")

        return headers

    def update_google_id_token(self, token: str) -> None:
        """Update the Google ID token (for token refresh).

        This is called when the Android app refreshes its Google ID token.
        The next request will use the new token.
        """
        self._google_id_token = token
        self._use_jwt_auth = True
        logger.info("Updated Google ID token for billing auth")

    async def start(self) -> None:
        # Skip network client in test mode UNLESS a mock transport was explicitly provided
        if self._transport is None and (
            os.environ.get("CIRIS_IMPORT_MODE") == "true" or os.environ.get("CIRIS_MOCK_LLM") == "true"
        ):
            logger.info("[BILLING_PROVIDER] Skipped in test mode (no mock transport)")
            return

        async with self._client_lock:
            if self._client is not None:
                return
            headers = self._build_auth_headers()
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout_seconds,
                headers=headers,
                transport=self._transport,
                verify=shared_ssl_context(),
            )
            auth_mode = "JWT (Google ID token)" if self._use_jwt_auth else "API Key"
            if self._use_jwt_auth:
                token_length = len(self._google_id_token) if self._google_id_token else 0
            else:
                token_length = len(self._api_key) if self._api_key else 0
            logger.info(
                "[BILLING_PROVIDER] Started:\n"
                "  base_url: %s\n"
                "  auth_mode: %s\n"
                "  token_length: %d chars\n"
                "  has_refresh_callback: %s\n"
                "  cache_ttl: %ds\n"
                "  fail_open: %s",
                self._base_url,
                auth_mode,
                token_length,
                self._token_refresh_callback is not None,
                self._cache_ttl,
                self._fail_open,
            )

    async def stop(self) -> None:
        async with self._client_lock:
            client, self._client = self._client, None
        if client:
            await client.aclose()
        self._cache.clear()
        self._using_fallback = False
        logger.info("CIRISBillingProvider stopped")

    async def _post_with_fallback(
        self, path: str, payload: Dict[str, Any], cache_key: str
    ) -> tuple[httpx.Response | None, str | None]:
        """Make a POST request with automatic fallback to EU region.

        Args:
            path: API path (e.g., "/v1/billing/credits/check")
            payload: JSON payload to send
            cache_key: Cache key for logging

        Returns:
            Tuple of (response, error_type). error_type is a clear category string:
            - "TIMEOUT": Request timed out (tried both regions)
            - "CONNECTION_ERROR": Could not connect (tried both regions)
            - "NETWORK_ERROR": Other network issue
            - None: Success
        """
        assert self._client is not None
        self._refresh_auth_header()

        urls_to_try = self._get_urls_to_try()
        errors_encountered: list[tuple[str, str, str]] = []

        for base_url, region in urls_to_try:
            result = await self._try_single_request(base_url, region, path, payload, cache_key)
            if result[0] is not None:
                # Got a successful response
                return result[0], None
            if result[1] == "FATAL":
                # Fatal error - don't try other URLs
                return None, result[2]
            if result[1] == "RETRY":
                errors_encountered.append((region, result[2], result[3]))

        return self._summarize_errors(errors_encountered, cache_key)

    def _get_urls_to_try(self) -> list[tuple[str, str]]:
        """Both regions, the one that answered last first.

        The other one is always there to fall back on: after one bad minute in the US this asked the EU alone until the
        next restart, and an EU outage was then a total one.
        """
        regions = [(self._base_url, "US-primary"), (self._fallback_url, "EU-fallback")]
        return regions[::-1] if self._using_fallback else regions

    async def _try_single_request(
        self, base_url: str, region: str, path: str, payload: Dict[str, Any], cache_key: str
    ) -> tuple[httpx.Response | None, str, str, str]:
        """Try a single request to one URL.

        Returns: (response, status, error_type, error_detail)
        - status: "SUCCESS", "RETRY" (try next URL), or "FATAL" (don't retry)
        """
        full_url = f"{base_url}{path}"
        try:
            logger.info("[BILLING] POST %s (%s) for %s", full_url, region, cache_key)
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                headers=self._client.headers,  # type: ignore[union-attr]
                transport=self._transport,
                verify=shared_ssl_context(),
            ) as client:
                response = await client.post(full_url, json=payload)

            if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR:
                # The region is there and cannot serve: behind Cloudflare an outage looks like this, not like a timeout
                # (#1106). A charge is safe to send again, its idempotency key travels with it.
                logger.warning("[BILLING] [FAIL] %s HTTP %d from %s", region, response.status_code, base_url)
                return None, "RETRY", f"HTTP_{response.status_code}", self._extract_reason(response)

            self._update_fallback_state(region)
            return response, "SUCCESS", "", ""

        # EVERY TIMEOUT IS A REASON TO TRY THE OTHER REGION (CIRISAgent#1079).
        #
        # This caught httpx.ConnectTimeout only. httpx.ReadTimeout is NOT a
        # subclass of it — they are siblings under httpx.TimeoutException — so a
        # read timeout fell past this branch into the RequestError branch below,
        # which returned "FATAL", and FATAL returns from the region loop WITHOUT
        # trying EU-fallback. Scout timed out against US-primary and the EU
        # region it exists for was never contacted.
        #
        # A timeout says the region did not answer in time. That is the precise
        # condition a second region exists to survive, and it says nothing at all
        # about whether the other one would answer.
        except (httpx.TimeoutException, asyncio.TimeoutError):
            logger.warning(
                "[BILLING] [FAIL] %s TIMEOUT: %s timed out after %.1fs", region, base_url, self._timeout_seconds
            )
            return None, "RETRY", "TIMEOUT", f"Timed out after {self._timeout_seconds}s"

        except httpx.ConnectError as exc:
            logger.warning("[BILLING] [FAIL] %s CONNECTION_ERROR: Cannot reach %s - %s", region, base_url, exc)
            return None, "RETRY", "CONNECTION_ERROR", str(exc)

        except httpx.RequestError as exc:
            # RETURN A BARE CATEGORY, like the TIMEOUT and CONNECTION_ERROR
            # branches above. This one used to pack the category, the exception
            # class AND the exception text into the error_type slot, and every
            # layer downstream then prefixed it again — which is how a user was
            # shown "NETWORK_ERROR:NETWORK_ERROR:ReadTimeout:".
            #
            # str(httpx.ReadTimeout()) is EMPTY, so the detail also has to
            # tolerate an exception that says nothing about itself; the class
            # name is the only fact available and is worth more than a bare colon.
            detail = f"{type(exc).__name__}: {exc}".strip() if str(exc) else type(exc).__name__
            logger.warning("[BILLING] [FAIL] %s NETWORK_ERROR: %s - %s", region, base_url, detail)
            # RETRY, not FATAL. FATAL means "this will fail identically against
            # every region", and almost no transport error qualifies: the regions
            # are different hosts on different networks. Marking these fatal made
            # one unreachable region look like a total outage, which is the exact
            # failure the fallback was built to prevent. If EU fails too, the loop
            # ends and _summarize_errors reports both — nothing is swallowed.
            return None, "RETRY", "NETWORK_ERROR", detail

    def _update_fallback_state(self, region: str) -> None:
        """Update fallback state based on which region succeeded."""
        if "fallback" in region and not self._using_fallback:
            logger.info("[BILLING] [OK] Switched to %s: %s", region, self._fallback_url)
            self._using_fallback = True
        elif "primary" in region and self._using_fallback:
            logger.info("[BILLING] [OK] Recovered to %s: %s", region, self._base_url)
            self._using_fallback = False
        else:
            logger.info("[BILLING] [OK] Request succeeded via %s", region)

    def _summarize_errors(self, errors: list[tuple[str, str, str]], cache_key: str) -> tuple[None, str]:
        """Summarize errors from all failed attempts."""
        if not errors:
            return None, "UNKNOWN_ERROR:No URLs configured"

        error_types = {e[1] for e in errors}
        regions_tried = [e[0] for e in errors]

        if error_types == {"TIMEOUT"}:
            error_summary = f"TIMEOUT:All regions timed out ({', '.join(regions_tried)})"
        elif error_types == {"CONNECTION_ERROR"}:
            error_summary = f"CONNECTION_ERROR:Cannot reach any region ({', '.join(regions_tried)})"
        elif len(error_types) == 1:
            error_summary = f"{errors[0][1]}:{'; '.join(f'{e[0]}={e[2]}' for e in errors)}"
        else:
            error_summary = f"MULTI_ERROR:{'; '.join(f'{e[0]}={e[1]}' for e in errors)}"

        logger.error(
            "[BILLING] ✗ ALL REGIONS FAILED for %s:\n%s",
            cache_key,
            "\n".join(f"  - {e[0]}: {e[1]} - {e[2]}" for e in errors),
        )
        return None, error_summary

    async def check_credit(
        self,
        account: CreditAccount,
        context: CreditContext | None = None,
    ) -> CreditCheckResult:
        if not account.provider or not account.account_id:
            raise ValueError("Credit account must include provider and account_id")

        # Return mock result in test mode (no network calls)
        if self._transport is None and (
            os.environ.get("CIRIS_IMPORT_MODE") == "true" or os.environ.get("CIRIS_MOCK_LLM") == "true"
        ):
            return CreditCheckResult(has_credit=True, credits_remaining=1000, free_uses_remaining=100)

        await self._ensure_started()

        cache_key = account.cache_key()
        cached_result = self._get_cached_check(cache_key)
        if cached_result:
            return cached_result

        if self._was_just_refused():
            logger.debug("[CREDIT_CHECK] Not asked for %s: billing has refused this sign-in", cache_key)
            return self._handle_failure("AUTH_EXPIRED", "waiting for a new sign-in")

        payload = self._build_check_payload(account, context)
        logger.debug("Credit check payload for %s: %s", cache_key, payload)

        response, error_type = await self._post_with_fallback("/v1/billing/credits/check", payload, cache_key)

        if error_type:
            return self._handle_check_network_error(error_type, cache_key)

        assert response is not None
        return self._handle_check_response(response, cache_key)

    def _get_cached_check(self, cache_key: str) -> CreditCheckResult | None:
        """Return cached result if valid, None otherwise."""
        cached = self._cache.get(cache_key)
        if cached and not self._is_expired(cached[1]):
            logger.info(
                "[CREDIT_CHECK] CACHE HIT for %s: free_uses=%s, credits=%s, has_credit=%s (expires in %ss)",
                cache_key,
                cached[0].free_uses_remaining,
                cached[0].credits_remaining,
                cached[0].has_credit,
                int((cached[1] - datetime.now(timezone.utc)).total_seconds()),
            )
            return cached[0].model_copy()
        if cached:
            logger.debug("[CREDIT_CHECK] Cache expired for %s - querying backend", cache_key)
        else:
            logger.debug("[CREDIT_CHECK] No cache for %s - querying backend", cache_key)
        return None

    def _handle_check_network_error(self, error_type: str, cache_key: str) -> CreditCheckResult:
        """Handle network errors from check_credit."""
        error_category = error_type.split(":")[0] if ":" in error_type else error_type
        logger.error("[CREDIT_CHECK] [FAIL] %s for %s - %s", error_category, cache_key, error_type)
        return self._handle_failure(error_category, error_type)

    def _handle_check_response(self, response: httpx.Response, cache_key: str) -> CreditCheckResult:
        """Handle HTTP response from check_credit."""
        if response.status_code == httpx.codes.OK:
            return self._handle_check_success(response, cache_key)

        if response.status_code in {httpx.codes.PAYMENT_REQUIRED, httpx.codes.FORBIDDEN}:
            return self._handle_check_no_credits(response, cache_key)

        if response.status_code == httpx.codes.UNAUTHORIZED:
            return self._handle_check_unauthorized(response, cache_key)

        return self._handle_check_unexpected(response, cache_key)

    def _handle_check_success(self, response: httpx.Response, cache_key: str) -> CreditCheckResult:
        """Handle successful credit check response."""
        response_data = response.json()
        free_remaining = response_data.get("free_uses_remaining", 0) or 0
        credits_remaining = response_data.get("credits_remaining", 0) or 0
        daily_free_remaining = response_data.get("daily_free_uses_remaining", 0) or 0

        # Compute has_credit locally: user has credit if they have paid credits OR any free uses
        # The billing API's has_credit field may not account for free uses correctly
        has_credit = credits_remaining > 0 or free_remaining > 0 or daily_free_remaining > 0
        response_data["has_credit"] = has_credit

        if has_credit:
            logger.info(
                "[CREDIT_CHECK] ✓ HAS_CREDIT for %s: free=%s, daily_free=%s, paid=%s",
                cache_key,
                free_remaining,
                daily_free_remaining,
                credits_remaining,
            )
        else:
            logger.warning(
                "[CREDIT_CHECK] ✗ NO_CREDITS for %s: free=%s, daily_free=%s, paid=%s (exhausted)",
                cache_key,
                free_remaining,
                daily_free_remaining,
                credits_remaining,
            )

        result = self._parse_check_success(response_data)
        self._store_cache(cache_key, result)
        return result

    def _handle_check_no_credits(self, response: httpx.Response, cache_key: str) -> CreditCheckResult:
        """Handle payment required or forbidden response."""
        reason = self._extract_reason(response)
        logger.warning("[CREDIT_CHECK] [FAIL] NO_CREDITS for %s (HTTP %d): %s", cache_key, response.status_code, reason)
        result = CreditCheckResult(has_credit=False, reason=f"NO_CREDITS:{reason}")
        self._store_cache(cache_key, result)
        return result

    def _handle_check_unauthorized(self, response: httpx.Response, cache_key: str) -> CreditCheckResult:
        """Handle 401: a sign-in that has run out is a state, said once, and not an error every time it is looked at."""
        reason = self._extract_reason(response)
        known = self._remember_refusal()
        logger.log(
            logging.DEBUG if known else logging.WARNING,
            "[CREDIT_CHECK] Billing refused the sign-in for %s (401: %s): no balance until there is a new one",
            cache_key,
            reason,
        )
        self._signal_token_refresh_needed()
        return self._handle_failure("AUTH_EXPIRED", reason)

    def _remember_refusal(self) -> bool:
        """Note the token billing has just refused. True when it had refused this one before."""
        known = bool(self._google_id_token) and self._google_id_token == self._refused_token
        self._refused_token, self._refused_at = self._google_id_token, time.monotonic()
        return known

    def _was_just_refused(self) -> bool:
        """Has billing refused the token we hold, within the last REFUSED_AGAIN_AFTER_S seconds?

        The app asks for the balance every 30 seconds. With a sign-in from three weeks ago that was a request, an ERROR
        in the log and a "please sign in again" each time (#1243). Not judged by the token's own expiry: on a device
        whose clock is wrong, billing may well still accept it.
        """
        if not self._use_jwt_auth or not self._refused_token:
            return False
        if self._get_current_token() != self._refused_token:
            return False
        return time.monotonic() - self._refused_at < REFUSED_AGAIN_AFTER_S

    def _handle_check_unexpected(self, response: httpx.Response, cache_key: str) -> CreditCheckResult:
        """Handle unexpected HTTP status codes."""
        reason = self._extract_reason(response)
        logger.error(
            "[CREDIT_CHECK] [FAIL] UNEXPECTED_ERROR for %s: HTTP %d - %s", cache_key, response.status_code, reason
        )
        return self._handle_failure(f"HTTP_{response.status_code}", reason)

    async def spend_credit(
        self,
        account: CreditAccount,
        request: CreditSpendRequest,
        context: CreditContext | None = None,
    ) -> CreditSpendResult:
        if request.amount_minor <= 0:
            raise ValueError("Spend amount must be positive")

        # Return mock result in test mode (no network calls)
        if self._transport is None and (
            os.environ.get("CIRIS_IMPORT_MODE") == "true" or os.environ.get("CIRIS_MOCK_LLM") == "true"
        ):
            return CreditSpendResult(succeeded=True, balance_remaining=999)

        await self._ensure_started()

        payload = self._build_spend_payload(account, request, context)
        cache_key = account.cache_key()
        logger.debug("Credit spend payload for %s: %s", cache_key, payload)

        response, error_type = await self._post_with_fallback("/v1/billing/charges", payload, cache_key)

        if error_type:
            # Clear categorization of network errors
            if error_type.startswith("TIMEOUT"):
                logger.error(
                    "[CREDIT_SPEND] ✗ TIMEOUT for %s - billing service unreachable",
                    cache_key,
                )
                return CreditSpendResult(succeeded=False, reason=self._failure_reason("TIMEOUT", error_type))
            elif error_type.startswith("CONNECTION_ERROR"):
                logger.error(
                    "[CREDIT_SPEND] ✗ CONNECTION_ERROR for %s - cannot connect to billing",
                    cache_key,
                )
                return CreditSpendResult(succeeded=False, reason=self._failure_reason("CONNECTION_ERROR", error_type))
            else:
                logger.error(
                    "[CREDIT_SPEND] ✗ NETWORK_ERROR for %s - %s",
                    cache_key,
                    error_type,
                )
                return CreditSpendResult(succeeded=False, reason=self._failure_reason("NETWORK_ERROR", error_type))

        assert response is not None

        # Handle successful charge
        if response.status_code in {httpx.codes.OK, httpx.codes.CREATED}:
            response_data = response.json()
            charge_id = response_data.get("charge_id")
            balance_after = response_data.get("balance_after")
            logger.info(
                "[CREDIT_SPEND] ✓ CHARGE_SUCCESS for %s: charge_id=%s, balance_after=%s",
                cache_key,
                charge_id,
                balance_after,
            )
            result = self._parse_spend_success(response_data)
            self._invalidate_cache(cache_key)
            return result

        # Handle idempotency conflict - charge already recorded (this is success)
        if response.status_code == httpx.codes.CONFLICT:
            existing_charge_id = response.headers.get("X-Existing-Charge-ID")
            logger.info(
                "[CREDIT_SPEND] ✓ ALREADY_CHARGED for %s (idempotency): charge_id=%s",
                cache_key,
                existing_charge_id,
            )
            return CreditSpendResult(
                succeeded=True,
                transaction_id=existing_charge_id,
                reason="ALREADY_CHARGED:idempotency",
            )

        # Handle insufficient credits
        if response.status_code in {httpx.codes.PAYMENT_REQUIRED, httpx.codes.FORBIDDEN}:
            reason = self._extract_reason(response)
            logger.warning(
                "[CREDIT_SPEND] ✗ INSUFFICIENT_CREDITS for %s (HTTP %d): %s",
                cache_key,
                response.status_code,
                reason,
            )
            self._invalidate_cache(cache_key)
            return CreditSpendResult(succeeded=False, reason=f"INSUFFICIENT_CREDITS:{reason}")

        # Handle auth errors
        if response.status_code == httpx.codes.UNAUTHORIZED:
            reason = self._extract_reason(response)
            logger.error(
                "[CREDIT_SPEND] ✗ AUTH_EXPIRED for %s: %s",
                cache_key,
                reason,
            )
            self._signal_token_refresh_needed()
            return CreditSpendResult(succeeded=False, reason=f"AUTH_EXPIRED:{reason}")

        # Handle other unexpected responses
        reason = self._extract_reason(response)
        logger.error(
            "[CREDIT_SPEND] ✗ UNEXPECTED_ERROR for %s: HTTP %d - %s",
            cache_key,
            response.status_code,
            reason,
        )
        return CreditSpendResult(
            succeeded=False,
            reason=f"HTTP_{response.status_code}:{reason}",
        )

    async def _ensure_started(self) -> None:
        if self._client is not None:
            return
        await self.start()

    def _refresh_auth_header(self) -> None:
        """Refresh the Authorization header if in JWT mode.

        This is called before each request to ensure the token is fresh.
        For API key mode, this is a no-op since API keys don't expire.
        """
        if not self._use_jwt_auth or self._client is None:
            return

        # Get fresh token (may call refresh callback)
        token = self._get_current_token()
        if token:
            self._client.headers["Authorization"] = f"Bearer {token}"

    def _signal_token_refresh_needed(self) -> None:
        """Ask the client for a fresh token (billing's 401 path).

        Byte-for-byte the same conversation the LLM service has, so it is the
        same code now — `utils.token_handshake` owns the directory, the
        filename and the wording.

        Not asked when nothing here signs in with it: a person whose AI is their own provider was told that their
        session had expired, over a balance they do not use (#1243). The credits page still answers 401.
        """
        if not hosted_services_in_use():
            return
        from ciris_engine.logic.utils.token_handshake import request_token_refresh

        request_token_refresh(reason="billing 401")

    def _store_cache(self, cache_key: str, result: CreditCheckResult) -> None:
        if self._cache_ttl <= 0:
            return
        expiry = datetime.now(timezone.utc) + timedelta(seconds=self._cache_ttl)
        self._cache[cache_key] = (result, expiry)

    def _invalidate_cache(self, cache_key: str) -> None:
        self._cache.pop(cache_key, None)

    @staticmethod
    def _is_expired(expiry: datetime) -> bool:
        return datetime.now(timezone.utc) >= expiry

    @staticmethod
    def _extract_context_fields(context: CreditContext, payload: dict[str, object]) -> None:
        """Extract billing-specific fields from context into payload.

        Args:
            context: Credit context containing agent_id
            payload: Payload dict to update with extracted fields
        """
        # Note: context.metadata has been removed to match billing backend schema
        # customer_email, user_role, and marketing_opt_in are now passed directly
        # in the identity dict from the calling code (billing.py)

        # Add agent_id as top-level field (billing expects this)
        if context.agent_id:
            payload["agent_id"] = context.agent_id

    @staticmethod
    def _build_check_payload(
        account: CreditAccount,
        context: CreditContext | None,
    ) -> dict[str, object]:
        # Add oauth: prefix if not already present
        provider = account.provider if account.provider.startswith("oauth:") else f"oauth:{account.provider}"

        payload: dict[str, object] = {
            "oauth_provider": provider,
            "external_id": account.account_id,
            # Note: amount_minor removed - /credits/check doesn't accept it
        }
        if account.authority_id:
            payload["wa_id"] = account.authority_id
        if account.tenant_id:
            payload["tenant_id"] = account.tenant_id

        # Add customer_email and marketing_opt_in from CreditAccount
        if account.customer_email:
            payload["customer_email"] = account.customer_email
        if account.marketing_opt_in is not None:
            payload["marketing_opt_in"] = account.marketing_opt_in

        if context:
            # Extract billing-specific fields from metadata
            CIRISBillingProvider._extract_context_fields(context, payload)

            # Add user_role from context
            if context.user_role:
                payload["user_role"] = context.user_role

            # Only include remaining context fields
            context_dict = {}
            if context.channel_id:
                context_dict["channel_id"] = context.channel_id
            if context.request_id:
                context_dict["request_id"] = context.request_id
            if context_dict:
                payload["context"] = context_dict
        return payload

    @staticmethod
    def _build_spend_payload(
        account: CreditAccount,
        request: CreditSpendRequest,
        context: CreditContext | None,
    ) -> dict[str, object]:
        # Add oauth: prefix if not already present
        provider = account.provider if account.provider.startswith("oauth:") else f"oauth:{account.provider}"

        # Generate idempotency key from request metadata or create one
        idempotency_key = request.metadata.get("idempotency_key") if request.metadata else None
        if not idempotency_key:
            # Create idempotency key from account + timestamp + amount
            import hashlib
            import time

            key_data = f"{account.provider}:{account.account_id}:{int(time.time())}:{request.amount_minor}"
            idempotency_key = f"charge_{hashlib.sha256(key_data.encode()).hexdigest()[:16]}"

        payload: dict[str, object] = {
            "oauth_provider": provider,
            "external_id": account.account_id,
            "amount_minor": request.amount_minor,
            "currency": request.currency,
            "idempotency_key": idempotency_key,
        }
        if account.authority_id:
            payload["wa_id"] = account.authority_id
        if account.tenant_id:
            payload["tenant_id"] = account.tenant_id
        if request.description:
            payload["description"] = request.description

        # Add customer_email and marketing_opt_in from CreditAccount
        if account.customer_email:
            payload["customer_email"] = account.customer_email
        if account.marketing_opt_in is not None:
            payload["marketing_opt_in"] = account.marketing_opt_in

        # Extract billing-specific fields from context metadata (same as check_credit)
        if context:
            CIRISBillingProvider._extract_context_fields(context, payload)

            # Add user_role from context
            if context.user_role:
                payload["user_role"] = context.user_role

        # Include request metadata (excluding billing fields that are now top-level)
        if request.metadata:
            # Remove idempotency_key from metadata since it's in the top level
            metadata = {k: v for k, v in request.metadata.items() if k != "idempotency_key"}
            if metadata:
                payload["metadata"] = metadata
        return payload

    @staticmethod
    def _parse_check_success(data: dict[str, object]) -> CreditCheckResult:
        try:
            # CIRIS Billing returns additional fields:
            # - free_uses_remaining
            # - total_uses
            # - purchase_required
            # - purchase_price_minor
            # - purchase_uses
            return CreditCheckResult(**data)
        except Exception as exc:
            raise ValueError(f"Invalid credit payload: {data}") from exc

    @staticmethod
    def _parse_spend_success(data: dict[str, object]) -> CreditSpendResult:
        try:
            # Map CIRIS Billing response to CreditSpendResult
            # charge_id → transaction_id
            # balance_after → balance_remaining
            result_data = {
                "succeeded": True,
                "transaction_id": data.get("charge_id"),
                "balance_remaining": data.get("balance_after"),
                "reason": None,
                "provider_metadata": {
                    k: str(v) for k, v in data.items() if k not in {"succeeded", "transaction_id", "balance_remaining"}
                },
            }
            return CreditSpendResult(**result_data)
        except Exception as exc:
            raise ValueError(f"Invalid credit spend payload: {data}") from exc

    @staticmethod
    def _extract_reason(response: httpx.Response) -> str:
        try:
            body = response.json()
            if isinstance(body, dict):
                value = body.get("detail") or body.get("reason") or body.get("message") or body.get("error")
                if isinstance(value, str) and value:
                    return value
            return response.text
        except ValueError:
            return response.text

    @staticmethod
    def _failure_reason(error_category: str, detail: str) -> str:
        """One legible sentence, with the category kept for operators.

        All three spend branches used to build `f"{CATEGORY}:{error_type}"`, and
        error_type was already the category — so even the TIMEOUT path emitted
        "TIMEOUT:TIMEOUT". Nothing parses this string; it is read by humans.
        """
        _d = (detail or "").strip().strip(":").strip()
        if _d.startswith(error_category):
            _d = _d[len(error_category) :].strip().strip(":").strip()
        return f"{error_category}{': ' + _d if _d else ''}"

    def _handle_failure(self, error_category: str, detail: str) -> CreditCheckResult:
        """Handle a billing failure and return appropriate CreditCheckResult.

        Error categories:
        - TIMEOUT: Billing service unreachable (tried all regions)
        - CONNECTION_ERROR: Cannot connect to billing service
        - NETWORK_ERROR: Other network issues
        - AUTH_EXPIRED: Token expired, needs refresh
        - NO_CREDITS: User has no credits available
        - HTTP_xxx: Unexpected HTTP status code
        """
        # NEVER PREFIX A DETAIL THAT ALREADY CARRIES THE CATEGORY. `detail` is
        # sometimes the raw error_type, which for the network branch WAS the
        # category — so this line produced "NETWORK_ERROR:NETWORK_ERROR:...".
        # Callers put `reason` straight in front of a user (agent.py renders
        # "Message blocked: {reason}"), so it has to read as a sentence, not as
        # a colon-separated audit of which layer touched it last.
        _HUMAN = {
            "TIMEOUT": "the billing service did not respond in time",
            "CONNECTION_ERROR": "could not connect to the billing service",
            "NETWORK_ERROR": "network error while contacting the billing service",
            "AUTH_EXPIRED": "the billing session expired",
            "NO_CREDITS": "no credits available",
        }
        _detail = (detail or "").strip().strip(":").strip()
        if _detail.startswith(error_category):
            _detail = _detail[len(error_category) :].strip().strip(":").strip()
        _human = _HUMAN.get(error_category, error_category)
        reason = f"{_human} ({error_category}{': ' + _detail if _detail else ''})"
        # THE CATEGORY TRAVELS AS DATA, NOT INSIDE THE SENTENCE. `reason` is for
        # people and may be reworded freely; anything that needs to know WHICH
        # failure this was — the credits route deciding between 401, 503 and a
        # genuine zero — reads `provider_metadata["error_category"]` and never
        # the prose. Parsing the sentence would make the wording load-bearing.
        metadata = {"error_category": error_category}
        if self._fail_open:
            logger.warning(
                "[BILLING] FAIL_OPEN engaged - allowing request despite error: %s",
                reason,
            )
            return CreditCheckResult(has_credit=True, reason=f"FAIL_OPEN:{reason}", provider_metadata=metadata)
        return CreditCheckResult(has_credit=False, reason=reason, provider_metadata=metadata)


__all__ = ["CIRISBillingProvider"]
