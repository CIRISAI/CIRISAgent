"""LLM validation and model listing functions for CIRIS setup module.

This module handles LLM configuration validation and live model queries
for the setup wizard.
"""

import asyncio
import ipaddress
import logging
import os
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from ciris_engine.config.model_capabilities import get_model_capabilities
from ciris_engine.logic.services.runtime.llm_service.model_listing import (
    SDK_ANTHROPIC,
    SDK_GOOGLE,
    SDK_OPENAI,
    list_model_ids,
)
from ciris_engine.logic.utils.log_sanitizer import sanitize_for_log
from ciris_engine.logic.utils.mock_llm_guard import MOCK_MODEL_NAME, is_loopback_endpoint, is_mock_llm_active
from ciris_engine.logic.utils.tls_context import shared_ssl_context

from .models import (
    ListModelsResponse,
    LiveModelInfo,
    LLMProvider,
    LLMValidationReason,
    LLMValidationRequest,
    LLMValidationResponse,
)

logger = logging.getLogger(__name__)

# Constants for live model listing
# This table is not only for listing models: `_get_provider_base_url` reads it
# when the wizard finishes, and whatever it returns is what lands in .env as
# OPENAI_API_BASE (routes/setup/config.py:442). A provider the wizard offers but
# this table does not name therefore writes OPENAI_API_BASE="" — and an empty
# base URL is not an error, it is the OpenAI default, so the agent silently
# sends that provider's key to api.openai.com. Any id added to the client's
# provider dropdown must appear here too.
_PROVIDER_BASE_URLS: Dict[str, str] = {
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "together": "https://api.together.xyz/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "mistral": "https://api.mistral.ai/v1",
    "cohere": "https://api.cohere.ai/compatibility/v1",
    "deepseek": "https://api.deepseek.com",
    "xai": "https://api.x.ai/v1",
}

# The providers a request without an address is right for: OpenAI's is the SDK's default (and what "OpenAI
# compatible" means with nothing named), Anthropic and Google have their own clients. Any other one is not asked
# before its address is known, a server the person runs included: the SDK would ask api.openai.com instead.
_NEEDS_NO_ADDRESS = frozenset({"openai", "openai_compatible", "anthropic", "google"})
_NO_ADDRESS = "This provider needs its address (base URL). Nothing was sent."

# OpenRouter serves ~420 models; that payload over a consumer connection does not
# reliably complete in 10s, and a timeout here is indistinguishable from a broken
# provider to the user because the wizard silently shows cached data instead.
# Overridable so an operator on a slow link can raise it without a rebuild.
_LIST_MODELS_TIMEOUT = float(os.environ.get("CIRIS_LIST_MODELS_TIMEOUT_SECONDS", "30"))

# The longest a validation holds the wizard's Next (CIRISClient#600). A server the
# person runs gets longer: the first token of a cold local model loads the model.
_VALIDATE_HOSTED_BOUND_S = 10.0
_VALIDATE_LOCAL_BOUND_S = 30.0

_KEYLESS_PROVIDERS = ("local", "local_inference", "mobile_local")

_ANTHROPIC_HOST = "api.anthropic.com"
_GOOGLE_HOST = "generativelanguage.googleapis.com"


def _get_llm_providers() -> List[LLMProvider]:
    """Get list of supported LLM providers.

    Note: CIRIS Proxy is not listed here as it's determined at first-run setup
    and managed internally with multi-region failover. These are the BYOK providers
    that users can configure as primary or secondary alongside CIRIS.
    """
    return [
        LLMProvider(
            id="openai",
            name="OpenAI",
            description="Official OpenAI API (GPT-4, GPT-5.2, etc.)",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url=None,
            default_model="gpt-5.2",
            examples=[
                "GPT-5.2 Thinking",
                "GPT-4o",
            ],
        ),
        LLMProvider(
            id="anthropic",
            name="Anthropic",
            description="Claude models (Claude Sonnet 4.5, Opus 4.5, Haiku 4.5)",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url=None,
            default_model="claude-sonnet-4-5-20250929",
            examples=[
                "Claude Sonnet 4.5",
                "Claude Opus 4.5",
                "Claude Haiku 4.5",
            ],
        ),
        LLMProvider(
            id="openrouter",
            name="OpenRouter",
            description="Access 100+ models via OpenRouter",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url="https://openrouter.ai/api/v1",
            default_model="qwen/qwen3.6-35b-a3b",
            examples=[
                "Qwen3.6 35B A3B",
                "Llama 4 Maverick",
                "GPT-4o via OpenRouter",
            ],
        ),
        LLMProvider(
            id="groq",
            name="Groq",
            description="Ultra-fast LPU inference (Llama 3.3, Mixtral)",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url="https://api.groq.com/openai/v1",
            default_model="llama-3.3-70b-versatile",
            examples=[
                "Llama 3.3 70B Versatile",
                "Llama 3.2 90B Vision",
            ],
        ),
        LLMProvider(
            id="together",
            name="Together AI",
            description="High-performance open models",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url="https://api.together.xyz/v1",
            default_model="meta-llama/Llama-3.3-70B-Instruct-Turbo",
            examples=[
                "Llama 3.3 70B Turbo",
                "Llama Vision Free",
            ],
        ),
        LLMProvider(
            id="deepinfra",
            name="DeepInfra",
            description="vLLM-backed open models (Qwen, DeepSeek, Llama)",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url="https://api.deepinfra.com/v1/openai",
            default_model="Qwen/Qwen3.6-35B-A3B",
            examples=[
                "Qwen3.6 35B A3B",
                "DeepSeek V3",
            ],
        ),
        LLMProvider(
            id="google",
            name="Google AI",
            description="Gemini models (Gemini 2.0, 1.5 Pro)",
            requires_api_key=True,
            requires_base_url=False,
            requires_model=True,
            default_base_url="https://generativelanguage.googleapis.com/v1beta",
            default_model="gemini-2.0-flash-exp",
            examples=[
                "Gemini 2.0 Flash",
                "Gemini 1.5 Pro",
            ],
        ),
        LLMProvider(
            id="local",
            name="Local LLM",
            description="Local LLM server (Ollama, LM Studio, vLLM, etc.)",
            requires_api_key=False,
            requires_base_url=True,
            requires_model=True,
            default_base_url="http://localhost:11434",
            default_model="llama3",
            examples=[
                "Ollama: http://localhost:11434",
                "LM Studio: http://localhost:1234/v1",
                "vLLM: http://localhost:8000/v1",
                "LocalAI: http://localhost:8080/v1",
            ],
        ),
        LLMProvider(
            id="other",
            name="Other",
            description="Any OpenAI-compatible API endpoint",
            requires_api_key=True,
            requires_base_url=True,
            requires_model=True,
            default_base_url=None,
            default_model=None,
            examples=[
                "Custom endpoints",
                "Private deployments",
            ],
        ),
    ]


def _validate_api_key_for_provider(config: LLMValidationRequest) -> Optional[LLMValidationResponse]:
    """Validate API key based on provider type.

    Returns:
        LLMValidationResponse if validation fails, None if valid
    """
    if config.provider == "openai":
        if not config.api_key or config.api_key == "your_openai_api_key_here":
            return LLMValidationResponse(
                valid=False,
                message="Invalid API key",
                reason=LLMValidationReason.KEY_REJECTED,
                error="OpenAI requires a valid API key starting with 'sk-'",
            )
    if config.api_key and config.api_key != config.api_key.strip():
        # A pasted key with a trailing newline produces a LOCAL connection error
        # whose str() is just "Connection error." — observed on every provider —
        # so the user is sent to their network for a clipboard problem. Catch it
        # where the information still exists.
        return LLMValidationResponse(
            valid=False,
            message="API key has stray whitespace",
            reason=LLMValidationReason.KEY_REJECTED,
            error="The API key starts or ends with whitespace or a newline — re-paste it without them.",
        )
    if config.provider not in _KEYLESS_PROVIDERS and not config.api_key:
        # Non-keyless providers need an API key. `mobile_local` runs an
        # on-device OpenAI-compatible server on loopback so no external
        # credential is required — same as `local` / `local_inference`.
        # This mirrors the allowlist used in `complete.py::_save_setup_config`.
        return LLMValidationResponse(
            valid=False,
            message="API key required",
            error="This provider requires an API key",
            reason=LLMValidationReason.KEY_REJECTED,
        )
    return None


# What each structured fault slug means TO THE USER, as (headline, remedy).
# The remedy names the action that actually fixes the fault — the live matrix
# measured a 45% rate of messages that contradicted the real cause, and every
# entry here was a cell in that gap: model_not_found and policy_blocked both
# read "check your endpoint", and insufficient_quota read "replace your key"
# (which replaces a working key and fixes nothing).
_FAULT_RESPONSES = {
    "model_not_found": (
        "Model not found",
        "The provider does not serve this model (it may have been retired). "
        "List the provider's models and pick one it actually offers.",
    ),
    "invalid_api_key": (
        "Authentication failed",
        "The provider rejected the API key. Check the key — including stray whitespace — " "or issue a new one.",
    ),
    "rate_limited": (
        "Rate limited",
        "The provider is rate-limiting this key. Wait a moment and try again.",
    ),
    "insufficient_quota": (
        "Out of credit",
        "The key is valid but the account has no credit. Add funds in the provider's "
        "billing settings — replacing the key will not help.",
    ),
    "policy_blocked": (
        "Blocked by data policy",
        "No endpoint for this model satisfies the request's data-retention/routing "
        "constraints. Choose a different model, or review the provider's privacy "
        "settings if you manage them.",
    ),
}


# Each structured fault slug (`_root_provider_fault`) as the reason a client gates on.
# A slug not listed here is `other`.
_FAULT_REASONS: Dict[str, LLMValidationReason] = {
    "model_not_found": LLMValidationReason.MODEL_NOT_FOUND,
    "invalid_api_key": LLMValidationReason.KEY_REJECTED,
    "rate_limited": LLMValidationReason.RATE_LIMITED,
    "in_flight_budget": LLMValidationReason.RATE_LIMITED,
    "insufficient_quota": LLMValidationReason.QUOTA,
    "key_limit": LLMValidationReason.QUOTA,
    "budget_limit": LLMValidationReason.QUOTA,
    "request_too_large": LLMValidationReason.QUOTA,
}


def _reason_for(error: BaseException) -> LLMValidationReason:
    """The one reason id for a failed check: the provider's structured verdict, its status, then the exception type."""
    import httpx
    from openai import APIConnectionError

    from ciris_engine.logic.services.runtime.llm_service.service import _root_provider_fault

    fault = _root_provider_fault(error)
    if fault:
        return _FAULT_REASONS.get(fault, LLMValidationReason.OTHER)

    seen: set[int] = set()
    cur: Optional[BaseException] = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        status = getattr(cur, "status_code", None)
        if status in (401, 403):
            return LLMValidationReason.KEY_REJECTED
        if status is not None:
            return LLMValidationReason.OTHER  # it answered, so it was reached
        # The Anthropic SDK has its own APIConnectionError; it is raised from the httpx error below it.
        if isinstance(cur, (APIConnectionError, httpx.TransportError, asyncio.TimeoutError, OSError)):
            return LLMValidationReason.NOT_REACHABLE
        cur = cur.__cause__ or cur.__context__
    return LLMValidationReason.OTHER


def _host_of(url: Optional[str]) -> Optional[str]:
    """``host[:port]`` of a URL or bare host, without credentials, path or query."""
    if not url:
        return None
    netloc = urlsplit(url if "://" in url else f"//{url}").netloc
    return netloc.rsplit("@", 1)[-1] or None


def _without_key(text: Optional[str], api_key: Optional[str]) -> Optional[str]:
    """``text`` with the API key cut out: some providers repeat the key in their refusal."""
    key = (api_key or "").strip()
    if not text or not key:
        return text
    return text.replace(key, "[key]")


def _classify_llm_connection_error(error: Exception, base_url: Optional[str]) -> LLMValidationResponse:
    """The user's remedy in words, plus the reason id, the provider's own words and the host (CIRISClient#600)."""
    from ciris_engine.logic.services.runtime.llm_service.service import _root_provider_error

    reason = _reason_for(error)
    return _remedy_for_connection_error(error, base_url).model_copy(
        update={
            "reason": reason,
            "detail": _root_provider_error(error) or None,
            "host": _host_of(base_url) if reason is LLMValidationReason.NOT_REACHABLE else None,
        }
    )


def _remedy_for_connection_error(error: Exception, base_url: Optional[str]) -> LLMValidationResponse:
    """Classify an LLM connection error into the user's actual remedy.

    TYPED FIRST, PROSE LAST. The provider's structured verdict — its
    ``body.error.code``, its status, its own body message — is read by
    ``_root_provider_fault``, the same walker the runtime health surface uses,
    so setup and the running agent diagnose a fault identically. Substring
    matching over ``str(error)`` remains only as the final fallback for
    transport-level failures that carry no provider body at all, because that is
    where the 45% classifier gap came from: a 404 whose body named the missing
    MODEL was read as an unreachable ENDPOINT, and the user was sent to check a
    network that was fine.
    """
    from ciris_engine.logic.services.runtime.llm_service.service import _root_provider_fault

    fault = _root_provider_fault(error)
    if fault in _FAULT_RESPONSES:
        headline, remedy = _FAULT_RESPONSES[fault]
        return LLMValidationResponse(valid=False, message=headline, error=remedy)

    # Transport-level failures: no provider body to read, so the exception TYPE
    # is the evidence. openai's typed exceptions cover the SDK paths.
    try:
        from openai import APIConnectionError, APITimeoutError

        if isinstance(error, APITimeoutError):
            return LLMValidationResponse(
                valid=False,
                message="Connection timeout",
                error="The provider did not answer in time. Check the endpoint URL and your network.",
            )
        if isinstance(error, APIConnectionError):
            return LLMValidationResponse(
                valid=False,
                message="Connection failed",
                error=(
                    f"Could not connect to {base_url}. Check the URL and that the server is running."
                    if base_url
                    else "Could not connect to the provider. Check your network and the endpoint URL."
                ),
            )
    except ImportError:  # pragma: no cover - openai is a hard dependency
        pass

    error_str = str(error)

    if "401" in error_str or "Unauthorized" in error_str or "authentication_error" in error_str.lower():
        return LLMValidationResponse(
            valid=False,
            message="Authentication failed",
            error="Invalid API key. Please check your credentials.",
        )
    if "invalid_api_key" in error_str.lower() or "invalid x-api-key" in error_str.lower():
        return LLMValidationResponse(
            valid=False,
            message="Authentication failed",
            error="Invalid API key. Please check your credentials.",
        )
    if "404" in error_str or "Not Found" in error_str:
        # Check if it's a model not found error (common with Anthropic)
        if "model:" in error_str.lower() or "not_found_error" in error_str.lower():
            return LLMValidationResponse(
                valid=False,
                message="Model not found",
                error="Model not found. Please check the model name (e.g., claude-3-5-sonnet-20241022).",
            )
        if base_url:
            return LLMValidationResponse(
                valid=False,
                message="Endpoint not found",
                error=f"Could not reach {base_url}. Please check the URL.",
            )
        return LLMValidationResponse(
            valid=False,
            message="Endpoint not found",
            error="Could not reach the API endpoint. Please check your configuration.",
        )
    if "timeout" in error_str.lower():
        return LLMValidationResponse(
            valid=False,
            message="Connection timeout",
            error="Could not connect to LLM server. Please check if it's running.",
        )
    if "connection" in error_str.lower() and "refused" in error_str.lower():
        return LLMValidationResponse(
            valid=False,
            message="Connection refused",
            error="Could not connect to the LLM server. Please check if it's running.",
        )
    return LLMValidationResponse(valid=False, message="Connection failed", error=f"Error: {error_str}")


def _log_validation_start(config: LLMValidationRequest) -> None:
    """Log validation start details."""
    logger.info("[VALIDATE_LLM] " + "=" * 50)
    logger.info(f"[VALIDATE_LLM] Starting validation for provider: {config.provider}")
    logger.info(
        f"[VALIDATE_LLM] API key provided: {bool(config.api_key)} (length: {len(config.api_key) if config.api_key else 0})"
    )
    # The key's PREFIX is not a safe thing to log. `sk-` is 3 characters, so
    # `[:20]` published 17 characters of the secret — and on the else-branch,
    # a key of 20 characters or fewer was logged in full. The line above
    # already reports presence and length, which is everything this log was
    # actually used to diagnose (empty key, whitespace, wrong variable).
    logger.info(f"[VALIDATE_LLM] Base URL: {config.base_url}")
    logger.info(f"[VALIDATE_LLM] Model: {config.model}")


def _log_failure(what: str, error: BaseException, config: LLMValidationRequest) -> None:
    """Log a failed check without the key and without a traceback, whose last line repeats the provider's text."""
    text = sanitize_for_log(_without_key(str(error), config.api_key) or "")
    logger.error("[VALIDATE_LLM] %s FAILED: %s: %s", what, type(error).__name__, text)


def _detect_ollama(base_url: Optional[str]) -> bool:
    """Check if a base URL points to an Ollama instance."""
    if not base_url:
        return False
    return ":11434" in base_url


def _get_provider_base_url(provider: str, base_url: Optional[str]) -> Optional[str]:
    """Resolve the base URL for a provider, using known defaults if not provided."""
    if base_url:
        return base_url
    return _PROVIDER_BASE_URLS.get(provider)


def _has_no_address(config: LLMValidationRequest) -> bool:
    """True when nothing says where this provider is. Asked anyway, the SDK takes its key to api.openai.com."""
    return config.provider not in _NEEDS_NO_ADDRESS and not _get_provider_base_url(config.provider, config.base_url)


async def _validate_openai_compatible(config: LLMValidationRequest) -> LLMValidationResponse:
    """Validate OpenAI-compatible API connection."""
    from openai import AsyncOpenAI

    from ciris_engine.logic.services.runtime.llm_service.service import (
        build_request_extra_body,
        is_reasoning_mandatory_error,
        note_reasoning_mandatory,
    )

    # Build client configuration
    client_kwargs: Dict[str, Any] = {"api_key": config.api_key or "local", "max_retries": 0}

    # Resolve base URL using provider defaults
    resolved_base_url = _get_provider_base_url(config.provider, config.base_url)
    if resolved_base_url:
        client_kwargs["base_url"] = resolved_base_url

    logger.info(f"[VALIDATE_LLM] Creating OpenAI client with base_url: {client_kwargs.get('base_url', 'default')}")

    client = AsyncOpenAI(**client_kwargs)
    model_to_test = config.model or ""  # unreachable empty: _validate_llm_connection refuses first

    # SAME request shaping as the pipeline (CIRISAgent Lane A). Validating with a
    # bare completion asked the provider a different question than the agent will
    # actually ask, so setup could bless a configuration the pipeline then
    # refused. With zero-data-retention that gap inverts the guarantee: omitting
    # the policy makes validation MORE likely to succeed, so a privacy-
    # constrained user would be told their setup works precisely because the
    # check dropped the constraint they asked for.
    extra_body = build_request_extra_body(
        resolved_base_url or "",
        model_to_test,
        require_zero_data_retention=config.require_zero_data_retention,
    )

    # Try max_tokens first, fall back to max_completion_tokens for reasoning models
    try:
        await client.chat.completions.create(
            model=model_to_test,
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=1,
            extra_body=extra_body,
        )
    except Exception as token_err:
        error_str = str(token_err).lower()
        if is_reasoning_mandatory_error(token_err) and note_reasoning_mandatory(model_to_test):
            # The pipeline makes the same fallback, so test what it will send.
            logger.info("[VALIDATE_LLM] Model cannot turn reasoning off; retrying with the least it accepts")
            extra_body = build_request_extra_body(
                resolved_base_url or "",
                model_to_test,
                require_zero_data_retention=config.require_zero_data_retention,
            )
            await client.chat.completions.create(
                model=model_to_test,
                messages=[{"role": "user", "content": "Hi"}],
                max_tokens=1,
                extra_body=extra_body,
            )
        elif "max_tokens" in error_str and "max_completion_tokens" in error_str:
            logger.info("[VALIDATE_LLM] Model requires max_completion_tokens, retrying...")
            await client.chat.completions.create(
                model=model_to_test,
                messages=[{"role": "user", "content": "Hi"}],
                max_completion_tokens=1,
                extra_body=extra_body,
            )
        else:
            raise

    logger.info(f"[VALIDATE_LLM] SUCCESS! Test completion worked with model: {model_to_test}")
    return LLMValidationResponse(
        valid=True,
        message=f"Connection successful! Model '{model_to_test}' is available.",
        error=None,
    )


async def _validate_anthropic_over_https(config: LLMValidationRequest) -> LLMValidationResponse:
    """Validate a key and model with GET /v1/models/{id}, for builds without the SDK (iOS, #1298).

    It answers the same two questions as a one-token completion (is the key good,
    does this key see this model) without spending a token.
    """
    from ciris_engine.logic.services.runtime.llm_service.anthropic_http import AnthropicHTTPClient

    model_to_test = config.model or ""
    client = AnthropicHTTPClient(config.api_key or "", timeout=30.0)
    try:
        logger.info("[VALIDATE_LLM] Anthropic SDK not on this build; validating over HTTPS")
        await client.retrieve_model(model_to_test)
        return LLMValidationResponse(
            valid=True,
            message=f"Connection successful! Model '{model_to_test}' is available.",
            error=None,
        )
    except Exception as e:
        _log_failure("Anthropic HTTPS check", e, config)
        return _classify_llm_connection_error(e, _ANTHROPIC_HOST)
    finally:
        await client.aclose()


async def _validate_anthropic_connection(config: LLMValidationRequest) -> LLMValidationResponse:
    """Validate Anthropic API connection using native SDK."""
    try:
        import anthropic

        logger.info("[VALIDATE_LLM] Using Anthropic SDK for validation")
        client = anthropic.AsyncAnthropic(api_key=config.api_key, max_retries=0)

        # Try a minimal completion
        model_to_test = config.model or ""  # unreachable empty: _validate_llm_connection refuses first
        from ciris_engine.logic.services.runtime.llm_service.anthropic_http import claude_reasoning_off

        await client.messages.create(
            model=model_to_test,
            max_tokens=1,
            messages=[{"role": "user", "content": "Hi"}],
            # Same reasoning-off request the pipeline sends, so validation asks
            # the provider the same question the real call will.
            extra_body=claude_reasoning_off(model_to_test),
        )  # Validation only - response not needed
        logger.info(f"[VALIDATE_LLM] SUCCESS! Anthropic test completion worked with model: {model_to_test}")
        return LLMValidationResponse(
            valid=True,
            message=f"Connection successful! Model '{model_to_test}' is available.",
            error=None,
        )
    except ImportError:
        return await _validate_anthropic_over_https(config)
    except Exception as e:
        _log_failure("Anthropic API call", e, config)
        return _classify_llm_connection_error(e, _ANTHROPIC_HOST)


async def _validate_google_connection(config: LLMValidationRequest) -> LLMValidationResponse:
    """Validate Google AI (Gemini) connection using OpenAI-compatible endpoint."""
    try:
        from openai import AsyncOpenAI

        # Google's OpenAI-compatible endpoint
        base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
        logger.info(f"[VALIDATE_LLM] Using Google OpenAI-compatible endpoint: {base_url}")

        client = AsyncOpenAI(api_key=config.api_key, base_url=base_url, max_retries=0)

        # Try a minimal completion
        model_to_test = config.model or ""  # unreachable empty: _validate_llm_connection refuses first
        await client.chat.completions.create(
            model=model_to_test,
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=1,
        )  # Validation only - response not needed
        logger.info(f"[VALIDATE_LLM] SUCCESS! Google test completion worked with model: {model_to_test}")
        return LLMValidationResponse(
            valid=True,
            message=f"Connection successful! Model '{model_to_test}' is available.",
            error=None,
        )
    except Exception as e:
        _log_failure("Google API call", e, config)
        return _classify_llm_connection_error(e, f"https://{_GOOGLE_HOST}")


def _target_url(config: LLMValidationRequest) -> str:
    """The URL (or bare host) a validation of ``config`` calls."""
    if config.provider == "anthropic":
        return _ANTHROPIC_HOST
    if config.provider == "google":
        return _GOOGLE_HOST
    return _get_provider_base_url(config.provider, config.base_url) or "https://api.openai.com/v1"


def _is_own_server(config: LLMValidationRequest) -> bool:
    """True for a server the person runs: a local provider, or a loopback, private-range or ``.local`` address."""
    if config.provider in _KEYLESS_PROVIDERS:
        return True
    url = _target_url(config)
    if is_loopback_endpoint(url):
        return True
    host = urlsplit(url if "://" in url else f"//{url}").hostname or ""
    if host.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


async def _ask_provider(config: LLMValidationRequest) -> LLMValidationResponse:
    """The one real call, by provider."""
    if config.provider == "anthropic":
        return await _validate_anthropic_connection(config)
    if config.provider == "google":
        return await _validate_google_connection(config)
    return await _validate_openai_compatible(config)


def _check_before_calling(config: LLMValidationRequest) -> Optional[LLMValidationResponse]:
    """An answer that needs no call, or None when the provider has to be asked."""
    # On-device inference has no remote endpoint to probe — the
    # capability probe in the mobile adapter is the real validation
    # step. Returning success here matches the mobile client's
    # short-circuit for `mobile_local` and prevents the backend from
    # trying to hit a non-existent endpoint with OpenAI defaults.
    if config.provider == "mobile_local":
        logger.info("[VALIDATE_LLM] mobile_local: on-device inference, skipping remote probe")
        return LLMValidationResponse(
            valid=True,
            message="On-device inference — no remote endpoint to validate",
            error=None,
            reason=LLMValidationReason.VALID,
            model=config.model,
        )

    # NO MODEL, NO VALIDATION. The fallbacks this replaces substituted a
    # per-provider guess (an OpenAI 3.5-era model, a Claude, a Gemini) and posted it
    # as though the user had chosen it. Same class as CIRISAgent#1078, on
    # the setup path. Two ways that answered falsely: on providers that DO
    # serve the guess (OpenAI, OpenRouter) it returned 200 and the wizard
    # said "Connection successful!" for a model the user never picked and
    # the catalogue marks incompatible; on providers that do not, the 404
    # was blamed on the network. A validation is a statement about the
    # user's ACTUAL configuration or it is nothing.
    if not (config.model or "").strip():
        return LLMValidationResponse(
            valid=False,
            message="No model selected",
            error=(
                "Select a model before validating. List the provider's models first — "
                "validation tests the exact provider + key + model you will run with, "
                "so there is nothing meaningful to test until a model is chosen."
            ),
            reason=LLMValidationReason.MODEL_NOT_FOUND,
        )

    api_key_error = _validate_api_key_for_provider(config)
    if api_key_error:
        logger.warning(f"[VALIDATE_LLM] API key validation FAILED: {api_key_error.error}")
        return api_key_error
    logger.info("[VALIDATE_LLM] API key format validation passed")

    # The runtime answers with the mock whatever provider the wizard names, so the
    # mock is what there is to validate. After the checks above on purpose: a mock
    # run still finds a wizard that sends no key or no model.
    if is_mock_llm_active():
        logger.info("[VALIDATE_LLM] mock LLM active: the provider is not called")
        return LLMValidationResponse(
            valid=True,
            message="Mock LLM is active; the provider was not called",
            error=None,
            reason=LLMValidationReason.VALID,
            model=MOCK_MODEL_NAME,
        )
    if _has_no_address(config):
        return LLMValidationResponse(
            valid=False, message="Address missing", error=_NO_ADDRESS, reason=LLMValidationReason.OTHER
        )
    return None


async def _validate_llm_connection(config: LLMValidationRequest) -> LLMValidationResponse:
    """Validate LLM configuration by attempting a connection, within a fixed bound."""
    _log_validation_start(config)

    early = _check_before_calling(config)
    if early is not None:
        return early

    bound = _VALIDATE_LOCAL_BOUND_S if _is_own_server(config) else _VALIDATE_HOSTED_BOUND_S
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(_ask_provider(config), timeout=bound)
    except asyncio.TimeoutError:
        logger.error("[VALIDATE_LLM] no answer within %.0f s", bound)
        result = LLMValidationResponse(
            valid=False,
            message="Connection timeout",
            error="The provider did not answer in time. Check the endpoint URL and your network.",
            reason=LLMValidationReason.NOT_REACHABLE,
            detail=f"no answer in {bound:.0f} s",
            host=_host_of(_target_url(config)),
        )
    except Exception as e:
        _log_failure("API call", e, config)
        result = _classify_llm_connection_error(e, config.base_url)
        if result.reason is LLMValidationReason.NOT_REACHABLE:
            result = result.model_copy(update={"host": _host_of(_target_url(config))})

    waited = time.monotonic() - started
    update: Dict[str, object] = {
        "error": _without_key(result.error, config.api_key),
        "detail": _without_key(result.detail, config.api_key),
        "waited_s": round(waited),  # whole seconds, both: the app reads integers, and one decimal fails the answer
        "bound_s": round(bound),
    }
    if result.valid:
        update.update(reason=LLMValidationReason.VALID, model=config.model)
    result = result.model_copy(update=update)
    logger.info(
        "[VALIDATE_LLM] done: valid=%s reason=%s in %.1f s",
        result.valid,
        result.reason.value if result.reason else None,
        waited,
    )
    return result


# =============================================================================
# LIVE MODEL LISTING HELPER FUNCTIONS
# =============================================================================


async def _list_models_openai_compatible(api_key: str, base_url: Optional[str]) -> List[LiveModelInfo]:
    """Query models from an OpenAI-compatible API endpoint."""
    ids = await asyncio.wait_for(
        list_model_ids(SDK_OPENAI, api_key, base_url, timeout=_LIST_MODELS_TIMEOUT),
        timeout=_LIST_MODELS_TIMEOUT,
    )
    return [LiveModelInfo(id=i, display_name=i, source="live") for i in ids]


async def _list_models_anthropic(api_key: str) -> List[LiveModelInfo]:
    """Query models from the Anthropic API using the native SDK."""
    ids = await asyncio.wait_for(
        list_model_ids(SDK_ANTHROPIC, api_key, timeout=_LIST_MODELS_TIMEOUT),
        timeout=_LIST_MODELS_TIMEOUT,
    )
    return [LiveModelInfo(id=i, display_name=i, source="live") for i in ids]


async def _list_models_google(api_key: str) -> List[LiveModelInfo]:
    """Query models from Google AI using the google-genai SDK."""
    ids = await asyncio.wait_for(
        list_model_ids(SDK_GOOGLE, api_key, timeout=_LIST_MODELS_TIMEOUT),
        timeout=_LIST_MODELS_TIMEOUT,
    )
    return [LiveModelInfo(id=i, display_name=i, source="live") for i in ids]


async def _list_models_ollama(base_url: str) -> List[LiveModelInfo]:
    """Query models from an Ollama instance via /api/tags."""
    from urllib.parse import urlparse

    import httpx

    # Validate and sanitize the URL to prevent injection
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Ollama URL must use http or https scheme")

    # Reconstruct a safe URL from parsed components
    safe_base = f"{parsed.scheme}://{parsed.netloc}"

    async with httpx.AsyncClient(timeout=_LIST_MODELS_TIMEOUT, verify=shared_ssl_context()) as client:
        response = await client.get(f"{safe_base}/api/tags")
        response.raise_for_status()
        data = response.json()

    result: List[LiveModelInfo] = []
    for model in data.get("models", []):
        model_name = model.get("name", "")
        result.append(LiveModelInfo(id=model_name, display_name=model_name, source="live"))
    return result


def _annotate_models_with_capabilities(models: List[LiveModelInfo], provider_id: str) -> List[LiveModelInfo]:
    """Cross-reference live models with MODEL_CAPABILITIES.json for CIRIS compatibility.

    Returns a new list of annotated models. Models found in the capabilities DB
    are enriched with compatibility info; unknown models are passed through unchanged.
    """
    try:
        config = get_model_capabilities()
    except Exception:
        return list(models)

    provider_models = config.get_provider_models(provider_id)
    if provider_models is None:
        return list(models)

    annotated: List[LiveModelInfo] = []
    for model in models:
        known_info = provider_models.get(model.id)
        if known_info is not None:
            annotated.append(
                LiveModelInfo(
                    id=model.id,
                    display_name=known_info.display_name,
                    ciris_compatible=known_info.ciris_compatible,
                    ciris_recommended=known_info.ciris_recommended,
                    tier=known_info.tier,
                    capabilities=known_info.capabilities,
                    context_window=known_info.context_window,
                    notes=known_info.notes or known_info.rejection_reason,
                    source="both",
                )
            )
        else:
            annotated.append(model)

    return annotated


def _sort_models(models: List[LiveModelInfo]) -> List[LiveModelInfo]:
    """Sort models: recommended first, then compatible, unknown, incompatible."""

    def sort_key(m: LiveModelInfo) -> tuple[int, str]:
        if m.ciris_recommended:
            priority = 0
        elif m.ciris_compatible is True:
            priority = 1
        elif m.ciris_compatible is None:
            priority = 2
        else:
            priority = 3
        return (priority, m.display_name.lower())

    return sorted(models, key=sort_key)


def _get_static_fallback_models(provider_id: str) -> List[LiveModelInfo]:
    """Load models from MODEL_CAPABILITIES.json as a static fallback."""
    try:
        config = get_model_capabilities()
    except Exception:
        return []

    provider_models = config.get_provider_models(provider_id)
    if provider_models is None:
        return []

    result: List[LiveModelInfo] = []
    for model_id, info in provider_models.items():
        result.append(
            LiveModelInfo(
                id=model_id,
                display_name=info.display_name,
                ciris_compatible=info.ciris_compatible,
                ciris_recommended=info.ciris_recommended,
                tier=info.tier,
                capabilities=info.capabilities,
                context_window=info.context_window,
                notes=info.notes or info.rejection_reason,
                source="static",
            )
        )
    return result


def _build_fallback_response(provider_id: str, error_msg: str) -> ListModelsResponse:
    """Build a response from static capabilities data when live query fails."""
    fallback_models = _get_static_fallback_models(provider_id)
    sorted_models = _sort_models(fallback_models)
    return ListModelsResponse(
        provider=provider_id,
        models=sorted_models,
        total_count=len(sorted_models),
        source="static",
        error=f"Live query failed: {error_msg}. Showing cached model data.",
    )


async def _fetch_live_models(config: LLMValidationRequest) -> List[LiveModelInfo]:
    """Dispatch to provider-specific model listing function."""
    if config.provider == "anthropic":
        return await _list_models_anthropic(config.api_key)
    if config.provider == "google":
        return await _list_models_google(config.api_key)
    if config.provider == "local" and _detect_ollama(config.base_url):
        return await _list_models_ollama(config.base_url or "http://localhost:11434")

    resolved_url = _get_provider_base_url(config.provider, config.base_url)
    return await _list_models_openai_compatible(config.api_key, resolved_url)


async def _list_models_for_provider(config: LLMValidationRequest) -> ListModelsResponse:
    """Query provider for models and annotate with CIRIS compatibility."""
    if is_mock_llm_active():
        mock = LiveModelInfo(id=MOCK_MODEL_NAME, display_name="Mock model", notes="The mock LLM is active")
        return ListModelsResponse(provider=config.provider, models=[mock], total_count=1, source="live")

    # Validate API key first (reuse existing helper)
    api_key_error = _validate_api_key_for_provider(config)
    if api_key_error and config.provider != "local":
        return _build_fallback_response(config.provider, api_key_error.error or "Invalid API key")
    if _has_no_address(config):
        return _build_fallback_response(config.provider, _NO_ADDRESS)

    try:
        live_models = await _fetch_live_models(config)
    except asyncio.TimeoutError:
        # Named separately because the remedy differs: nothing is misconfigured,
        # the catalogue just did not arrive in time. Told apart from a broken
        # provider, this is a retry; lumped in with one, it is a support ticket.
        logger.warning(
            "[LIST_MODELS] provider=%s url=%s TIMED OUT after %.0fs listing models — "
            "showing cached data. Raise CIRIS_LIST_MODELS_TIMEOUT_SECONDS if this recurs.",
            sanitize_for_log(config.provider),
            sanitize_for_log(_get_provider_base_url(config.provider, config.base_url) or "default"),
            _LIST_MODELS_TIMEOUT,
        )
        return _build_fallback_response(
            config.provider,
            f"timed out after {_LIST_MODELS_TIMEOUT:.0f}s",
        )
    except Exception as e:
        # LOG THE EXCEPTION. The previous version logged only that something went
        # wrong, so seven consecutive failures in a real user's log said nothing
        # about why — and the wizard then presented cached models as though they
        # had been confirmed against their key. A fallback nobody can diagnose is
        # worse than an error, because it looks like success.
        logger.warning(
            "[LIST_MODELS] provider=%s url=%s live query FAILED (%s): %s — showing cached data",
            sanitize_for_log(config.provider),
            sanitize_for_log(_get_provider_base_url(config.provider, config.base_url) or "default"),
            type(e).__name__,
            sanitize_for_log(str(e)[:300]),
            exc_info=True,
        )
        return _build_fallback_response(config.provider, f"{type(e).__name__}: {e}")

    annotated = _annotate_models_with_capabilities(live_models, config.provider)
    sorted_models = _sort_models(annotated)

    return ListModelsResponse(
        provider=config.provider,
        models=sorted_models,
        total_count=len(sorted_models),
        source="live",
    )
