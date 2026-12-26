"""Multi-Provider LLM Service with Circuit Breaker Integration.

Supports native SDKs for:
- OpenAI (GPT models)
- Anthropic (Claude models)
- Google (Gemini models)
"""

import json
import logging
import os
import re
import sys
import time
from enum import Enum
from json import JSONDecodeError
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    ClassVar,
    Dict,
    List,
    NoReturn,
    Optional,
    Sequence,
    Set,
    Tuple,
    Type,
    Union,
    cast,
)
from urllib.parse import urlparse

import httpx
import instructor
from openai import (
    APIConnectionError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt


class LLMProvider(str, Enum):
    """Supported LLM providers."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    OPENAI_COMPATIBLE = "openai_compatible"  # For OpenRouter, Groq, Together, etc.


from ciris_engine.config.ciris_services import is_ciris_proxy_url
from ciris_engine.logic.config.llm_addresses import KEY_OWNERS, address_for, provider_key
from ciris_engine.logic.config.llm_budget import LOCAL_PROVIDER_IDS, classify_provider, resolve_budget
from ciris_engine.logic.registries.circuit_breaker import CircuitBreaker, CircuitBreakerConfig, CircuitBreakerError
from ciris_engine.logic.services.base_service import BaseService
from ciris_engine.logic.utils.mock_llm_guard import MOCK_MODEL_NAME, mark_mock_llm_active
from ciris_engine.logic.utils.tls_context import shared_ssl_context
from ciris_engine.protocols.services import LLMService as LLMServiceProtocol
from ciris_engine.protocols.services.graph.telemetry import TelemetryServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.protocols.services.runtime.llm import MessageDict
from ciris_engine.schemas.config.llm_budget import ProviderClass
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.protocols_core import LLMStatus, LLMUsageStatistics
from ciris_engine.schemas.runtime.resources import LLMCallSampling, ResourceUsage
from ciris_engine.schemas.services.capabilities import LLMCapabilities
from ciris_engine.schemas.services.core import ServiceCapabilities
from ciris_engine.schemas.services.llm import (
    EndpointStats,
    ExtractedJSONData,
    JSONExtractionResult,
    LLMErrorContext,
    LLMRequestMetadata,
    MultiEndpointStatus,
    OpenRouterProviderConfig,
    RetryState,
)

from .pricing_calculator import LLMPricingCalculator
from .provider_limits import (
    ProviderLimitError,
    ProviderLimitFault,
    ProviderLimitFaultCode,
    budget_identity,
    provider_limit_fault,
)


def _coalesce_consecutive_roles(messages: List[MessageDict]) -> List[MessageDict]:
    """Merge consecutive messages that share a role.

    Some strict OpenAI-compatible providers (DeepInfra) reject multiple system
    messages with HTTP 400 even when they appear at the start. Merging
    consecutive same-role messages is semantically equivalent and makes CIRIS
    portable across lenient and strict providers. Multimodal content (lists)
    is preserved by concatenation; string content is joined with a blank line.
    """
    if not messages:
        return messages
    out: List[MessageDict] = []
    for msg in messages:
        if out and out[-1].get("role") == msg.get("role"):
            prev_content = out[-1].get("content")
            curr_content = msg.get("content")
            merged: Any
            # If either side is a list (multimodal), concatenate as a list;
            # otherwise join strings with a blank line.
            if isinstance(prev_content, list) or isinstance(curr_content, list):
                prev_list = (
                    prev_content if isinstance(prev_content, list) else [{"type": "text", "text": str(prev_content)}]
                )
                curr_list = (
                    curr_content if isinstance(curr_content, list) else [{"type": "text", "text": str(curr_content)}]
                )
                merged = prev_list + curr_list
            else:
                merged = f"{prev_content}\n\n{curr_content}"
            out[-1] = cast(MessageDict, {**out[-1], "content": merged})
        else:
            out.append(cast(MessageDict, dict(msg)))
    return out


def _build_ciris_proxy_metadata(
    task_id: Optional[str],
    thought_id: Optional[str],
    retry_state: RetryState,
    resp_model_name: str,
) -> LLMRequestMetadata:
    """Build metadata for CIRIS proxy requests.

    Args:
        task_id: Task ID for billing (required for CIRIS proxy)
        thought_id: Optional thought ID for tracing
        retry_state: State tracking retry count/error/request_id
        resp_model_name: Name of the response model for logging

    Returns:
        LLMRequestMetadata with interaction_id and retry info

    Raises:
        RuntimeError: If task_id is None (required for billing)
    """
    import hashlib
    import uuid

    if not task_id:
        raise RuntimeError(
            f"BILLING BUG: task_id is required for CIRIS proxy but was None "
            f"(thought_id={thought_id}, model={resp_model_name})"
        )
    interaction_id = hashlib.sha256(task_id.encode()).hexdigest()[:32]

    if retry_state.count > 0:
        logger.info(
            f"[LLM_RETRY] attempt={retry_state.count} "
            f"prev_error={retry_state.previous_error} "
            f"interaction_id={interaction_id}"
        )
        return LLMRequestMetadata(
            interaction_id=interaction_id,
            retry_count=retry_state.count,
            previous_error=retry_state.previous_error,
            original_request_id=retry_state.original_request_id,
        )
    else:
        request_id = uuid.uuid4().hex[:12]
        retry_state.original_request_id = request_id
        logger.info(
            f"[LLM_REQUEST] interaction_id={interaction_id} "
            f"request_id={request_id} "
            f"thought_id={thought_id} model={resp_model_name}"
        )
        return LLMRequestMetadata(
            interaction_id=interaction_id,
            original_request_id=request_id,
        )


#: OpenRouter models (lower-cased ids) that refused ``reasoning.enabled=false``
#: with "Reasoning is mandatory for this endpoint". Process-wide and learned on
#: the first refusal, so each such model costs one failed call per process.
_REASONING_MANDATORY_MODELS: Set[str] = set()

#: The least reasoning OpenRouter accepts from a model that cannot turn it off:
#: the lowest effort, and the reasoning left out of the reply. Eric, 2026-11-13:
#: "We have to suppress all reasoning ... as much as possible". Measured on
#: anthropic/claude-sonnet-5.5: enabled=false and effort=none are refused;
#: effort=minimal with exclude is accepted (0 reasoning tokens, ~1 s).
_OPENROUTER_MINIMAL_REASONING: Dict[str, Any] = {"reasoning": {"effort": "minimal", "exclude": True}}


def is_reasoning_mandatory_error(error: BaseException) -> bool:
    """True for a provider's refusal to turn reasoning off."""
    return "reasoning is mandatory" in str(error).lower()


def note_reasoning_mandatory(model_name: str) -> bool:
    """Record that ``model_name`` refuses reasoning-off. True if newly recorded."""
    key = (model_name or "").lower()
    if not key or key in _REASONING_MANDATORY_MODELS:
        return False
    _REASONING_MANDATORY_MODELS.add(key)
    logger.warning(
        "[LLM_REASONING_MANDATORY] model=%s refuses reasoning off; from now on it is asked for the "
        "least reasoning it accepts (%s)",
        model_name,
        _OPENROUTER_MINIMAL_REASONING["reasoning"],
    )
    return True


def build_request_extra_body(
    base_url: str,
    model_name: str,
    *,
    require_zero_data_retention: bool = True,
) -> Dict[str, Any]:
    """The ``extra_body`` an outbound completion carries, for ANY caller.

    One definition, two callers: the pipeline builds on top of this, and setup
    validation now sends the same thing. That shared-ness is the point, not an
    optimisation.

    The setup wizard previously constructed a bare ``AsyncOpenAI`` and sent a
    plain completion — no reasoning-off extras, and no data policy. So it could
    report "Connection successful!" for a configuration the pipeline would then
    refuse, because the two were not asking the provider the same question. With
    zero-data-retention that divergence is worse than confusing: validation would
    succeed precisely BECAUSE it omitted the guardrail the real request carries,
    telling a user their privacy-constrained setup works when it does not.

    Callers with extra per-request context (the CIRIS proxy's task/thought
    metadata) add it on top; they do not fork this.
    """
    extra_body: Dict[str, Any] = OpenAICompatibleClient._build_reasoning_off_extras(base_url, model_name or "")

    if "openrouter.ai" in base_url:
        provider_config = _build_openrouter_provider_config(require_zero_data_retention=require_zero_data_retention)
        if provider_config.order or provider_config.ignore or provider_config.data_collection:
            extra_body["provider"] = provider_config.model_dump(exclude_defaults=True, exclude_none=True)

    return extra_body


def _build_openrouter_provider_config(require_zero_data_retention: bool = True) -> OpenRouterProviderConfig:
    """Build provider config for OpenRouter requests.

    Args:
        require_zero_data_retention: when True, ask OpenRouter to route only to
            providers that do not retain or train on the request. Passed IN by
            the caller from configuration rather than read from a constant here,
            because a retention policy the user cannot see or change is the
            defect this parameter exists to remove.

    Environment variables:
        OPENROUTER_PROVIDER_ORDER: comma-separated preferred providers
        OPENROUTER_IGNORE_PROVIDERS: comma-separated providers to skip

    Returns:
        OpenRouterProviderConfig with routing preferences and the data policy
    """
    order: List[str] = []
    ignore: List[str] = []

    provider_order = os.environ.get("OPENROUTER_PROVIDER_ORDER", "")
    if provider_order:
        order = [p.strip() for p in provider_order.split(",") if p.strip()]

    ignore_providers = os.environ.get("OPENROUTER_IGNORE_PROVIDERS", "")
    if ignore_providers:
        ignore = [p.strip() for p in ignore_providers.split(",") if p.strip()]

    config = OpenRouterProviderConfig(
        order=order,
        ignore=ignore,
        data_collection="deny" if require_zero_data_retention else None,
    )
    if order or ignore or config.data_collection:
        logger.info(
            f"[OPENROUTER] Using provider config: order={order}, ignore={ignore}, "
            f"data_collection={config.data_collection}"
        )

    return config


def _try_recover_missing_brace(exc: Exception, resp_model: Type[BaseModel]) -> Optional[Tuple[BaseModel, Any]]:
    """Recover from the Llama-family JSON-mode dropped-prefix bug: model
    emits a JSON body that's missing its leading characters. Two distinct
    variants observed on `meta-llama/llama-4-scout` via OpenRouter
    (instructor JSON mode), both Groq and other backend routings:

      Variant 1 — drops just the leading `{`:
        ``"selected_action": "speak", "speak_content": "...", ...}``
        Recovery: prepend ``{``.

      Variant 2 — drops both `{` and the opening `"`:
        ``selected_action": "speak", "reasoning": "...", ...}``
        Recovery: prepend ``{"``.

    Empirical: on a 20-call ASPDMA sweep against scout (capture-replay,
    JSON mode), variant 2 was 12/17 failures and variant 1 was 2/17 —
    handling only variant 1 leaves the bulk of the production failure
    rate uncovered.

    The closing `}` is usually present in both cases. Bypasses the entire
    failure cascade that otherwise opens the circuit breaker.

    Returns (parsed_model, completion) on successful recovery, None when
    the exception isn't this specific bug pattern (so the caller re-raises).
    """
    import re as _re

    last = getattr(exc, "last_completion", None)
    if last is None:
        return None
    try:
        content = last.choices[0].message.content
    except Exception:
        return None
    if not content or not isinstance(content, str):
        return None

    stripped = content.lstrip()
    if stripped.startswith("{"):
        # Already valid-shaped — different bug, not ours to fix here.
        return None

    # Try the two known dropped-prefix shapes in order. Each candidate
    # is validated against the schema; first one that parses wins. The
    # leading-whitespace tolerance comes from `lstrip()` above, so we
    # only need to reason about the first non-whitespace bytes.
    candidates: list[str] = []
    if _re.match(r'^"\w+"\s*:', stripped):
        # Variant 1: dropped just `{`. Prepend onto raw content (NOT
        # stripped) so the JSON parser sees the original leading
        # whitespace, which keeps line/column numbers in error messages
        # meaningful.
        candidates.append("{" + content)
    elif _re.match(r'^\w+"\s*:', stripped):
        # Variant 2: dropped both `{` and the opening `"` of the first
        # key. Prepend `{"` directly onto stripped content (the raw
        # leading whitespace doesn't help here — we're inserting two
        # synthetic chars where the model started its key, not where
        # the brace would have been).
        candidates.append('{"' + stripped)
    else:
        return None

    for candidate in candidates:
        try:
            parsed = resp_model.model_validate_json(candidate)
        except Exception:
            continue
        return parsed, last

    return None


def _count_images_in_content(content: Any) -> Tuple[int, int]:
    """Count images and their size in a message content block.

    Returns:
        Tuple of (image_count, total_bytes)
    """
    if not isinstance(content, list):
        return 0, 0

    count = 0
    total_bytes = 0
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image_url":
            count += 1
            url = block.get("image_url", {}).get("url", "")
            if url.startswith("data:image"):
                total_bytes += len(url)
    return count, total_bytes


def _log_multimodal_content(
    msg_list: List[MessageDict],
    model_name: str,
    thought_id: Optional[str],
    resp_model_name: str,
) -> int:
    """Log details about multimodal (vision) content in messages."""
    image_count = 0
    total_image_bytes = 0

    for msg in msg_list:
        count, size = _count_images_in_content(msg.get("content", ""))
        image_count += count
        total_image_bytes += size

    if image_count > 0:
        logger.info(
            f"[VISION_DEBUG] Sending to proxy: model={model_name}, "
            f"images={image_count}, image_data_bytes={total_image_bytes}, "
            f"thought_id={thought_id}, response_model={resp_model_name}"
        )

    return image_count


def _handle_instructor_retry_exception(
    error: Exception,
    error_context: LLMErrorContext,
    circuit_breaker: "CircuitBreaker",
) -> None:
    """Handle InstructorRetryException with detailed error categorization.

    This function categorizes the error, logs appropriate messages, and raises
    the appropriate exception type. It always raises an exception.

    Args:
        error: The InstructorRetryException
        error_context: Context with model, provider, response_model, etc.
        circuit_breaker: The circuit breaker instance for recording failures

    Raises:
        RuntimeError: For most error types
        TimeoutError: For timeout errors
    """
    error_str = str(error).lower()
    full_error = str(error)

    # EVERY FAILURE MUST REACH THE LOG, NAMING THE PROVIDER AND THE MODEL.
    #
    # CIRISAgent#1066. Of the branches below, only the rate-limit one logged.
    # The rest raised a RuntimeError and nothing else, so a user whose agent was
    # visibly failing sent us a `latest.log` containing ZERO error lines — no
    # exception, no provider message, no circuit-breaker trip. He was told to
    # check an API key that was fine; the real fault was a model name his
    # provider does not serve (#1062), which the provider had said plainly in a
    # response nobody recorded.
    #
    # 2.9.23 promised "if it does not work, the console and logs will tell you
    # why". This is the one line that makes that true for LLM calls: WHICH model,
    # at WHICH provider, and what the provider actually said. Logged once here,
    # before the branch, so no future branch can be added that stays silent.
    logger.error(
        "LLM call FAILED — model=%s provider=%s response_model=%s breaker=%s consecutive_failures=%d%s\n  provider said: %s",
        error_context.model,
        error_context.provider,
        error_context.response_model,
        error_context.circuit_breaker_state,
        error_context.consecutive_failures,
        f" thought={error_context.thought_id}" if error_context.thought_id else "",
        full_error[:600],
    )

    # Check for rate limit first - DON'T record as circuit breaker failure
    is_rate_limit = (
        ERROR_PATTERN_RATE_LIMIT in error_str
        or ERROR_PATTERN_429 in error_str
        or ERROR_PATTERN_RATE_LIMIT_UNDERSCORE in error_str
    )

    if not is_rate_limit:
        circuit_breaker.record_failure()

    # Schema validation errors
    if _is_validation_error(error_str):
        _log_instructor_error(
            "SCHEMA VALIDATION", error_context, full_error, extra=f"Expected Schema: {error_context.response_model}"
        )
        raise RuntimeError(
            f"LLM response validation failed for {error_context.response_model} - "
            "circuit breaker activated for failover"
        ) from error

    # Timeout errors
    if _is_timeout_error(error_str):
        _log_instructor_error("TIMEOUT", error_context, full_error, extra="Request exceeded timeout")
        raise TimeoutError("LLM API timeout") from error

    # Service unavailable / 503 errors
    if _is_service_unavailable_error(error_str):
        _log_instructor_error("SERVICE UNAVAILABLE (503)", error_context, full_error)
        raise RuntimeError("LLM service unavailable (503) - circuit breaker activated for failover") from error

    # Rate limit / 429 errors
    if is_rate_limit:
        logger.warning(
            f"LLM RATE LIMIT (429) - Provider quota exceeded (NOT counting as CB failure).\n"
            f"  Model: {error_context.model}\n"
            f"  Provider: {error_context.provider}\n"
            f"  CB State: {error_context.circuit_breaker_state} "
            f"(not incrementing - rate limits are transient)\n"
            f"  Error: {full_error[:300]}"
        )
        raise RuntimeError("LLM rate limit exceeded (429) - will be retried by LLM bus") from error

    # Context length / token limit exceeded errors
    if _is_context_length_error(error_str):
        _log_instructor_error("CONTEXT_LENGTH_EXCEEDED", error_context, full_error)
        raise RuntimeError("CONTEXT_LENGTH_EXCEEDED: Input too long - reduce message history or context") from error

    # Content filtering / guardrail errors
    if _is_content_filter_error(error_str):
        _log_instructor_error("CONTENT FILTER / GUARDRAIL", error_context, full_error)
        raise RuntimeError("LLM content filter triggered - circuit breaker activated for failover") from error

    # Generic instructor error
    _log_instructor_error("INSTRUCTOR ERROR", error_context, full_error, extra=f"Error Type: {type(error).__name__}")
    raise RuntimeError("LLM API call failed - circuit breaker activated for failover") from error


def _is_context_length_error(error_str: str) -> bool:
    """Check if error string indicates a context length exceeded error.

    Catches both context-window overruns ("context_length", "maximum context")
    AND output-budget overruns where the agent passed a max_tokens larger
    than the provider accepts. The latter shows up in two phrasings:
      - "max_tokens must not exceed N"            (some providers)
      - "max_tokens must be less than or equal to N"  (Groq llama-4 family)
    Both indicate the same fix: shrink the request budget.
    """
    # "input too long" is Anthropic's wording for an over-long prompt (#1247:
    # "Input too long: 55321 input tokens, limit is 32768"). Unrecognised, it
    # read as UNKNOWN, which is retried since 2.22.0; a re-send cannot shrink it.
    context_patterns = [
        "context_length",
        "maximum context",
        "context length",
        "token limit",
        "too many tokens",
        "input too long",
    ]
    if any(pattern in error_str for pattern in context_patterns):
        return True
    # Generic "max_tokens ... exceed" (most providers)
    if "max_tokens" in error_str and "exceed" in error_str:
        return True
    # Groq-specific "max_tokens must be less than or equal to N" — same
    # remediation applies (reduce per-call max_tokens), so categorize as
    # CONTEXT_LENGTH_EXCEEDED for downstream remediation lookup.
    if "max_tokens" in error_str and ("less than or equal to" in error_str or "must be" in error_str):
        return True
    return False


def _is_validation_error(error_str: str) -> bool:
    """Check if error string indicates a validation error."""
    return "validation" in error_str or "validationerror" in error_str


def _is_timeout_error(error_str: str) -> bool:
    """Check if error string indicates a timeout error."""
    return "timed out" in error_str or "timeout" in error_str


def _is_service_unavailable_error(error_str: str) -> bool:
    """Check if error string indicates service unavailable (503)."""
    return "service unavailable" in error_str or "503" in error_str


def _is_content_filter_error(error_str: str) -> bool:
    """Check if error string indicates content filtering triggered."""
    filter_patterns = ["content_filter", "content policy", "safety"]
    return any(pattern in error_str for pattern in filter_patterns)


def _is_model_not_available_error(error_str: str) -> bool:
    """Check if error indicates the configured model name doesn't exist on
    the provider. This is a CONFIG bug (wrong .env / wrong manager-injected
    OPENAI_MODEL_NAME), NOT a transient failure — retrying with the same
    model name will keep failing forever. Categorize as non-retryable so
    the operator sees the diagnostic immediately instead of after instructor's
    retry storm.

    Caught patterns (across providers):
      - Together AI:  "Unable to access model X. Please visit
                       https://api.together.ai/models" + "model_not_available"
      - OpenAI/Groq:  "model_not_found" / "does not exist"
      - DeepInfra:    "model not found" + 404
      - Generic:      "invalid_request_error" + "model"
    """
    patterns = [
        "model_not_available",
        "model_not_found",
        "model not found",
        "unable to access model",
        "does not exist",  # paired with model context — see also generic 404 detection below
    ]
    if any(p in error_str for p in patterns):
        return True
    # Generic 404 + model — covers providers that phrase the error differently
    return ("404" in error_str or "not_found" in error_str) and "model" in error_str


# Remediation messages keyed on the categories returned by
# `OpenAICompatibleClient._categorize_llm_error`. When a retryable error
# fires in `_retry_with_backoff`, we inject the matching remediation as a
# user message before the next attempt so the LLM sees what went wrong and
# can self-correct — same shape as instructor v2's native ValidationError
# reask, extended to API-level errors that instructor doesn't handle natively.
#
# Only LLM-fault categories get remediation — categories where the LLM
# authored a malformed/oversized/blocked response and a clearer prompt would
# help. Transient categories (TIMEOUT, CONNECTION_ERROR, RATE_LIMIT,
# INTERNAL_ERROR) get plain backoff-and-retry: the LLM did nothing wrong, no
# point telling it to "try harder".
LLM_ERROR_REMEDIATIONS: Dict[str, str] = {
    "CONTEXT_LENGTH_EXCEEDED": (
        "Your previous attempt's input + reasoning exceeded the model's "
        "context window, OR the requested output token budget was larger "
        "than this provider accepts. Please be more concise: keep the "
        "rationale to a single paragraph, avoid restating the full system "
        "context, and produce only the JSON fields specified — no preamble, "
        "no commentary outside the schema."
    ),
    "VALIDATION_ERROR": (
        "Your previous response did not match the required schema after "
        "instructor's native retries. Please re-emit the JSON object with "
        "EXACTLY the keys specified in the system prompt. Pay close "
        "attention to: field names (case-sensitive, English even in "
        "non-English locales), required vs optional fields, value types "
        "(strings vs numbers vs enums), and the action-verb whitelist "
        "(lowercase: speak, defer, ponder, reject, observe, memorize, "
        "recall, forget, tool, task_complete)."
    ),
    "CONTENT_FILTER": (
        "Your previous attempt was blocked by the provider's content "
        "filter. Please address the same task using more neutral language "
        "— the substance of your reasoning is what matters, not its "
        "phrasing. Avoid quoting inflammatory terms verbatim; describe "
        "concepts in plain analytical language."
    ),
    # Transient categories below — listed for documentation, no remediation.
    # "TIMEOUT", "CONNECTION_ERROR", "RATE_LIMIT", "INTERNAL_ERROR" use plain
    # exponential backoff without remediation messaging.
}


def _log_instructor_error(
    error_type: str,
    error_context: LLMErrorContext,
    full_error: str,
    extra: Optional[str] = None,
) -> None:
    """Log an instructor error with consistent formatting.

    Args:
        error_type: Type label for the error (e.g., "TIMEOUT", "VALIDATION")
        error_context: Context with model, provider, response_model, etc.
        full_error: Full error message string
        extra: Optional extra line to include in log
    """
    extra_line = f"\n  {extra}" if extra else ""
    logger.error(
        f"LLM {error_type} - Error occurred.\n"
        f"  Model: {error_context.model}\n"
        f"  Provider: {error_context.provider}{extra_line}\n"
        f"  CB State: {error_context.circuit_breaker_state} "
        f"({error_context.consecutive_failures} consecutive failures)\n"
        f"  Error: {full_error[:500]}"
    )


def _root_provider_fault(error: BaseException) -> str:
    """The provider's own STRUCTURED fault code, not our reading of its prose.

    Returns a stable slug — ``model_not_found`` / ``invalid_api_key`` /
    ``rate_limited`` / ``insufficient_quota`` — or "" when the provider did not
    say something we can act on with confidence.

    WHY NOT MATCH THE MESSAGE TEXT. The health surface turns this into an
    instruction ("choose a different model" vs "update your key"), and those are
    opposite actions. Deriving that from substrings means every provider's
    wording, in every locale, is load-bearing — and the first vendor who writes
    "unknown model" instead of "does not exist" silently stops being diagnosed.
    OpenAI-compatible APIs already hand us ``body.error.code``; Groq returned
    ``model_not_found`` verbatim in the 2.9.27 field report.

    STATUS CODE ALONE IS NOT ENOUGH, and this is the trap worth naming: a 404
    from an OpenAI-compatible endpoint means "we could not find that" — which is
    a missing MODEL if the body says so, and a wrong BASE URL if it does not.
    Treating every 404 as a bad model would tell a user with a typo'd endpoint to
    go change their model, which is confidently wrong and worse than silence. So
    404 only yields ``model_not_found`` when the body's own code or message says
    the model is what was missing.
    """
    # SPENDING LIMITS FIRST (#1366 item 20). OpenRouter answers 402 for four
    # different situations -- a transient in-flight budget, one request too big
    # for the budget, an empty balance, the key's own limit -- and names which
    # in error.metadata.limit_source. Branch on that, never on the prose; only
    # a 402 WITHOUT a limit_source falls through to insufficient_quota below.
    limit = provider_limit_fault(error)
    if limit is not None:
        return limit.code.value

    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        body = getattr(cur, "body", None)
        # Google wraps its error in a LIST — `[{"error": {...}}]` — where every
        # other OpenAI-compatible vendor sends a dict. Observed live; without
        # this unwrap every Google error had an unreadable body, so its 404s
        # fell through to "check your endpoint" and its worded key rejection to
        # raw JSON, regardless of what the branches below know.
        if isinstance(body, list) and body and isinstance(body[0], dict):
            body = body[0]
        code = ""
        message = ""
        if isinstance(body, dict):
            err = body.get("error")
            # The openai SDK UNWRAPS the envelope before storing `.body`: a live
            # NotFoundError carries {"message": ..., "code": "model_not_found"}
            # directly, with no {"error": ...} around it. Verified against the
            # live API — unit fixtures built with the wrapped shape passed while
            # every real 404 fell through to the endpoint branch, which is how a
            # correct-looking walker misrouted every provider at once. Accept
            # both shapes: the envelope (raw HTTP, some SDK paths) and the
            # unwrapped inner object (the openai SDK's own).
            if not isinstance(err, dict) and ("message" in body or "code" in body):
                err = body
            if isinstance(err, dict):
                code = str(err.get("code") or "").strip().lower()
                message = str(err.get("message") or "").strip().lower()
        status = getattr(cur, "status_code", None)

        # The provider named it. Trust that over anything we infer.
        if code in ("model_not_found", "invalid_api_key", "rate_limit_exceeded", "insufficient_quota"):
            return {"rate_limit_exceeded": "rate_limited"}.get(code, code)

        # Two causes the live conformance matrix proved were falling through to
        # "check your endpoint", measured at a 45% classifier gap:
        #
        # POLICY/ROUTING. OpenRouter answers 404/400 with its own sentence when
        # no endpoint satisfies the request's routing constraints — the
        # data-policy/ZDR guardrail ("...matching your guardrail restrictions
        # and data policy") or provider pinning ("No allowed providers are
        # available"). The body message is the provider's own statement, not our
        # reading of prose patterns across vendors: only OpenRouter emits these
        # sentences and they are the documented shape of this refusal.
        if "data policy" in message or "guardrail" in message or "no allowed providers" in message:
            return "policy_blocked"
        # BILLING. Anthropic reports an empty balance as HTTP 400 — the same
        # status Google uses for a REJECTED KEY — so status alone routes a
        # billing problem to "replace your credentials", which replaces a
        # working key and fixes nothing. Observed live: only the body separates
        # them. 402 (Together) is unambiguous.
        if status == 402 or "credit balance is too low" in message or "credit limit exceeded" in message:
            return "insufficient_quota"
        # Google rejects a bad key as HTTP 400 with "API key not valid. Please
        # pass a valid API key." — no 401, no error.code. Observed live; without
        # this the one provider that words it differently fell to the generic
        # branch and the user saw raw JSON.
        if "api key not valid" in message or "pass a valid api key" in message:
            return "invalid_api_key"

        # 401 is unambiguous across OpenAI-compatible vendors: the credential was
        # refused. No body needed.
        if status == 401 or isinstance(cur, AuthenticationError):
            return "invalid_api_key"
        if status == 429:
            return "rate_limited"
        # 404 ONLY counts as a missing model when the body says the model is what
        # was missing. Otherwise it is very likely a wrong base_url.
        if status == 404 and "model" in message:
            return "model_not_found"
        # Two more wordings for "that model id is wrong", observed live: OpenRouter
        # answers 400 "x is not a valid model ID"; Google answers 400
        # "GenerateContentRequest.model: unexpected model name format" for a
        # case-mangled id. Same user remedy as a missing model — pick one the
        # provider actually lists.
        if "not a valid model id" in message or "unexpected model name format" in message:
            return "model_not_found"

        cur = cur.__cause__ or cur.__context__
    return ""


def _root_provider_error(error: BaseException) -> str:
    """Dig the PROVIDER's own words out of a wrapper exception.

    CIRISAgent#1071. `InstructorRetryException` is what a non-OpenAI deployment
    actually hits, and its str() is often just the class name plus a retry
    envelope — the provider's real complaint ("model not found", "invalid api
    key", "max_tokens must be <= 8192") sits one or two links down the
    __cause__ / __context__ chain, on an openai APIStatusError.

    Without this, the log names the wrapper and the operator learns nothing:
    which of two configured providers failed, and what it said, is exactly the
    question the log has to answer.
    """
    seen: set[int] = set()
    cur: BaseException | None = error
    best = ""
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        status = getattr(cur, "status_code", None)
        # openai's APIStatusError carries the parsed body; prefer it.
        body = getattr(cur, "body", None)
        if isinstance(body, dict):
            msg = body.get("error", {}).get("message") if isinstance(body.get("error"), dict) else None
            msg = msg or body.get("message")
            if msg:
                return f"HTTP {status} {msg}" if status else str(msg)
        text = str(cur).strip()
        if status is not None and text:
            return f"HTTP {status} {text}"
        if text and not best:
            best = text
        cur = cur.__cause__ or cur.__context__
    return best


def _handle_generic_llm_exception(
    error: Exception,
    model_name: str,
    base_url: str,
    resp_model_name: str,
    circuit_breaker: "CircuitBreaker",
) -> None:
    """Handle generic exceptions not caught by other handlers.

    This function always raises an exception.

    Args:
        error: The exception that was raised
        model_name: The model being called
        base_url: The provider base URL
        resp_model_name: Name of the response model
        circuit_breaker: The circuit breaker instance

    Raises:
        RuntimeError: Always raises with error context
    """
    error_str_lower = str(error).lower()
    is_rate_limit = (
        ERROR_PATTERN_RATE_LIMIT in error_str_lower
        or ERROR_PATTERN_429 in error_str_lower
        or ERROR_PATTERN_RATE_LIMIT_UNDERSCORE in error_str_lower
    )

    if not is_rate_limit:
        circuit_breaker.record_failure()

    error_msg = str(error).strip() if str(error).strip() else f"<{type(error).__name__} with no message>"

    if is_rate_limit:
        logger.warning(
            f"LLM RATE LIMIT (429) - NOT counting as CB failure.\n"
            f"  Model: {model_name}\n"
            f"  Provider: {base_url or 'default'}\n"
            f"  Will be retried by LLM bus. Error: {error_msg[:300]}"
        )
    else:
        # ONE LINE. CIRISAgent#1071: this was a multi-line record, so every log
        # view that works line-at-a-time — grep, the incidents capture, the
        # console tail an operator actually reads — showed only
        #
        #     LLM UNEXPECTED ERROR - InstructorRetryException.
        #
        # and dropped the model, provider and message onto orphaned
        # continuation lines. Three of those in a row is what a production
        # operator saw, and it told them nothing about which of two configured
        # providers had failed.
        #
        # The facts that identify the fault go on the first line, and the
        # provider's own words are dug out of the wrapper's cause chain.
        logger.error(
            "LLM CALL FAILED (%s) model=%s provider=%s schema=%s | provider said: %s",
            type(error).__name__,
            model_name or "<unset>",
            base_url or "default",
            resp_model_name,
            (_root_provider_error(error) or error_msg)[:400].replace("\n", " "),
        )
    # The message this raises is re-printed verbatim by the LLM bus and by four
    # DMA sites, so its shape multiplies. [:300] truncated but did NOT collapse
    # newlines — 300 characters of XML still spans ~13 physical lines, five
    # times over. Prefer the provider's actual complaint over the wrapper's
    # envelope, and keep it on one line.
    _cause = _root_provider_error(error) or error_msg
    raise RuntimeError(f"LLM call failed ({type(error).__name__}): {' '.join(_cause.split())[:300]}") from error


# Configuration class for LLM services (supports multiple providers)
class OpenAIConfig(BaseModel):
    """Configuration for LLM services. Supports OpenAI, Anthropic, and Google.

    For CIRIS proxy, supports multi-endpoint failover via base_urls parameter.
    Endpoints are tried in order on failure (geographic redundancy).
    """

    api_key: str = Field(default="")
    model_name: str = Field(default="gpt-4o-mini")
    base_url: Optional[str] = Field(default=None)
    # Multi-endpoint support: list of base URLs to try in order (optional)
    # If provided, takes precedence over base_url for endpoint rotation
    base_urls: Optional[List[str]] = Field(default=None)
    instructor_mode: str = Field(default="JSON")
    max_retries: int = Field(default=3)
    timeout_seconds: int = Field(default=60)  # Increased from 5s for live LLM APIs
    # Provider selection - defaults to openai for backward compatibility
    provider: LLMProvider = Field(default=LLMProvider.OPENAI)
    require_zero_data_retention: bool = Field(
        default=True,
        description=(
            "Only route to providers that do not retain or train on request data. "
            "Default ON: the safe posture must be what you get by NOT deciding. "
            "Carried onto the wire as OpenRouter's provider.data_collection='deny'."
        ),
    )

    model_config = ConfigDict(protected_namespaces=())

    def get_effective_base_urls(self) -> List[str]:
        """Get list of base URLs to use, in priority order.

        Returns base_urls if set, otherwise [base_url] if set, otherwise empty list.
        """
        if self.base_urls:
            return [url for url in self.base_urls if url]
        if self.base_url:
            return [self.base_url]
        return []


#: Attempts ``_retry_with_backoff`` makes when a 400 is one the model can fix
#: (context length, content filter). It never retries transport errors.
DEFAULT_REMEDIATION_ATTEMPTS = 2


def runtime_provider_config(
    provider_id: Optional[str], base_url: Optional[str], model: str, api_key: Optional[str]
) -> OpenAIConfig:
    """The OpenAIConfig for a provider added at runtime or restored from persistence.

    The HTTP timeout comes from the LLM budget profile for this provider
    (ciris_engine/logic/config/llm_budget.py, #1186), so a provider added from
    the settings screen gets the same timeout it gets after a restart. A
    declared local provider needs no key; local servers ignore the value.

    Raises NoProviderAddress when no address is given and the provider has none we know.
    """
    base_url = address_for(provider_id, base_url)
    budget = resolve_budget(provider_id, base_url)
    key = api_key or ""
    if not key and (provider_id or "").strip().lower() in LOCAL_PROVIDER_IDS:
        key = "local"
    return OpenAIConfig(
        base_url=base_url,
        model_name=model,
        api_key=key,
        instructor_mode="JSON",
        timeout_seconds=int(budget.llm_http_timeout_s),
        max_retries=DEFAULT_REMEDIATION_ATTEMPTS,
    )


#: How many times instructor may ask the model again after an answer that did
#: not fit the schema. Each reask is a fresh HTTP call.
_INSTRUCTOR_REASK_ATTEMPTS = 2


def _instructor_reask_error_types() -> Tuple[Type[Exception], ...]:
    """The errors instructor raises when the model ANSWERED but the answer did not parse.

    These, and only these, are worth a reask: the model is up and the next
    attempt carries the validation error back to it.
    """
    found: List[Type[Exception]] = [PydanticValidationError, JSONDecodeError]
    # From instructor.core, NOT `import instructor.exceptions`: importing that
    # shim makes `instructor.exceptions` an attribute of the package, which
    # would silently switch on the InstructorRetryException branch of
    # _handle_general_exception (dormant in production today).
    try:
        import instructor.core.exceptions as exceptions_module
    except ImportError:  # pragma: no cover - layout differs across instructor versions
        return tuple(found)
    for name in ("ValidationError", "AsyncValidationError"):
        candidate = getattr(exceptions_module, name, None)
        if isinstance(candidate, type) and issubclass(candidate, Exception):
            found.append(candidate)
    return tuple(found)


_INSTRUCTOR_REASK_ERRORS = _instructor_reask_error_types()


def _instructor_reask_policy() -> AsyncRetrying:
    """instructor's retry policy: reask on schema failures, never on transport failures.

    instructor's integer ``max_retries`` builds a tenacity policy that retries
    EVERY exception, so a request that timed out was silently sent again and
    each call could cost twice the HTTP timeout before anything above it heard
    about it. Transport errors (timeouts, refused connections, 5xx, 429) now
    surface on their first occurrence; the per-try of the enclosing stage is
    the one layer that retries them (#1186).

    Built per call: a tenacity policy keeps per-run state on the object, and
    calls run concurrently.
    """
    return AsyncRetrying(
        stop=stop_after_attempt(_INSTRUCTOR_REASK_ATTEMPTS),
        retry=retry_if_exception_type(_INSTRUCTOR_REASK_ERRORS),
    )


def _transport_error_types() -> Tuple[Type[Exception], ...]:
    """Errors that mean the provider did not answer: timeouts, connections, 429, 5xx.

    The OpenAI SDK wraps httpx; the native Anthropic SDK has its own classes;
    the Google SDK lets httpx errors through. Anthropic's are included only if
    that SDK is already loaded — only the native Anthropic client can raise
    them, and importing it here would cost every other deployment the import.
    """
    found: List[Type[Exception]] = [APIConnectionError, RateLimitError, InternalServerError, httpx.TransportError]
    anthropic = sys.modules.get("anthropic")
    if anthropic is not None:
        for name in ("APIConnectionError", "RateLimitError", "InternalServerError"):
            candidate = getattr(anthropic, name, None)
            if isinstance(candidate, type) and issubclass(candidate, Exception):
                found.append(candidate)
    return tuple(found)


def _is_timeout_exception(error: BaseException) -> bool:
    """A timeout by type, for SDK errors whose message does not say so (httpx.ReadTimeout(''))."""
    return isinstance(error, (TimeoutError, httpx.TimeoutException)) or "timeout" in type(error).__name__.lower()


def _is_instructor_retry_exception(error: BaseException) -> bool:
    """Return True if ``error`` is an instructor retry wrapper.

    instructor >= 1.17 no longer attaches ``instructor.exceptions`` at import
    time and exposes ``InstructorRetryException`` from ``instructor.core``.
    Still check ``instructor.exceptions`` when present so tests that mock it
    keep working (#1383).
    """
    exc_mod = getattr(instructor, "exceptions", None)
    exc_cls = getattr(exc_mod, "InstructorRetryException", None)
    if isinstance(exc_cls, type) and issubclass(exc_cls, BaseException) and isinstance(error, exc_cls):
        return True
    try:
        from instructor.core import InstructorRetryException
    except ImportError:
        return False
    return isinstance(error, InstructorRetryException)


def _env(*names: str) -> str:
    """Get first non-empty value from env var names (CIRIS_ prefix checked first)."""
    for name in names:
        val = os.environ.get(f"CIRIS_{name}") or os.environ.get(name) or ""
        if val:
            return val
    return ""


def _detect_provider_from_env() -> LLMProvider:
    """Detect LLM provider from environment variables.

    Checks CIRIS_ prefixed vars first (set by setup wizard), then unprefixed.

    A DECLARED PROVIDER IS NEVER GUESSED AT. A few ids were known here; any other (local, mistral, deepinfra, ...)
    fell through to the guess below, which goes by whichever keys are lying around. A person who moved from Anthropic
    to a model on their own machine kept their Anthropic key in .env, and the next start went back to Anthropic.
    """
    declared = provider_key(_env("LLM_PROVIDER"))
    if declared == "anthropic":
        return LLMProvider.ANTHROPIC
    if declared == "google":
        return LLMProvider.GOOGLE
    if declared == "openai":
        return LLMProvider.OPENAI
    if declared:
        return LLMProvider.OPENAI_COMPATIBLE

    # Auto-detect based on which API key is set
    if _env("ANTHROPIC_API_KEY"):
        return LLMProvider.ANTHROPIC
    if _env("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        return LLMProvider.GOOGLE

    # Default to OpenAI (or OpenAI-compatible if base_url is set)
    if _env("OPENAI_API_BASE"):
        return LLMProvider.OPENAI_COMPATIBLE
    return LLMProvider.OPENAI


#: Keys that are obviously not credentials — placeholders we or a setup flow
#: wrote, never something a provider issued. Matched case-insensitively and
#: exactly, so a real key that merely CONTAINS one of these is unaffected.
_PLACEHOLDER_API_KEYS = frozenset(
    {
        "sk-test",
        "test",
        "sk-placeholder",
        "placeholder",
        "changeme",
        "change-me",
        "your-api-key",
        "your-api-key-here",
        "your_api_key_here",
        "dummy",
        "example",
        "todo",
        "none",
        "null",
        "xxx",
    }
)

#: Hosts where a short/dummy key is definitely wrong. A LOCAL endpoint is the
#: opposite case — Ollama and llama.cpp are routinely handed "ollama" or "none"
#: as a key precisely because they ignore it, and refusing those would break
#: local inference to fix a cloud typo.
_REAL_OPENAI_HOSTS = ("api.openai.com",)


def _is_placeholder_api_key(api_key: str, base_url: Optional[str]) -> bool:
    """True if this key cannot possibly authenticate and we should not try.

    Attempting anyway is not free. On a live install `OPENAI_API_KEY=sk-test`
    (7 chars) produced a 401 from every DMA in the shutdown chain — the agent
    deliberates about accepting shutdown, so simply STOPPING it emitted
    `Incorrect API key provided: sk-test` three times over, plus tracebacks,
    from a user who had asked nothing. Worse, health reported
    `provider=openai` as ready, because readiness checked configuration rather
    than whether the credential could work.

    Scoped to keys bound for the real OpenAI endpoint. Anything with a custom
    base_url is left alone: local runtimes are handed placeholder keys ON
    PURPOSE (they ignore the value), and a check that broke `jetson.local`
    Ollama to catch a cloud typo would be a bad trade.
    """
    key = (api_key or "").strip()
    if not key:
        return False  # the existing empty-key guard owns this case

    host = (base_url or "").strip().lower()
    if host and not any(h in host for h in _REAL_OPENAI_HOSTS):
        return False

    if key.lower() in _PLACEHOLDER_API_KEYS:
        return True
    # Real OpenAI keys are ~51 chars ("sk-" + 48); the project variants are
    # longer still. 20 is far below any issued key and far above the
    # placeholders above, so it catches truncation without judging format.
    return key.startswith("sk-") and len(key) < 20


def _get_api_key_for_provider(provider: LLMProvider) -> str:
    """Get the appropriate API key for the given provider.

    Checks CIRIS_ prefixed vars first (set by setup wizard), then unprefixed.
    """
    # Check CIRIS_LLM_API_KEY first as override
    ciris_key = os.environ.get("CIRIS_LLM_API_KEY", "")
    if ciris_key:
        return ciris_key

    if provider == LLMProvider.ANTHROPIC:
        return _env("ANTHROPIC_API_KEY")
    elif provider == LLMProvider.GOOGLE:
        return _env("GOOGLE_API_KEY", "GEMINI_API_KEY")
    else:
        # OpenAI and OpenAI-compatible
        return _env("OPENAI_API_KEY")


#: The environment variables the PRIMARY service's base URL and model are read from, in the order they are
#: read. Boot (ServiceInitializer) and a reload (`handle_token_refreshed`) both read these and no others, so
#: a reload cannot resolve the primary's settings differently from the start that built it.
PRIMARY_BASE_URL_ENV: Tuple[str, ...] = ("OPENAI_API_BASE",)
PRIMARY_MODEL_ENV: Tuple[str, ...] = ("CIRIS_LLM_MODEL_NAME", "OPENAI_MODEL_NAME", "OPENAI_MODEL", "LLM_MODEL")


def first_env(names: Sequence[str]) -> str:
    """The first non-empty value among these environment variables, in order; "" when none is set."""
    for name in names:
        value = os.environ.get(name) or ""
        if value:
            return value
    return ""


def provider_api_key_from_env(provider: LLMProvider) -> str:
    """The key the environment holds for a service of this provider that was built from the environment.

    The provider's own variable, then the two OpenAI names kept for backward compatibility. Boot and a reload
    both call this, so an Anthropic primary is never handed whatever OPENAI_API_KEY happens to hold.
    """
    return (
        _get_api_key_for_provider(provider)
        or os.environ.get("CIRIS_OPENAI_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    )


if TYPE_CHECKING:
    from ciris_engine.logic.services.infrastructure.resource_monitor import ResourceSignalBus

logger = logging.getLogger(__name__)

# Error pattern constants (DRY principle)
ERROR_PATTERN_RATE_LIMIT = "rate limit"
ERROR_PATTERN_RATE_LIMIT_UNDERSCORE = "rate_limit"
ERROR_PATTERN_429 = "429"

# Type for structured call functions that can be retried
StructuredCallFunc = Callable[
    [List[MessageDict], Type[BaseModel], int, float], Awaitable[Tuple[BaseModel, ResourceUsage]]
]


def _record_raw_completion_text(completion: Any) -> None:
    """Hand the provider's completion text to the LLM capture, when one is open.

    The text as returned: the message content, or the tool-call arguments when
    the structured reply came back as a tool call. Never raises.
    """
    try:
        from ciris_engine.logic.buses.llm_call_context import record_raw_completion

        choices = getattr(completion, "choices", None)
        if not choices:
            return
        message = getattr(choices[0], "message", None)
        text = getattr(message, "content", None)
        if not text:
            calls = getattr(message, "tool_calls", None) or []
            text = "".join(getattr(getattr(c, "function", None), "arguments", "") or "" for c in calls) or None
        record_raw_completion(text if isinstance(text, str) else None)
    except Exception:  # capture is diagnostic; it never affects the call
        pass


#: httpx sends a call to 127.0.0.1 through HTTP_PROXY too, unless NO_PROXY lists it. The proxy would then get the
#: prompt meant for a local model or the mock LLM server, and could not reach either.
_NO_PROXY_TO_THIS_MACHINE: Dict[str, Optional[httpx.AsyncBaseTransport]] = {
    "all://127.0.0.1": None,
    "all://localhost": None,
    "all://[::1]": None,
}


def openai_http_client(timeout: float) -> Optional[httpx.AsyncClient]:
    """An httpx client for the OpenAI SDK that reuses the process's TLS context.

    Left to itself the SDK builds its own httpx client, and with it a new TLS
    context: the whole CA bundle read and parsed on the event loop, where this
    service is constructed. The client made here differs from the SDK's own in
    that, and in calling an LLM on this machine directly even when the
    environment names a proxy. It carries the SDK's default limits and redirect
    handling, and the SDK still sets the timeout on every request.

    None leaves the SDK to build its own client: the answer when this SDK's
    defaults cannot be read, because a client with other defaults is a
    behaviour change and a slower startup is not.
    """
    import openai

    context = shared_ssl_context()
    factory = getattr(openai, "DefaultAsyncHttpxClient", None)
    if factory is not None:
        return cast(httpx.AsyncClient, factory(verify=context, mounts=_NO_PROXY_TO_THIS_MACHINE))
    try:
        # An SDK from before DefaultAsyncHttpxClient (the Android build pins
        # 1.12.0). Its own client is httpx.AsyncClient with these settings.
        from openai._constants import DEFAULT_LIMITS  # type: ignore[attr-defined, unused-ignore]
    except ImportError:
        return None
    return httpx.AsyncClient(
        verify=context,
        timeout=timeout,
        limits=DEFAULT_LIMITS,
        follow_redirects=True,
        mounts=_NO_PROXY_TO_THIS_MACHINE,
    )


#: Flat conscience shard schemas without unions, arrays, or ``$ref``
#: (``ciris_engine/schemas/conscience/shards.py``, CIRISAgent#895).
#: On OpenAI-compatible endpoints configured with ``instructor_mode="JSON"``,
#: these 4 schemas route through ``instructor.Mode.JSON_SCHEMA`` so
#: grammar-capable local servers (llama.cpp / Ollama) enforce
#: ``additionalProperties: false`` and exact enum literals without triggering
#: GBNF union fail-open on the remaining DMA schemas.
FLAT_JSON_SCHEMA_MODELS: frozenset[str] = frozenset(
    {
        "VoiceResult",
        "GovernanceRuleResult",
        "GovernanceRecordResult",
        "FidelityResult",
    }
)


class OpenAICompatibleClient(BaseService, LLMServiceProtocol):
    """Client for interacting with OpenAI-compatible APIs with circuit breaker protection.

    Supports multi-endpoint failover for CIRIS proxy (NA/EU regions).
    """

    # Type annotations for client attributes - actual type varies by provider
    client: Any  # AsyncOpenAI, AsyncAnthropic, or genai module
    instruct_client: Any  # Instructor-wrapped client
    _default_instruct_client: Any
    _json_schema_instruct_client: Optional[Any]

    #: THIS service's own settings source: the environment variables its base URL and model were read from,
    #: and the value each had when it was last applied. Empty: the service was not built from the environment,
    #: and a reload leaves its base URL, its model and (off the proxy) its key exactly as they are.
    #:
    #: A reload re-reads a service's OWN source and nothing else. It used to apply OPENAI_API_BASE and
    #: OPENAI_MODEL, the primary's settings, to every service that heard the signal: on a phone the EU
    #: secondary was moved onto the primary's US URL at the first hourly token refresh, and the two-region
    #: failover was one region from then on. See `follow_env_settings`.
    _base_url_env: Tuple[str, ...] = ()
    _model_env: Tuple[str, ...] = ()
    _base_url_setting: str = ""
    _model_setting: str = ""
    _built_from_env: bool = False

    #: True only for the mock LLM's client (ciris_adapters/mock_llm), the one client that may be built under
    #: ``--mock-llm``: it calls the mock server.
    serves_mock_llm: ClassVar[bool] = False

    def __init__(
        self,
        *,  # Force keyword-only arguments
        config: Optional[OpenAIConfig] = None,
        telemetry_service: Optional[TelemetryServiceProtocol] = None,
        time_service: Optional[TimeServiceProtocol] = None,
        service_name: Optional[str] = None,
        version: str = "1.0.0",
    ) -> None:
        # Set telemetry_service before calling super().__init__
        # because _register_dependencies is called in the base constructor
        self.telemetry_service = telemetry_service

        # Initialize config BEFORE calling super().__init__
        # This ensures openai_config exists when _check_dependencies is called
        if config is None:
            # Use default config - should be injected
            self.openai_config = OpenAIConfig()
        else:
            self.openai_config = config

        # Multi-endpoint support: track available endpoints and current index
        self._endpoint_urls: List[str] = self.openai_config.get_effective_base_urls()
        self._current_endpoint_index: int = 0
        self._endpoint_failure_counts: Dict[str, int] = {}  # Track failures per endpoint

        # Initialize circuit breaker BEFORE calling super().__init__
        circuit_config = CircuitBreakerConfig(
            failure_threshold=5,  # Open after 5 consecutive failures
            recovery_timeout=60.0,  # Wait 60 seconds before testing recovery
            success_threshold=2,  # Close after 2 successful calls
            timeout_duration=5.0,  # 5 second API timeout
            # Parallel DMA calls that time out together are ONE slow episode
            # of this provider, not three failures (the 2026-10-15 drained
            # queue: 3 concurrent timeouts + 1 retry tripped the breaker on
            # one slow thought).
            failure_coalesce_window_s=1.0,
        )
        self.circuit_breaker = CircuitBreaker("llm_service", circuit_config)

        # Initialize base service
        super().__init__(time_service=time_service, service_name=service_name or "llm_service", version=version)

        # CRITICAL: Check if we're in mock LLM mode
        import os
        import sys

        if not self.serves_mock_llm and (os.environ.get("MOCK_LLM") or "--mock-llm" in " ".join(sys.argv)):
            raise RuntimeError(
                "CRITICAL BUG: OpenAICompatibleClient is being initialized while mock LLM is enabled!\n"
                "This should never happen - the mock LLM module should prevent this initialization.\n"
                "Stack trace will show where this is being called from."
            )

        # Retry configuration for `_retry_with_backoff`, which is now ONLY the
        # remediation layer: some 400s are LLM-fault and fixable (context
        # length, max_tokens overrun, content filter). The loop categorizes
        # each BadRequestError via `_categorize_llm_error` and retries, with a
        # remediation message, only if the category is in
        # `LLM_ERROR_REMEDIATIONS`; other 400s raise immediately.
        #
        # Transport errors (timeouts, connection errors, 429, 5xx) are NOT
        # retried here: they are converted and raised on first occurrence, and
        # the per-try of the enclosing stage is the one layer that retries
        # them (#1186). Retrying a timeout here multiplied the HTTP timeout.
        self.max_retries = min(getattr(self.openai_config, "max_retries", 3), 3)
        self.base_delay = 1.0
        self.max_delay = 30.0
        self.retryable_exceptions: Tuple[Type[Exception], ...] = (BadRequestError,)
        # Note: We can't check for instructor.exceptions.InstructorRetryException at import time
        # because it might not exist. We'll check it at runtime instead.
        # AuthenticationError + other non-BadRequest APIStatusErrors stay non-retryable.
        self.non_retryable_exceptions = (AuthenticationError,)

        #: The provider's own last complaint, surfaced by /v1/system/health so a
        #: degraded agent can say "Invalid API Key" instead of "check your
        #: network". Empty until something actually fails.
        self.last_error: str = ""

        #: The provider's STRUCTURED fault code for that same failure
        #: (``model_not_found`` / ``invalid_api_key`` / ...), so the health
        #: surface can pick the right instruction without re-reading prose.
        #: See :func:`_root_provider_fault` for why the text is not enough.
        self.last_fault_code: str = ""
        #: When the fault above and the last answered call happened (monotonic).
        #: A fault is LIVE only while no call has succeeded since it: the chat
        #: notice names it, and a recovered provider must not keep being blamed.
        self.last_fault_at: float = 0.0
        self.last_success_at: float = 0.0

        api_key = self.openai_config.api_key
        base_url = self.openai_config.base_url
        # An unset model may fall back to OpenAI's default ONLY IF THIS REALLY IS
        # OPENAI (CIRISAgent#1062).
        #
        # This was `model_name or "gpt-4o-mini"` unconditionally — the last place
        # a Groq/Together/DeepInfra endpoint could still be handed an OpenAI
        # model and fail with an error naming nothing.
        #
        # Deleting the fallback outright was ALSO wrong, and Staged QA caught it:
        # a config that genuinely is OpenAI and simply names no model relied on
        # it, and sending an empty model broke the run. The substitution is not
        # the bug; applying it to OTHER vendors is. So it now applies only when
        # the endpoint is OpenAI's own (or unset, which means the same thing).
        # PARSE THE HOST — do not substring-match it. `"api.openai.com" in url`
        # is true for https://api.openai.com.evil.com/v1 and for any URL that
        # merely mentions it in a query string (CodeQL py/incomplete-url-
        # substring-sanitization). This is the same sloppiness this release
        # already fixed in _is_loopback_or_lan's `"10." in url`; I reintroduced
        # it here and CodeQL caught it.
        _host = (urlparse(base_url).hostname or "").lower() if base_url else ""
        _is_openai_endpoint = not _host or _host == "api.openai.com" or _host.endswith(".openai.com")
        model_name = self.openai_config.model_name or ("gpt-4o-mini" if _is_openai_endpoint else "")
        provider = getattr(self.openai_config, "provider", LLMProvider.OPENAI)

        # Store provider for later use
        self.provider = provider

        # Require API key - no automatic fallback to mock
        if not api_key:
            provider_name = provider.value if hasattr(provider, "value") else str(provider)
            raise RuntimeError(
                f"No API key found for {provider_name}. Please set the appropriate API key environment variable."
            )

        # A placeholder key is treated exactly like NO key: refuse here rather
        # than register a provider that can only 401. Same failure path, one
        # honest line, instead of a wall of `Incorrect API key provided` from
        # every DMA the next time anything needs the model — including the
        # shutdown deliberation, which fires when the user merely stops the
        # agent. NOT logging the key itself: it is a credential slot by
        # contract, whatever happens to be sitting in it.
        if _is_placeholder_api_key(api_key, base_url):
            provider_name = provider.value if hasattr(provider, "value") else str(provider)
            raise RuntimeError(
                f"The {provider_name} API key is a placeholder, not a credential "
                f"(length {len(api_key.strip())}). Refusing to connect — it can only "
                f"return 401. Set a real key, or point base_url at a local runtime "
                f"that does not need one."
            )

        # Initialize client based on provider
        self.model_name = model_name
        timeout = self.openai_config.timeout_seconds

        try:
            self._initialize_provider_client(provider, api_key, base_url, model_name, timeout)
        except Exception as e:
            raise RuntimeError(f"Failed to initialize {provider.value} client: {e}")

    def _initialize_provider_client(
        self, provider: LLMProvider, api_key: str, base_url: Optional[str], model_name: str, timeout: int
    ) -> None:
        """Initialize the appropriate client based on provider.

        Args:
            provider: The LLM provider to use
            api_key: API key for authentication
            base_url: Optional base URL override
            model_name: Model name/identifier
            timeout: Request timeout in seconds
        """
        instructor_mode = getattr(self.openai_config, "instructor_mode", "json").lower()
        self._default_instruct_client = None
        self._json_schema_instruct_client = None

        if provider == LLMProvider.ANTHROPIC:
            self._init_anthropic_client(api_key, model_name, timeout)
        elif provider == LLMProvider.GOOGLE:
            self._init_google_client(api_key, model_name, timeout)
        else:
            # OpenAI or OpenAI-compatible providers. The address is always said: given none, the OpenAI SDK calls
            # api.openai.com with whoever's key it holds. Without one this raises NoProviderAddress.
            address = address_for("openai" if provider == LLMProvider.OPENAI else None, base_url)
            self._init_openai_client(api_key, address, model_name, timeout, instructor_mode)

        # Initialize metrics tracking (once, after client is set up)
        self._init_metrics()

    def _init_metrics(self) -> None:
        """Initialize metrics tracking attributes."""
        self._response_times: List[float] = []
        self._max_response_history = 100
        self._total_api_calls = 0
        self._successful_api_calls = 0
        self._total_requests = 0
        self._total_input_tokens = 0
        self._total_output_tokens = 0
        self._total_cost_cents = 0.0
        self._total_errors = 0
        self.pricing_calculator = LLMPricingCalculator()

    # Multi-endpoint failover methods

    def _get_current_endpoint(self) -> Optional[str]:
        """Get the current active endpoint URL."""
        if not self._endpoint_urls:
            return self.openai_config.base_url
        if self._current_endpoint_index >= len(self._endpoint_urls):
            self._current_endpoint_index = 0
        return self._endpoint_urls[self._current_endpoint_index]

    def _rotate_to_next_endpoint(self) -> bool:
        """Rotate to the next available endpoint.

        Returns True if we rotated to a new endpoint, False if no more endpoints.
        """
        if not self._endpoint_urls or len(self._endpoint_urls) <= 1:
            return False

        old_index = self._current_endpoint_index
        self._current_endpoint_index = (self._current_endpoint_index + 1) % len(self._endpoint_urls)

        # Check if we've tried all endpoints
        if self._current_endpoint_index == 0:
            # We've cycled through all endpoints
            logger.warning(f"[MULTI_ENDPOINT] Cycled through all {len(self._endpoint_urls)} endpoints")
            return False

        old_url = self._endpoint_urls[old_index]
        new_url = self._endpoint_urls[self._current_endpoint_index]
        logger.info(
            f"[MULTI_ENDPOINT] Rotating from {old_url} to {new_url} "
            f"(index {old_index} -> {self._current_endpoint_index})"
        )

        # Update the client's base URL
        self._update_client_base_url(new_url)
        return True

    def _update_client_base_url(self, new_url: str) -> None:
        """Update the OpenAI client's base URL for endpoint rotation."""
        if hasattr(self.client, "base_url"):
            self.client.base_url = new_url
        if hasattr(self.instruct_client, "client") and hasattr(self.instruct_client.client, "base_url"):
            self.instruct_client.client.base_url = new_url
        # Also update the config for consistency
        self.openai_config.base_url = new_url

    def _record_endpoint_failure(self, endpoint_url: str) -> None:
        """Record a failure for a specific endpoint."""
        if endpoint_url not in self._endpoint_failure_counts:
            self._endpoint_failure_counts[endpoint_url] = 0
        self._endpoint_failure_counts[endpoint_url] += 1
        logger.info(
            f"[MULTI_ENDPOINT] Endpoint {endpoint_url} failure count: " f"{self._endpoint_failure_counts[endpoint_url]}"
        )

    def _record_endpoint_success(self, endpoint_url: str) -> None:
        """Record a success for a specific endpoint, resetting its failure count."""
        if endpoint_url in self._endpoint_failure_counts:
            self._endpoint_failure_counts[endpoint_url] = 0

    def _reset_to_primary_endpoint(self) -> None:
        """Reset to the primary (first) endpoint."""
        if self._endpoint_urls and self._current_endpoint_index != 0:
            self._current_endpoint_index = 0
            self._update_client_base_url(self._endpoint_urls[0])
            logger.info(f"[MULTI_ENDPOINT] Reset to primary endpoint: {self._endpoint_urls[0]}")

    def get_endpoint_stats(self) -> MultiEndpointStatus:
        """Get statistics about endpoint usage and failures."""
        return MultiEndpointStatus(
            endpoints=self._endpoint_urls,
            current_index=self._current_endpoint_index,
            current_endpoint=self._get_current_endpoint(),
            failure_counts=self._endpoint_failure_counts.copy(),
            total_endpoints=len(self._endpoint_urls),
        )

    def _init_openai_client(
        self, api_key: str, base_url: str, model_name: str, timeout: int, instructor_mode: str
    ) -> None:
        """Initialize OpenAI or OpenAI-compatible client."""
        max_retries = 0  # Disable OpenAI client retries - we handle our own
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            http_client=openai_http_client(timeout),
        )

        mode_map = {
            "json": instructor.Mode.JSON,
            "json_schema": instructor.Mode.JSON_SCHEMA,
            "tools": instructor.Mode.TOOLS,
            "md_json": instructor.Mode.MD_JSON,
        }
        selected_mode = mode_map.get(instructor_mode, instructor.Mode.JSON)
        self.instruct_client = instructor.from_openai(self.client, mode=selected_mode)
        self._default_instruct_client = self.instruct_client
        # Route the 4 flat conscience shard schemas through JSON_SCHEMA mode
        # when the provider defaults to JSON mode (CIRISAgent#895). Both
        # wrappers share ``self.client`` so connection pooling, credential
        # updates, and endpoint failover stay unified.
        if selected_mode == instructor.Mode.JSON:
            self._json_schema_instruct_client = instructor.from_openai(self.client, mode=instructor.Mode.JSON_SCHEMA)
        logger.info(f"Initialized OpenAI client with model={model_name}, mode={selected_mode}")

    def _select_instruct_client(self, response_model: Type[BaseModel]) -> Any:
        """Select the instructor client for ``response_model`` (CIRISAgent#895).

        Uses ``Mode.JSON_SCHEMA`` for the 4 flat conscience shard schemas when
        the default OpenAI-compatible client is in ``Mode.JSON`` and has not
        been replaced (e.g., by a test double). Remaining schemas stay on
        ``self.instruct_client``.
        """
        if (
            self._json_schema_instruct_client is not None
            and self.instruct_client is self._default_instruct_client
            and getattr(response_model, "__name__", "") in FLAT_JSON_SCHEMA_MODELS
        ):
            return self._json_schema_instruct_client
        return self.instruct_client

    def _init_anthropic_client(self, api_key: str, model_name: str, timeout: int) -> None:
        """Initialize the Claude client: the native SDK, or the Claude API over HTTPS without it.

        Without the SDK (iOS: its `jiter` dependency has no iOS wheel,
        CIRISAgent#1298) this used to fall back to an OpenAI client pointed at
        openrouter.ai and hand it the user's ANTHROPIC key: a credential sent to a
        third party, for a chat that could not work there. It now talks to
        api.anthropic.com directly (anthropic_http).
        """
        try:
            import anthropic
        except ImportError:
            from .anthropic_http import AnthropicHTTPClient, AnthropicHTTPInstructor

            http_client = AnthropicHTTPClient(api_key, timeout=timeout)
            self.client = http_client
            self.instruct_client = AnthropicHTTPInstructor(http_client)
            logger.info(f"Initialized Claude over HTTPS (no Anthropic SDK on this build) with model={model_name}")
            return

        # Create async Anthropic client. SDK retries off, as for OpenAI: the SDK
        # default (2) retried timeouts inside one call, tripling it (#1186).
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=0)

        # Tool mode forces the response tool (tool_choice "tool"), which is
        # a 400 on Opus 5.5 / Sonnet 5.5 / Fable 5.x: every call failed. Those
        # get JSON mode (schema in the prompt, validated), as the HTTPS
        # path does; older models keep tool-based extraction.
        # instructor >= 1.17 picks the provider from from_anthropic(), so the
        # generic JSON / TOOLS modes are the Anthropic handlers; the old
        # ANTHROPIC_JSON / ANTHROPIC_TOOLS names are deprecated aliases (#1383).
        from .anthropic_http import claude_rejects_forced_tool_use

        mode = instructor.Mode.JSON if claude_rejects_forced_tool_use(model_name) else instructor.Mode.TOOLS
        self.instruct_client = instructor.from_anthropic(self.client, mode=mode)
        logger.info(f"Initialized native Anthropic client with model={model_name}, mode={mode}")

    def _init_google_client(self, api_key: str, model_name: str, timeout: int) -> None:
        """Initialize native Google client for Gemini models.

        Uses the new google-genai SDK (not the deprecated google-generativeai). A phone has none, and talks to
        Google's own OpenAI-compatible API, the one setup checks the key against.
        """
        try:
            from google import genai
        except ImportError:
            # It pointed an OpenAI client at openrouter.ai with the person's GOOGLE key, and shaped the calls for the
            # SDK that is not there, so every one failed before it was sent: setup said the key works, and the agent
            # never answered. The calls are an OpenAI client's now, and so is their shape (`self.provider`).
            address = address_for("google")
            self.openai_config.base_url = address
            self.provider = LLMProvider.OPENAI_COMPATIBLE
            self._init_openai_client(api_key, address, model_name, timeout, "json")
            logger.info("No Google GenAI SDK on this build: using Google's OpenAI-compatible API")
            return

        # Monkey-patch instructor's update_genai_kwargs to filter unsupported harm categories
        # The SDK includes HARM_CATEGORY_JAILBREAK but the API doesn't support it for all models
        try:
            # instructor >= 1.17 calls update_genai_kwargs from the v2 module.
            # instructor.providers.gemini.utils is now a re-export facade, so a
            # patch set there is never called (#1383). Fall back to the legacy
            # module path for older pinned builds (e.g. mobile).
            import importlib

            from google.genai.types import HarmBlockThreshold, HarmCategory

            try:
                instructor_gemini_utils: Any = importlib.import_module("instructor.v2.providers.gemini.utils")
            except ImportError:
                instructor_gemini_utils = importlib.import_module("instructor.providers.gemini.utils")

            _original_update_genai_kwargs = instructor_gemini_utils.update_genai_kwargs

            def _patched_update_genai_kwargs(kwargs: Dict[str, Any], base_config: Dict[str, Any]) -> Dict[str, Any]:
                """Patched version that filters out unsupported harm categories."""
                new_kwargs = kwargs.copy()

                OPENAI_TO_GEMINI_MAP = {
                    "max_tokens": "max_output_tokens",
                    "temperature": "temperature",
                    "n": "candidate_count",
                    "top_p": "top_p",
                    "stop": "stop_sequences",
                    "seed": "seed",
                    "presence_penalty": "presence_penalty",
                    "frequency_penalty": "frequency_penalty",
                }

                generation_config = new_kwargs.pop("generation_config", {})

                for openai_key, gemini_key in OPENAI_TO_GEMINI_MAP.items():
                    if openai_key in generation_config:
                        val = generation_config.pop(openai_key)
                        if val is not None:
                            base_config[gemini_key] = val

                safety_settings = new_kwargs.pop("safety_settings", {})
                base_config["safety_settings"] = []

                # Only use the 4 core harm categories that are universally supported
                supported_categories = [
                    HarmCategory.HARM_CATEGORY_HARASSMENT,
                    HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                ]

                for category in supported_categories:
                    threshold = safety_settings.get(category, HarmBlockThreshold.OFF)
                    base_config["safety_settings"].append({"category": category, "threshold": threshold})

                thinking_config = new_kwargs.pop("thinking_config", None)
                if thinking_config is not None:
                    base_config["thinking_config"] = thinking_config

                return base_config

            instructor_gemini_utils.update_genai_kwargs = _patched_update_genai_kwargs
            logger.info("Patched instructor's update_genai_kwargs to filter unsupported harm categories")
        except Exception as e:
            logger.warning(f"Could not patch instructor for harm categories: {e}")

        # Use instructor's from_provider for Google with async support
        # Pass api_key directly to instructor (it creates the genai.Client internally)
        # Format: "google/model-name"
        # The genai client has no timeout unless given one (milliseconds), and
        # retries nothing unless given retry_options, which we leave unset.
        from google.genai import types as genai_types

        provider_string = f"google/{model_name}"
        self.instruct_client = instructor.from_provider(
            provider_string,
            async_client=True,
            api_key=api_key,
            http_options=genai_types.HttpOptions(timeout=int(timeout * 1000)),
        )
        # Store a reference to the genai module for potential direct access
        self.client = genai
        logger.info(f"Initialized native Google Gemini client with model={model_name}")

    # Required BaseService abstract methods

    def get_service_type(self) -> ServiceType:
        """Get the service type enum value."""
        return ServiceType.LLM

    def _get_actions(self) -> List[str]:
        """Get list of actions this service provides."""
        return [LLMCapabilities.CALL_LLM_STRUCTURED.value]

    def _check_dependencies(self) -> bool:
        """Check if all required dependencies are available."""
        # LLM service requires API key and circuit breaker to be functional
        has_api_key = bool(self.openai_config.api_key)
        circuit_breaker_ready = self.circuit_breaker is not None
        return has_api_key and circuit_breaker_ready

    # Override optional BaseService methods

    def _register_dependencies(self) -> None:
        """Register service dependencies."""
        super()._register_dependencies()
        if self.telemetry_service:
            self._dependencies.add("TelemetryService")

    async def _on_start(self) -> None:
        """Custom startup logic for LLM service."""
        logger.info(f"OpenAI Compatible LLM Service started with model: {self.model_name}")
        logger.info(f"Circuit breaker initialized: {self.circuit_breaker.get_stats()}")

    async def _on_stop(self) -> None:
        """Custom cleanup logic for LLM service."""
        await self.client.close()
        logger.info("OpenAI Compatible LLM Service stopped")

    def update_api_key(self, new_api_key: str) -> None:
        """Update the API key and reset circuit breaker.

        Called when Android TokenRefreshManager provides a fresh Google ID token.
        This is critical for ciris.ai proxy authentication which uses JWT tokens
        that expire after ~1 hour.
        """
        if not new_api_key:
            logger.warning("[LLM_TOKEN] Attempted to update with empty API key - ignoring")
            return

        # Describe the rotation without publishing either key. `[:20]` was 17
        # characters of secret for an `sk-` key, twice — and this path runs on
        # every hourly token refresh, so it wrote them repeatedly. Length plus
        # "did it actually change" answers what this log is for: confirming the
        # refresh took, and catching a refresh that handed back the same key.
        old_key_preview = f"len={len(self.openai_config.api_key)}" if self.openai_config.api_key else "None"
        new_key_preview = f"len={len(new_api_key)} (changed={new_api_key != self.openai_config.api_key})"

        # Update config
        self.openai_config.api_key = new_api_key

        # Update the OpenAI client's API key
        # The AsyncOpenAI client stores the key and uses it for all requests
        self.client.api_key = new_api_key

        # Also update instructor client if it has a reference to the key
        if hasattr(self.instruct_client, "client") and hasattr(self.instruct_client.client, "api_key"):
            self.instruct_client.client.api_key = new_api_key

        # Reset circuit breaker to allow immediate retry
        self.circuit_breaker.reset()

        logger.info(
            "[LLM_TOKEN] API key updated and circuit breaker reset:\n"
            "  Old key: %s\n"
            "  New key: %s\n"
            "  Circuit breaker state: %s",
            old_key_preview,
            new_key_preview,
            self.circuit_breaker.get_stats().get("state", "unknown"),
        )

    def update_base_url(self, new_base_url: str) -> None:
        """Move this service to a new base URL: its own setting changed.

        Called for a service built from the environment when the variable its base URL came from holds a new
        value (a settings change, or a .env migration to new infrastructure URLs). The config follows, so
        the next "is this the proxy" test is made on the URL the service now calls; and the failover list
        follows, so a later rotation cannot carry the service back to the endpoints of the URL it left.
        """
        old_base_url = str(self.client.base_url) if getattr(self.client, "base_url", None) else "None"

        if hasattr(self.client, "base_url"):
            self.client.base_url = new_base_url
        if hasattr(self.instruct_client, "client") and hasattr(self.instruct_client.client, "base_url"):
            self.instruct_client.client.base_url = new_base_url
        self.openai_config.base_url = new_base_url

        endpoints = [url.rstrip("/") for url in getattr(self, "_endpoint_urls", [])]
        if new_base_url.rstrip("/") in endpoints:
            self._current_endpoint_index = endpoints.index(new_base_url.rstrip("/"))
        else:
            self._endpoint_urls = [new_base_url]
            self._current_endpoint_index = 0

        logger.info(
            "[LLM_TOKEN] Base URL updated:\n" "  Old URL: %s\n" "  New URL: %s",
            old_base_url,
            new_base_url,
        )

    def follow_env_settings(self, base_url_env: Sequence[str], model_env: Sequence[str]) -> None:
        """Declare that this service was built from the process environment, and from which variables.

        Called by whoever built it, with the names it read. Today that is the primary (and its replicas, which
        share its config): `PUT /v1/setup/llm-config` rewrites the primary's key, base URL and model in .env
        and then writes `.config_reload`, and the reload is how the running primary takes them up. Every other
        service is built from something a reload does not touch, and keeps what it was built with.

        The values are remembered as read NOW. A reload applies a setting when the VARIABLE changed, not when
        the client happens to be on another URL: a primary that failed over to its second region is not
        pulled back to the first by every hourly token refresh.
        """
        self._base_url_env = tuple(base_url_env)
        self._model_env = tuple(model_env)
        self._base_url_setting = first_env(self._base_url_env)
        self._model_setting = first_env(self._model_env)
        self._built_from_env = True

    def _follow_provider(self, name: str) -> None:
        """Take up a change to a provider this service's client cannot call: build the client that can.

        From Groq to Mistral is another address for the same client. From Anthropic to a model on the person's own
        machine is another client. The running service kept the old one, so after Settings had said "saved" every
        message went on to Anthropic until the next start.
        """
        if not self._built_from_env:
            return
        chosen = _detect_provider_from_env()
        openai_kind = (LLMProvider.OPENAI, LLMProvider.OPENAI_COMPATIBLE)
        if chosen == self.openai_config.provider or {chosen, self.openai_config.provider} == set(openai_kind):
            return
        declared = _env("LLM_PROVIDER") or "openai"
        # First of all, because it may refuse: until then nothing here has changed.
        base_url = address_for(declared, first_env(PRIMARY_BASE_URL_ENV)) if chosen in openai_kind else None
        api_key = provider_api_key_from_env(chosen)
        model_name = first_env(PRIMARY_MODEL_ENV) or self.model_name
        budget = resolve_budget(declared, base_url)
        self.openai_config = self.openai_config.model_copy(
            update={
                "provider": chosen,
                "api_key": api_key,
                "base_url": base_url,
                "base_urls": None,
                "model_name": model_name,
                "timeout_seconds": int(budget.llm_http_timeout_s),
            }
        )
        self.provider = chosen
        self.model_name = model_name
        self._endpoint_urls = self.openai_config.get_effective_base_urls()
        self._current_endpoint_index = 0
        self._initialize_provider_client(chosen, api_key, base_url, model_name, self.openai_config.timeout_seconds)
        self.follow_env_settings(PRIMARY_BASE_URL_ENV if chosen in openai_kind else (), PRIMARY_MODEL_ENV)
        self.circuit_breaker.reset()
        logger.info("[LLM_TOKEN] %s now calls %s (%s)", name, chosen.value, base_url or "its own SDK")

    def _apply_own_settings(self, name: str) -> None:
        """Take up a change to THIS service's base URL or model. A service with no source of its own: nothing."""
        self._follow_provider(name)
        new_base_url = first_env(self._base_url_env)
        if new_base_url and new_base_url.rstrip("/") != self._base_url_setting.rstrip("/"):
            self._base_url_setting = new_base_url
            self.update_base_url(new_base_url)

        new_model = first_env(self._model_env)
        if new_model and new_model != self._model_setting:
            self._model_setting = new_model
            if new_model != self.model_name:
                old_model = self.model_name
                self.model_name = new_model
                self.openai_config.model_name = new_model
                logger.info(
                    "[LLM_TOKEN] %s model updated:\n  Old model: %s\n  New model: %s", name, old_model, new_model
                )
                # Reset circuit breaker since we're switching models
                self.circuit_breaker.reset()

    def listen_for_token_refresh(self, signal_bus: "ResourceSignalBus") -> bool:
        """Register this service's own handler for `token_refreshed`, if a refresh has anything to give it.

        EVERY place that builds a service calls this, whatever the service is; the service decides. It listens
        when it is on the CIRIS proxy (its credential is the hour-lived ID token) or when it was built from
        the environment (`follow_env_settings`). Any other service holds a key no refresh replaces, and is
        not registered. Returns whether it is registered.

        ONE HANDLER PER SERVICE. `handle_token_refreshed` is the only thing that swaps a service's key on a
        refresh, and the signal bus ignores a second registration of the same handler.

        THE BOOT WINDOW. The client renews its token at launch and may answer (`.config_reload`) while the
        services are still being built: the watcher reloads .env and emits to whoever is registered by then.
        A proxy service built from the env as it was before that answer, and registered after it, would hold
        the old token until the next refresh. The same goes for one restored from a provider record that
        stored the token of the day it was added. So a proxy service is given the token the environment
        selects NOW: the key only, never the base URL or the model.
        """
        base_url = getattr(self.openai_config, "base_url", None) or ""
        on_proxy = is_ciris_proxy_url(base_url)
        if not on_proxy and not self._built_from_env:
            return False

        signal_bus.register("token_refreshed", self.handle_token_refreshed)

        held = getattr(self.openai_config, "api_key", None)
        if on_proxy and isinstance(held, str):
            from ciris_engine.logic.utils.token_handshake import has_proxy_token, read_proxy_token

            current, source = read_proxy_token() if has_proxy_token() else ("", "")
            if current and current != held:
                logger.info(
                    "[TOKEN_HANDSHAKE] %s was built with a different token from the one selected now (%s); "
                    "updating it",
                    getattr(self, "service_name", type(self).__name__),
                    source,
                )
                self.update_api_key(current)
        return True

    async def handle_token_refreshed(self, signal: str, resource: str) -> None:
        """Handle the token_refreshed signal: take the new credential, and nothing that is not this service's.

        The client wrote a fresh ID token into .env and the ResourceMonitor reloaded the environment. This is
        the handler each service registers for itself (`listen_for_token_refresh`).

        WHAT A REFRESH CHANGES:
        - On the CIRIS proxy: the key, to the token the handshake selects. Every proxy service shares it.
        - Built from the environment (`follow_env_settings`, the primary): its OWN base URL and model, when
          the variable each came from changed; and, off the proxy, its own key.
        - Anything else: nothing. A service is never given another service's base URL, model or key.

        Args:
            signal: The signal name ("token_refreshed")
            resource: The resource that was refreshed ("openai_api_key")
        """
        # Named: a primary and a secondary on the proxy each handle the signal once, and their lines were
        # identical, which read as one service handling it twice.
        name = getattr(self, "service_name", type(self).__name__)
        logger.info("[LLM_TOKEN] %s received token_refreshed signal: %s for %s", name, signal, resource)

        # Its own settings first, so the credential below is the one for the URL it will now call.
        self._apply_own_settings(name)

        # Is this service on the CIRIS proxy (JWT auth via Google/Apple ID token)? The one predicate, the
        # same one that decided what the service was built with and whether it listens at all.
        base_url = getattr(self.openai_config, "base_url", "") or ""
        is_ciris_proxy = is_ciris_proxy_url(base_url)

        source_var = ""
        if is_ciris_proxy:
            # CIRIS proxy uses JWT auth (Google/Apple ID token).
            #
            # THREE NAMES, because three clients wrote three names. Android
            # writes CIRIS_BILLING_GOOGLE_ID_TOKEN, iOS writes
            # CIRIS_BILLING_APPLE_ID_TOKEN, and desktop wrote
            # CIRIS_BILLING_OAUTH_TOKEN — a variable nothing here had ever
            # read. So on desktop the whole refresh handshake completed
            # successfully and changed nothing: the client silently re-signed
            # in, rewrote .env, tripped the reload, and this method re-read the
            # SAME expired token, reported "unchanged", reset the breaker, and
            # 401'd again. Forever, from about an hour after setup.
            #
            # The desktop client now writes the Google name like Android does;
            # this reads the legacy name too so a client and an agent that
            # disagree about the version still recover.
            from ciris_engine.logic.utils.token_handshake import read_proxy_token

            new_api_key, source_var = read_proxy_token(current=self.openai_config.api_key or "")
        elif self._built_from_env:
            # Off the proxy and built from the environment: the key the environment holds for ITS provider,
            # resolved as boot resolved it. This read plain OPENAI_API_KEY for every service, whatever its
            # provider and whatever it was built from.
            new_api_key = provider_api_key_from_env(self.openai_config.provider)
        else:
            # Off the proxy with a key of its own (a secondary's CIRIS_OPENAI_API_KEY_2, a provider record).
            # Nothing a token refresh rewrote is this service's.
            logger.info("[LLM_TOKEN] %s is not on the CIRIS proxy and keeps its own key", name)
            return

        if not new_api_key:
            env_var = "CIRIS_BILLING_*_ID_TOKEN" if is_ciris_proxy else "API key for this provider"
            logger.warning("[LLM_TOKEN] No %s found in environment after refresh", env_var)
            return

        # Check if key actually changed
        key_changed = new_api_key != self.openai_config.api_key
        if key_changed:
            self.update_api_key(new_api_key)
        else:
            # SAY WHAT WAS ACTUALLY CHECKED. This branch is what a stranded
            # desktop user's log looked like for the whole outage, and it read
            # as routine housekeeping: a reload happened, nothing changed, the
            # breaker reset, the next call 401'd. Naming the variables that
            # were consulted separates "the client never wrote a new token"
            # from "the token is new and the provider still rejects it" — two
            # different problems that looked identical here.
            if is_ciris_proxy:
                logger.warning(
                    "[LLM_TOKEN] Reload produced NO new token — still holding the same value "
                    "(read %s). The client signalled a refresh but wrote nothing this agent "
                    "reads, so every proxy call will keep failing 401. Resetting the breaker "
                    "anyway so the next attempt is not suppressed.",
                    source_var or "no CIRIS_BILLING_* variable",
                )
            else:
                logger.info("[LLM_TOKEN] API key unchanged after refresh - resetting circuit breaker")
            self.circuit_breaker.reset()

        logger.info("[LLM_TOKEN] Token refresh complete - %s ready for requests", name)

    def _get_client(self) -> Any:
        """Return the LLM client instance (private method).

        Return type is Any because client can be AsyncOpenAI, AsyncAnthropic, or genai module.
        """
        return self.client

    async def is_healthy(self) -> bool:
        """Check if service is healthy - used by buses and registries."""
        # Call parent class health check first
        base_healthy = await super().is_healthy()
        # Also check circuit breaker status
        return base_healthy and self.circuit_breaker.is_available()

    def get_capabilities(self) -> ServiceCapabilities:
        """Get service capabilities with custom metadata."""
        # Get base capabilities
        capabilities = super().get_capabilities()

        # Add custom metadata using model_copy
        if capabilities.metadata:
            capabilities.metadata = capabilities.metadata.model_copy(
                update={
                    "model": self.model_name,
                    "instructor_mode": getattr(self.openai_config, "instructor_mode", "JSON"),
                    "timeout_seconds": getattr(self.openai_config, "timeout_seconds", 30),
                    "max_retries": self.max_retries,
                    "circuit_breaker_state": self.circuit_breaker.get_stats().get("state", "unknown"),
                }
            )

        return capabilities

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect service-specific metrics."""
        cb_stats = self.circuit_breaker.get_stats()

        # Calculate average response time
        avg_response_time_ms = 0.0
        if self._response_times:
            avg_response_time_ms = sum(self._response_times) / len(self._response_times)

        # Calculate API success rate
        api_success_rate = 0.0
        if self._total_api_calls > 0:
            api_success_rate = self._successful_api_calls / self._total_api_calls

        # Build custom metrics
        metrics = {
            # Circuit breaker metrics
            "circuit_breaker_state": (
                1.0 if cb_stats.get("state") == "open" else (0.5 if cb_stats.get("state") == "half_open" else 0.0)
            ),
            "consecutive_failures": float(cb_stats.get("consecutive_failures", 0)),
            "recovery_attempts": float(cb_stats.get("recovery_attempts", 0)),
            "last_failure_age_seconds": float(cb_stats.get("last_failure_age", 0)),
            "success_rate": cb_stats.get("success_rate", 1.0),
            "call_count": float(cb_stats.get("call_count", 0)),
            "failure_count": float(cb_stats.get("failure_count", 0)),
            # Performance metrics (no caching)
            "avg_response_time_ms": avg_response_time_ms,
            "max_response_time_ms": max(self._response_times) if self._response_times else 0.0,
            "min_response_time_ms": min(self._response_times) if self._response_times else 0.0,
            "total_api_calls": float(self._total_api_calls),
            "successful_api_calls": float(self._successful_api_calls),
            "api_success_rate": api_success_rate,
            # Model pricing info
            "model_cost_per_1k_tokens": 0.15 if "gpt-4o-mini" in self.model_name else 2.5,  # Cents
            "retry_delay_base": self.base_delay,
            "retry_delay_max": self.max_delay,
            # Model configuration
            "model_timeout_seconds": float(getattr(self.openai_config, "timeout_seconds", 30)),
            "model_max_retries": float(self.max_retries),
        }

        return metrics

    async def get_metrics(self) -> Dict[str, float]:
        """
        Get all LLM metrics including base, custom, and v1.4.3 specific metrics.
        """
        # Get all base + custom metrics
        metrics = self._collect_metrics()

        # Add v1.4.3 specific LLM metrics
        metrics.update(
            {
                "llm_requests_total": float(self._total_requests),
                "llm_tokens_input": float(self._total_input_tokens),
                "llm_tokens_output": float(self._total_output_tokens),
                "llm_tokens_total": float(self._total_input_tokens + self._total_output_tokens),
                "llm_cost_cents": self._total_cost_cents,
                "llm_errors_total": float(self._total_errors),
                "llm_uptime_seconds": self._calculate_uptime(),
            }
        )

        return metrics

    def _extract_json_from_response(self, raw: str) -> JSONExtractionResult:
        """Extract and parse JSON from LLM response (private method)."""
        return self._extract_json(raw)

    @classmethod
    def _extract_json(cls, raw: str) -> JSONExtractionResult:
        """Extract and parse JSON from LLM response (private method)."""
        json_pattern = r"```json\s*(\{.*?\})\s*```"
        match = re.search(json_pattern, raw, re.DOTALL)

        if match:
            json_str = match.group(1)
        else:
            json_str = raw.strip()
        try:
            parsed = json.loads(json_str)
            return JSONExtractionResult(success=True, data=ExtractedJSONData(**parsed))
        except json.JSONDecodeError:
            try:
                parsed_retry = json.loads(json_str.replace("'", '"'))
                return JSONExtractionResult(success=True, data=ExtractedJSONData(**parsed_retry))
            except json.JSONDecodeError:
                return JSONExtractionResult(
                    success=False, error="Failed to parse JSON", raw_content=raw[:200]  # First 200 chars
                )

    async def call_llm_structured(
        self,
        messages: List[MessageDict],
        response_model: Type[BaseModel],
        max_tokens: int = 1024,
        temperature: float = 0.0,
        thought_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Tuple[BaseModel, ResourceUsage]:
        """Make a structured LLM call with circuit breaker protection.

        Args:
            messages: List of message dicts for the LLM
            response_model: Pydantic model for structured response
            max_tokens: Maximum tokens in response
            temperature: Sampling temperature
            thought_id: Optional thought ID for tracing (last 8 chars used)
            task_id: Optional task ID for tracing (last 8 chars used)
        """
        self._track_request()
        self._total_requests += 1
        logger.debug(f"Structured LLM call for {response_model.__name__}")
        self.circuit_breaker.check_and_raise()

        retry_state = RetryState()

        # Merge consecutive same-role messages (system-system, user-user) before
        # dispatch. Strict OpenAI-compatible providers like DeepInfra reject
        # multiple system messages with HTTP 400 "System message must be at the
        # beginning." Merging is semantically equivalent — two system messages
        # concatenated with a blank line produce identical LLM behavior — and
        # makes CIRIS portable across lenient (OpenAI, OpenRouter) and strict
        # (DeepInfra) providers.
        messages = _coalesce_consecutive_roles(messages)

        async def _make_structured_call(
            msg_list: List[MessageDict],
            resp_model: Type[BaseModel],
            max_toks: int,
            temp: float,
        ) -> Tuple[BaseModel, ResourceUsage]:
            try:
                extra_kwargs = self._build_extra_kwargs(task_id, thought_id, resp_model.__name__, retry_state)
                image_count = _log_multimodal_content(msg_list, self.model_name, thought_id, resp_model.__name__)

                # Log request details for debugging local inference issues
                client_base_url = getattr(self.client, "base_url", None)
                client_timeout = getattr(self.client, "timeout", None)
                is_local = self._is_local_endpoint(str(client_base_url) if client_base_url else "")
                logger.info(
                    f"[LLM_REQUEST] model={self.model_name}, base_url={client_base_url}, "
                    f"timeout={client_timeout}, response_model={resp_model.__name__}, "
                    f"msg_count={len(msg_list)}, thought_id={thought_id}, is_local={is_local}, "
                    f"extra_body={extra_kwargs.get('extra_body')}"
                )

                # Google/Gemini uses generation_config dict instead of direct params
                if self.provider == LLMProvider.GOOGLE:
                    extra_kwargs["generation_config"] = {
                        "temperature": temp,
                        "max_output_tokens": max_toks,
                    }
                    # Override safety settings to avoid HARM_CATEGORY_JAILBREAK which
                    # is in the SDK but not supported by all API versions
                    extra_kwargs["safety_settings"] = {
                        "HARM_CATEGORY_HARASSMENT": "BLOCK_NONE",
                        "HARM_CATEGORY_HATE_SPEECH": "BLOCK_NONE",
                        "HARM_CATEGORY_SEXUALLY_EXPLICIT": "BLOCK_NONE",
                        "HARM_CATEGORY_DANGEROUS_CONTENT": "BLOCK_NONE",
                    }
                    token_param = {}
                    temp_param = {}
                else:
                    token_param = {"max_tokens": max_toks}
                    temp_param = {"temperature": temp}

                # Seed plumbing (#975, FSD §14 step 6): transmitted ONLY when
                # explicitly configured, on the OpenAI-compatible path only.
                # A regime manifest that pins `seed` is refused unless the
                # runtime actually sends it (enforced-or-refused, set-equality
                # [M-6/M-N3]); this is the sending half. Opt-in on purpose:
                # some OpenAI-compatible providers reject unknown params, and
                # under a pinned manifest that rejection must be a loud
                # per-call failure, never a silently-dropped pin.
                seed_param: Dict[str, int] = {}
                _seed_env = os.environ.get("CIRIS_LLM_SEED", "")
                if _seed_env and token_param:  # token_param empty == gemini branch; seed is OpenAI-path only
                    try:
                        seed_param = {"seed": int(_seed_env)}
                    except ValueError:
                        raise RuntimeError(
                            f"CIRIS_LLM_SEED must be an integer, got {_seed_env!r} — "
                            f"refusing to run with an unparseable determinism pin"
                        )

                import time as _time

                _call_start = _time.monotonic()
                logger.debug("[LLM_REQUEST] Starting instructor call...")

                try:
                    # max_retries: instructor's native reask, and ONLY that.
                    # On schema mismatch instructor injects a per-provider
                    # remediation message ("Validation Error found:\n...") and
                    # re-calls. Transport errors are NOT retried here (see
                    # _instructor_reask_policy); they surface on first
                    # occurrence. Our outer `_retry_with_backoff` handles
                    # remediable 400s (context_length, content_filter) with
                    # CIRIS-specific remediation per `LLM_ERROR_REMEDIATIONS`.
                    instruct_client = self._select_instruct_client(resp_model)
                    response, completion = await instruct_client.chat.completions.create_with_completion(
                        model=self.model_name,
                        messages=cast(Any, msg_list),
                        response_model=resp_model,
                        max_retries=_instructor_reask_policy(),
                        **temp_param,
                        **token_param,
                        **seed_param,
                        **extra_kwargs,
                    )
                except Exception as inst_exc:
                    # Llama-family JSON-mode bug recovery: scout/llama-4 in
                    # JSON mode on OpenRouter routinely emit a JSON body
                    # missing the leading `{` — content like
                    #   `"selected_action": "speak", ...}`
                    # Instructor parses this as `Invalid JSON: expected
                    # value at line 1 column 1`. The fix is purely a
                    # parsing-layer concern — prepend `{` and re-parse with
                    # Pydantic. We do this BEFORE the general exception
                    # handler so a clean recovery doesn't get swallowed.
                    recovered = _try_recover_missing_brace(inst_exc, resp_model)
                    if recovered is not None:
                        response, completion = recovered
                        logger.info(
                            f"[LLM_RECOVERY] Recovered from missing-leading-brace JSON "
                            f"for {resp_model.__name__} (thought_id={thought_id})"
                        )
                    else:
                        # instructor >= 1.17 wraps non-retryable provider/transport
                        # errors in InstructorRetryException even when our tenacity
                        # policy does not retry them. Unwrap so the specific handlers
                        # below see the underlying SDK error directly (#1383).
                        cause = inst_exc.__cause__
                        if (
                            _is_instructor_retry_exception(inst_exc)
                            and isinstance(cause, Exception)
                            and isinstance(cause, (AuthenticationError, BadRequestError) + _transport_error_types())
                        ):
                            raise cause
                        raise

                _call_duration = _time.monotonic() - _call_start
                logger.info(f"[LLM_REQUEST] Instructor call completed in {_call_duration:.2f}s")
                self._log_completion_details(completion, image_count, thought_id)
                sent = self._sampling_sent(temp, max_toks, seed_param.get("seed"), completion)
                return await self._process_successful_response(response, completion, sent)

            except AuthenticationError as e:
                self._handle_auth_error(e)
                raise

            except _transport_error_types() as e:
                # The provider did not answer. Raise on the FIRST occurrence,
                # in the same shape these errors had when instructor wrapped
                # them: TimeoutError for a timeout (the wording the conscience
                # fail-closed path and _categorize_llm_error key on), and a
                # circuit-breaker failure recorded for everything but a 429.
                # Retrying is the enclosing stage's per-try's job (#1186).
                self._handle_provider_error(e)
                self._raise_categorized(e, resp_model.__name__, thought_id=thought_id, already_tracked=True)

            except BadRequestError:
                # Re-raise raw so `_retry_with_backoff` can categorize it via
                # `_categorize_llm_error` and inject the matching remediation
                # message on the next attempt. If we routed BadRequestError
                # through `_handle_general_exception` like every other
                # Exception subclass, it would be wrapped as a generic
                # `RuntimeError`, the categorization would never see the
                # original 4xx body, and the retry-with-remediation path
                # added in 2.7.4 would never fire — exactly the regression
                # flagged by the release/2.7.4 PR review.
                raise

            except Exception as e:
                # A provider spending-limit refusal (402/403 with a
                # limit_source): categorized by its structure, never trips the
                # breaker when it is the transient in-flight budget (#1366).
                limit = provider_limit_fault(e)
                if limit is not None:
                    self._raise_provider_limit(e, limit, resp_model.__name__, thought_id)
                self._handle_general_exception(e, resp_model.__name__)
                raise  # Should not reach here as _handle_general_exception always raises

        # Multi-endpoint failover: try each endpoint before giving up
        last_exception: Optional[Exception] = None
        endpoints_tried = 0
        max_endpoint_attempts = max(len(self._endpoint_urls), 1)

        while endpoints_tried < max_endpoint_attempts:
            current_endpoint = self._get_current_endpoint()
            endpoints_tried += 1

            try:
                result = await self._retry_with_backoff(
                    _make_structured_call, messages, response_model, max_tokens, temperature, retry_state=retry_state
                )
                # Success! Record it and reset retry state for next call
                if current_endpoint:
                    self._record_endpoint_success(current_endpoint)
                return result

            except CircuitBreakerError:
                logger.warning("LLM service circuit breaker is open, failing fast")
                raise

            except ProviderLimitError:
                # A spending limit is the ACCOUNT's, not this endpoint's: rotating
                # endpoints would only repeat the refusal. The LLM bus decides
                # whether it is worth waiting for (the in-flight budget only).
                raise

            except BadRequestError as e:
                # `_retry_with_backoff` has had its remediation attempt (or
                # judged the 400 not remediable). Name the fault the way every
                # other failure is named (#1066) rather than leak the raw 400.
                self._raise_categorized(e, response_model.__name__, thought_id=thought_id)

            except TimeoutError as e:
                last_exception = e
                if current_endpoint:
                    self._record_endpoint_failure(current_endpoint)
                # Try next endpoint if available
                if self._rotate_to_next_endpoint():
                    logger.info(
                        f"[MULTI_ENDPOINT] Timeout on {current_endpoint}, "
                        f"trying next endpoint (attempt {endpoints_tried + 1}/{max_endpoint_attempts})"
                    )
                    retry_state = RetryState()
                    continue
                logger.warning("LLM structured service timeout, no more endpoints to try")
                raise

            except (RuntimeError, APIConnectionError, InternalServerError) as e:
                last_exception = e
                if current_endpoint:
                    self._record_endpoint_failure(current_endpoint)
                # Try next endpoint if available (but not for auth errors)
                error_str = str(e).lower()
                is_auth_error = "401" in error_str or "authentication" in error_str
                if not is_auth_error and self._rotate_to_next_endpoint():
                    logger.info(
                        f"[MULTI_ENDPOINT] Error on {current_endpoint}, "
                        f"trying next endpoint (attempt {endpoints_tried + 1}/{max_endpoint_attempts})"
                    )
                    retry_state = RetryState()
                    continue
                raise

        # All endpoints exhausted
        if last_exception:
            raise last_exception
        raise RuntimeError("All endpoints exhausted without success")

    def _raise_provider_limit(
        self, e: Exception, fault: ProviderLimitFault, resp_model_name: str, thought_id: Optional[str]
    ) -> NoReturn:
        """Record and raise a provider spending-limit refusal as a ProviderLimitError.

        The transient in-flight budget is not the provider failing: it logs a
        WARNING and leaves the circuit breaker alone, exactly like a 429. Every
        other limit (balance, key limit, a request too big for the budget)
        cannot be waited out, so it is an ERROR and a breaker failure, as every
        402 was before.
        """
        self._track_error(e)
        self._total_errors += 1
        self.last_error = fault.describe()
        self.last_fault_code = fault.code.value
        self.last_fault_at = time.monotonic()
        where = (
            f"model={self.model_name} provider={self.openai_config.base_url or 'default'} "
            f"response_model={resp_model_name}" + (f" thought={thought_id}" if thought_id else "")
        )
        if fault.retryable:
            logger.warning(
                "LLM provider in-flight budget full (%s, retry_after=%s) -- transient, NOT a breaker failure: %s",
                fault.limit_source,
                fault.retry_after_s,
                where,
            )
        elif fault.code is ProviderLimitFaultCode.REQUEST_TOO_LARGE:
            # One request's size, not the provider failing: like a
            # context-length 400, it must not open the breaker for the small
            # calls that would succeed.
            logger.error(
                "LLM provider spending limit (%s, NOT a breaker failure): %s -- %s",
                fault.code.value,
                fault.describe(),
                where,
            )
        else:
            self.circuit_breaker.record_failure()
            logger.error("LLM provider spending limit (%s): %s -- %s", fault.code.value, fault.describe(), where)
        raise ProviderLimitError(fault) from e

    @staticmethod
    def _endpoint_host(base_url: str) -> str:
        """The HOST of an endpoint, lowercased — never a substring of the URL.

        ``"api.openai.com" in base_url`` is also true for
        ``https://api.openai.com.attacker.example/v1`` and for any URL that
        merely mentions the name in a path or query, so provider dispatch keyed
        on a substring can be steered by a hostile base_url. CodeQL calls this
        incomplete-url-substring-sanitization; it is right.
        """
        from urllib.parse import urlsplit

        raw = (base_url or "").strip()
        if not raw:
            return ""
        if "://" not in raw:
            raw = "//" + raw
        try:
            return (urlsplit(raw).hostname or "").lower()
        except ValueError:
            return ""

    @staticmethod
    def _host_is(host: str, domain: str) -> bool:
        """Exact host, or a subdomain of it — never a lookalike suffix."""
        return host == domain or host.endswith("." + domain)

    @staticmethod
    def _build_reasoning_off_extras(base_url: str, model_name: str) -> Dict[str, Any]:
        """Return the ``extra_body`` keys that disable reasoning for this
        specific (provider, model) combination.

        There is NO universal off-switch. Every provider has its own enum
        and 422s on keys it doesn't know:

        * Together (Kimi family) needs ``thinking.type=disabled`` — vLLM key
          is silently ignored.
        * Together (vLLM-served: gemma-4, qwen3+, deepseek) needs
          ``chat_template_kwargs.enable_thinking=False`` — Kimi key is
          silently ignored. Live A/B (2.7.4) confirmed the Kimi key alone
          leaves gemma-4 reasoning ON (~20s baseline) vs ~3s with vLLM key.
        * DeepInfra (vLLM-served) takes the same vLLM key.
        * OpenRouter normalizes via ``reasoning.enabled=False``.
        * OpenAI o-series / gpt-5 takes ``reasoning_effort="minimal"``
          (rejects the field on 4o/4-turbo). Groq has the same field name
          but a different enum (``low|medium|high|xhigh|none``) and 422s
          on ``minimal`` — verified live 2.7.4, scout cell circuit-broke
          every call.
        * Groq's only output-suppression knob is ``reasoning_format=hidden``,
          which only applies to its reasoning models (qwen reasoning,
          gpt-oss). Sending it to Llama-4-scout (a non-reasoning model)
          may 422; we omit it because llama-scout doesn't reason anyway.
        * CIRIS proxy / Anthropic SDK paths don't use OpenAI-style
          extra_body for reasoning toggles.
        * Local endpoints (vLLM, llama.cpp, ollama) take the vLLM key —
          this also fixes Gemma-4 putting responses in
          ``reasoning_content`` instead of ``content`` when thinking is on.

        Pydantic AI and OpenRouter both do this same per-provider dispatch
        internally (verified via their docs); there is no shortcut to a
        single universal payload.
        """
        base = (base_url or "").lower()
        model = (model_name or "").lower()
        host = OpenAICompatibleClient._endpoint_host(base_url)
        is_host = OpenAICompatibleClient._host_is

        if is_host(host, "openrouter.ai"):
            # `reasoning.enabled=false` is OpenRouter's documented switch and it
            # works: live A/B on qwen3-32b, 100 reasoning tokens / 4.1s ->
            # 0 tokens / 1.5s.
            #
            # DO NOT ALSO SEND chat_template_kwargs HERE. OpenRouter does not
            # document that parameter, and adding it alongside the real switch
            # measurably UN-disables reasoning: same model, same call, 0 tokens
            # became 229 and 1.5s became 7.3s. A key that looks harmless because
            # "unknown keys are ignored" is not ignored on this hop.
            #
            # Some endpoints refuse to be quiet: DeepSeek-R1 answers
            # `400 Reasoning is mandatory for this endpoint and cannot be
            # disabled`, so asking turns every call into a hard failure instead
            # of a slow one. For those, ask only that the reasoning be left OUT
            # of the response, which they accept.
            if any(t in model for t in ("deepseek-r1", "-r1", ":thinking", "-thinking")):
                return {"reasoning": {"exclude": True}}
            # A model that has already refused (e.g. anthropic/claude-sonnet-5.5):
            # the least reasoning it accepts, not off.
            if model in _REASONING_MANDATORY_MODELS:
                return {k: dict(v) for k, v in _OPENROUTER_MINIMAL_REASONING.items()}
            # ADHERENCE IS UPSTREAM-DEPENDENT, and no request-side key fixes
            # that. Same model, same payload, four calls, reading the `provider`
            # field OpenRouter returns:
            #   SiliconFlow -> 0 reasoning tokens (honours it)
            #   Nebius      -> 130-301 tokens (ignores it)
            #   DeepInfra   -> 296 tokens (ignores it)
            # `provider.require_parameters=true` does NOT restrict routing to
            # the ones that honour it — measured, still landed on Nebius. The
            # only real lever is routing itself: OPENROUTER_IGNORE_PROVIDERS /
            # OPENROUTER_PROVIDER_ORDER, which this module already sends.
            return {"reasoning": {"enabled": False}}

        if is_host(host, "together.xyz") or is_host(host, "together.ai"):
            # Models live in BOTH families on this endpoint; layer both keys.
            # Each is silently ignored by the family that doesn't honour it.
            return {
                "thinking": {"type": "disabled"},
                "chat_template_kwargs": {"enable_thinking": False},
            }

        if is_host(host, "deepinfra.com"):
            # vLLM-backed; same key as Together's vLLM family. Add
            # `reasoning.enabled` for newer DeepSeek-V3.1+ which honours it.
            return {
                "chat_template_kwargs": {"enable_thinking": False},
                "reasoning": {"enabled": False},
            }

        if is_host(host, "groq.com"):
            # Non-reasoning models (llama-scout) have nothing to disable, and
            # unknown keys risk a 422, so they still get {}.
            #
            # Reasoning models DID get {} too, which is how gpt-oss shipped with
            # thinking fully on. Live measurement fixes the value:
            #   reasoning_effort="none"     -> 400, `must be one of low, medium,
            #                                  or high` (Groq has NO none — the
            #                                  older comment here claimed it did)
            #   reasoning_format="hidden"   -> accepted, 57 reasoning tokens:
            #                                  hides the text, still pays for it
            #   reasoning_effort="low"      -> accepted, 40 tokens -> 6
            # So "low" is the real floor on this provider. CIRIS does its own
            # reasoning in the DMA pipeline; we want the model's kept minimal.
            #
            # THE ENUM IS PER MODEL, NOT PER PROVIDER. The gpt-oss measurement
            # above is not Groq's enum, it is gpt-oss's. qwen3.6 on Groq takes
            # only `none|default`, and "low" is a hard 400:
            #   `reasoning_effort` must be one of `none` or `default`
            # seen on prod echo-speculative-4fc6ru (2.16.5, qwen/qwen3.6-27b
            # as the secondary). Every secondary call failed, 2.9.38 did not.
            # For qwen, "none" is the floor and actually turns thinking off.
            if "qwen" in model:
                return {"reasoning_effort": "none"}
            if any(t in model for t in ("gpt-oss", "deepseek", "reason")):
                return {"reasoning_effort": "low"}
            return {}

        # An EMPTY base_url is not "unknown" — it is OpenAI. The SDK defaults to
        # api.openai.com/v1 when none is given, which is the single most common
        # configuration there is, and it used to fall all the way through to the
        # unknown-endpoint default and send nothing. So gpt-5 / o-series reasoned
        # at full effort on the default config, which is exactly the tax this
        # whole map exists to remove.
        if is_host(host, "openai.com") or not host:
            # Only the reasoning families accept `reasoning_effort`; 4o/4-turbo
            # 400 on the field, so they still get nothing.
            #
            # The value is NOT one enum across the families. Measured live:
            #   gpt-5.2 + "minimal" -> 400 `does not support 'minimal' with
            #                          this model. Supported values are: 'none'…`
            #   gpt-5.2 + "none"    -> 0 reasoning tokens, 563ms (the floor)
            #   gpt-5.2 + "low"     -> 7 reasoning tokens, 1197ms
            # We shipped "minimal" for the whole set, which means every gpt-5
            # call was a hard 400 — not slow, broken.
            if "gpt-5" in model:
                return {"reasoning_effort": "none"}
            if any(t in model for t in ("o1", "o3", "o4")):
                # The o-series enum is low|medium|high — "low" is its floor.
                return {"reasoning_effort": "low"}
            return {}

        if is_host(host, "googleapis.com"):
            # Gemini through the OpenAI-compat shim. Two knobs exist and they
            # CONFLICT — `reasoning_effort` and `thinking_config`
            # (thinking_budget / thinking_level) cannot both be sent — so send
            # exactly one: `reasoning_effort="none"`, which Google documents as
            # the OpenAI-surface way to turn thinking off on 2.5-class models.
            #
            # 2.5 Pro and the 3.x family CANNOT turn thinking off at all, and
            # the shim is strict about the enum it accepts per model, so for
            # those we send nothing rather than earn a 400 on every call. This
            # branch existing at all is the fix: Google fell through to the
            # unknown-endpoint default and shipped with thinking ON, which is
            # the 30-60s-per-call tax this whole map exists to avoid.
            cannot_disable = "2.5-pro" in model or "gemini-3" in model
            return {} if cannot_disable else {"reasoning_effort": "none"}

        if is_host(host, "ciris.ai") or host.startswith("ciris-services"):
            # Already-wrapped CIRIS proxy: no native reasoning toggle.
            return {}

        if is_host(host, "anthropic.com"):
            # Claude 5-series models think by default, and some cannot turn it
            # off at all. These are top-level Messages API fields; the SDK
            # merges extra_body into the request body, and the HTTPS shim
            # forwards them. See claude_reasoning_off for the per-model table.
            from .anthropic_http import claude_reasoning_off

            return claude_reasoning_off(model_name)

        # Positively-identified local endpoint (vLLM/llama.cpp/ollama/LM
        # Studio): send the vLLM key. CIRIS owns reasoning via the DMA
        # pipeline; we turn the model's own reasoning off.
        # See docs/GEMMA_4_COMPATIBILITY.md (response goes to
        # reasoning_content instead of content when thinking is enabled
        # on local Gemma-4).
        if OpenAICompatibleClient._is_local_url(base):
            return {"chat_template_kwargs": {"enable_thinking": False}}

        # Truly unknown endpoint (or empty base_url that defaults to
        # OpenAI's standard /v1). Send NOTHING — strict OpenAI-compatible
        # providers reject unknown request keys with 400, and any
        # endpoint we haven't explicitly classified should not be assumed
        # vLLM. If a future deployment needs a toggle here, add it as an
        # explicit branch above keyed on a recognizable base_url
        # substring.
        return {}

    def _build_extra_kwargs(
        self,
        task_id: Optional[str],
        thought_id: Optional[str],
        resp_model_name: str,
        retry_state: RetryState,
    ) -> Dict[str, Any]:
        """Build extra kwargs for the LLM API call based on provider.

        Reasoning is disabled per-endpoint via ``_build_reasoning_off_extras``
        (each provider has its own enum; sending one universal payload 422s on
        Groq — verified live 2.7.4). Provider branches add their own extras
        (CIRIS proxy metadata, OpenRouter routing config) on top.
        """
        extra_kwargs: Dict[str, Any] = {}
        base_url = self.openai_config.base_url or ""

        # Shared with setup validation — see build_request_extra_body. The
        # `data_collection` guard lives in there, because a ZDR-only config must
        # still emit the provider block; omitting it from that condition would
        # let the promise exist on the model and never reach the wire.
        extra_body: Dict[str, Any] = build_request_extra_body(
            base_url,
            self.model_name or "",
            require_zero_data_retention=self.openai_config.require_zero_data_retention,
        )

        if "ciris.ai" in base_url or "ciris-services" in base_url:
            metadata = _build_ciris_proxy_metadata(task_id, thought_id, retry_state, resp_model_name)
            extra_body["metadata"] = metadata.model_dump()
        elif self._is_local_endpoint(base_url):
            logger.debug(
                f"[LOCAL_LLM] Disabled model reasoning for model={self.model_name} "
                f"on local endpoint={base_url} (CIRIS provides reasoning structure)"
            )

        if getattr(self, "provider", None) == LLMProvider.ANTHROPIC:
            # The Anthropic provider usually has no base_url, so the host-keyed
            # policy above never sees it. Ask for reasoning off by model.
            from .anthropic_http import claude_reasoning_off

            extra_body.update(claude_reasoning_off(self.model_name))
        extra_kwargs["extra_body"] = extra_body
        return extra_kwargs

    @staticmethod
    def _is_local_url(base_url: str) -> bool:
        """Is this URL a local LLM server (vLLM, llama.cpp, Ollama, LM Studio)?

        Delegates to the one provider classifier (``classify_provider``,
        ciris_engine/logic/config/llm_budget.py, #1186) so the reasoning-off
        decision and the time budget can never disagree about what is local.
        Callable from static contexts (``_build_reasoning_off_extras``).
        """
        if not base_url:
            return False
        return classify_provider(None, base_url) is ProviderClass.LOCAL

    def _is_local_endpoint(self, base_url: str) -> bool:
        """Instance form of :meth:`_is_local_url`, used for request logging."""
        return self._is_local_url(base_url)

    def _log_completion_details(self, completion: Any, image_count: int, thought_id: Optional[str]) -> None:
        """Log completion details for debugging."""
        if image_count > 0:
            actual_model = getattr(completion, "model", "unknown")
            logger.info(
                f"[VISION_DEBUG] Proxy response: requested={self.model_name}, "
                f"actual_model={actual_model}, thought_id={thought_id}"
            )

        provider_name = getattr(completion, "provider", None)
        base_url = self.openai_config.base_url or ""
        if provider_name and "openrouter.ai" in base_url:
            logger.info(f"[OPENROUTER] SUCCESS - Provider: {provider_name}, Model: {self.model_name}")

    def _sampling_sent(
        self, temperature: float, max_tokens: int, seed: Optional[int], completion: Any
    ) -> LLMCallSampling:
        """What this call put on the wire, per client path, and who served it.

        Claude over HTTPS (``AnthropicHTTPInstructor``) sends no temperature
        and no seed; Gemini takes temperature and max tokens in its
        generation_config and is never sent a seed. Every other path sends all
        three as given (seed only when ``CIRIS_LLM_SEED`` is set).
        """
        from .anthropic_http import AnthropicHTTPInstructor

        if isinstance(self.instruct_client, AnthropicHTTPInstructor):
            temperature_sent: Optional[float] = None
            seed = None
        else:
            temperature_sent = temperature
        served_by = getattr(completion, "provider", None)
        served_model = getattr(completion, "model", None)
        return LLMCallSampling(
            temperature=temperature_sent,
            seed=seed,
            max_tokens=max_tokens,
            served_by=served_by if isinstance(served_by, str) and served_by else None,
            served_model=served_model if isinstance(served_model, str) and served_model else None,
        )

    async def _process_successful_response(
        self, response: BaseModel, completion: Any, sent: Optional[LLMCallSampling] = None
    ) -> Tuple[BaseModel, ResourceUsage]:
        """Process a successful LLM response and return usage data."""
        self.circuit_breaker.record_success()
        self.last_success_at = time.monotonic()
        KEY_OWNERS.accepted(self.openai_config.base_url, self.openai_config.api_key)
        _record_raw_completion_text(completion)
        if getattr(completion, "model", None) == MOCK_MODEL_NAME:
            mark_mock_llm_active("the mock LLM server's answer")

        # Handle different response formats - Google uses usage_metadata, OpenAI uses usage
        if hasattr(completion, "usage_metadata"):
            # Google genai format
            usage = completion.usage_metadata
            prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0
            completion_tokens = getattr(usage, "candidates_token_count", 0) or 0
        elif hasattr(completion, "usage"):
            # OpenAI format
            usage = completion.usage
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        else:
            # No usage info available
            prompt_tokens = 0
            completion_tokens = 0

        usage_obj = self.pricing_calculator.calculate_cost_and_impact(
            model_name=self.model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            provider_name="openai",
        )

        if sent is not None:
            usage_obj = usage_obj.model_copy(update={"sampling": sent})

        self._total_input_tokens += prompt_tokens
        self._total_output_tokens += completion_tokens
        self._total_cost_cents += usage_obj.cost_cents

        # Record token usage in telemetry
        if self.telemetry_service and usage_obj.tokens_used > 0:
            await self.telemetry_service.record_metric("llm_tokens_used", usage_obj.tokens_used)
            await self.telemetry_service.record_metric("llm_api_call_structured")

        return response, usage_obj

    def _handle_auth_error(self, e: AuthenticationError) -> None:
        """Handle authentication errors (401)."""
        self._track_error(e)
        self._total_errors += 1
        # Record the fault HERE too. This handler is a SIBLING of `except
        # Exception`, so it is matched first and never reaches
        # _handle_general_exception — recording only there left the two most
        # user-visible faults (a rejected key, a provider outage) invisible to
        # the health ladder, and left a stale earlier code on screen: correct
        # the model and then present a bad key, and the UI still says "change
        # the model". _root_provider_fault returns "" when it cannot name the
        # fault, which correctly falls back to the provider's own words.
        self.last_error = _root_provider_error(e)
        self.last_fault_code = _root_provider_fault(e)
        self.last_fault_at = time.monotonic()
        base_url = self.openai_config.base_url or ""

        # The one predicate. This looked for the substring ciris.ai in the URL, which no proxy host has
        # matched since the proxy moved to the ciris-services hosts: a 401 from the proxy was reported as an
        # invalid API key and never asked the client for a new token.
        if is_ciris_proxy_url(base_url):
            self.circuit_breaker.force_open(reason="CIRIS proxy 401 - billing or token error")
            logger.error(
                f"LLM AUTHENTICATION ERROR (401) - CIRIS proxy billing or token error.\n"
                f"  Model: {self.model_name}\n"
                f"  Provider: {base_url}\n"
                f"  Circuit breaker forced open immediately.\n"
                f"  Writing token refresh signal..."
            )
            self._signal_token_refresh_needed()
        else:
            self.circuit_breaker.record_failure()
            logger.error(
                f"LLM AUTHENTICATION ERROR (401) - Invalid API key.\n"
                f"  Model: {self.model_name}\n"
                f"  Provider: {base_url}\n"
                f"  Error: {e}"
            )

    def _handle_provider_error(self, e: Exception) -> None:
        """Handle provider-specific errors (connection, rate limit, internal server)."""
        self._track_error(e)
        self._total_errors += 1
        # Record the fault HERE too. This handler is a SIBLING of `except
        # Exception`, so it is matched first and never reaches
        # _handle_general_exception — recording only there left the two most
        # user-visible faults (a rejected key, a provider outage) invisible to
        # the health ladder, and left a stale earlier code on screen: correct
        # the model and then present a bad key, and the UI still says "change
        # the model". _root_provider_fault returns "" when it cannot name the
        # fault, which correctly falls back to the provider's own words.
        self.last_error = _root_provider_error(e)
        self.last_fault_code = _root_provider_fault(e)
        self.last_fault_at = time.monotonic()

        error_details = {
            "error_type": type(e).__name__,
            "model": self.model_name,
            "base_url": self.openai_config.base_url or "default",
            "circuit_breaker_state": self.circuit_breaker.state.value,
        }

        if isinstance(e, RateLimitError):
            logger.warning(
                f"LLM RATE LIMIT (429) - NOT counting as CB failure. Provider: {error_details['base_url']}, "
                f"Model: {error_details['model']}. Will be retried by LLM bus. Error: {e}"
            )
        elif isinstance(e, InternalServerError):
            self._handle_internal_server_error(e, error_details)
        elif isinstance(e, APIConnectionError):
            logger.error(
                f"LLM CONNECTION ERROR - Provider: {error_details['base_url']}, "
                f"Model: {error_details['model']}, CB State: {error_details['circuit_breaker_state']}. "
                f"Failed to connect to provider: {e}"
            )
        else:
            logger.error(
                f"LLM API ERROR ({error_details['error_type']}) - Provider: {error_details['base_url']}, "
                f"Model: {error_details['model']}, CB State: {error_details['circuit_breaker_state']}. "
                f"Error: {e}"
            )

    def _handle_internal_server_error(self, e: InternalServerError, error_details: Dict[str, Any]) -> None:
        """Handle internal server errors, including billing errors."""
        error_str = str(e).lower()

        if "billing service error" in error_str or "billing error" in error_str:
            from ciris_engine.logic.adapters.base_observer import BillingServiceError

            self.circuit_breaker.force_open(reason="Billing service error")
            logger.error(
                f"LLM BILLING ERROR - Provider: {error_details['base_url']}, "
                f"Model: {error_details['model']}. Billing service returned error: {e}"
            )
            raise BillingServiceError(
                message=f"LLM billing service error. Please check your account status or try again later. Details: {e}",
                status_code=402,
            ) from e
        else:
            logger.error(
                f"LLM PROVIDER ERROR (500) - Provider: {error_details['base_url']}, "
                f"Model: {error_details['model']}, CB State: {error_details['circuit_breaker_state']}. "
                f"Provider returned internal server error: {e}"
            )

    def _raise_categorized(
        self,
        e: Exception,
        resp_model_name: str,
        *,
        thought_id: Optional[str] = None,
        already_tracked: bool = False,
    ) -> NoReturn:
        """Log, record and re-raise a provider failure in its categorized form.

        The same categorization instructor-wrapped failures always got: a
        TimeoutError for a timeout, RuntimeError naming 503 / 429 / context
        length / content filter otherwise, a circuit-breaker failure for
        everything but a rate limit, and the original error as the cause.
        """
        if not already_tracked:
            self._track_error(e)
            self._total_errors += 1
            self.last_error = _root_provider_error(e)
            self.last_fault_code = _root_provider_fault(e)
            self.last_fault_at = time.monotonic()
        error_context = LLMErrorContext(
            model=self.model_name,
            provider=self.openai_config.base_url or "default",
            response_model=resp_model_name,
            circuit_breaker_state=self.circuit_breaker.state.value,
            consecutive_failures=self.circuit_breaker.consecutive_failures,
            thought_id=thought_id,
        )
        if _is_timeout_exception(e) and not _is_timeout_error(str(e).lower()):
            # The handler below categorizes by message; say what the type already knows.
            logger.error(
                "LLM call FAILED — model=%s provider=%s response_model=%s: %s (timeout)",
                error_context.model,
                error_context.provider,
                resp_model_name,
                type(e).__name__,
            )
            self.circuit_breaker.record_failure()
            raise TimeoutError("LLM API timeout") from e
        _handle_instructor_retry_exception(e, error_context, self.circuit_breaker)
        raise RuntimeError(f"LLM call failed ({type(e).__name__})") from e  # pragma: no cover - handler always raises

    def _handle_general_exception(self, e: Exception, resp_model_name: str) -> None:
        """Handle general exceptions including instructor retry exceptions."""
        # Check if this is an instructor retry exception
        if _is_instructor_retry_exception(e):
            self._track_error(e)
            self._total_errors += 1
            error_context = LLMErrorContext(
                model=self.model_name,
                provider=self.openai_config.base_url or "default",
                response_model=resp_model_name,
                circuit_breaker_state=self.circuit_breaker.state.value,
                consecutive_failures=self.circuit_breaker.consecutive_failures,
            )
            self.last_error = _root_provider_error(e)
            self.last_fault_code = _root_provider_fault(e)
            self.last_fault_at = time.monotonic()
            _handle_instructor_retry_exception(e, error_context, self.circuit_breaker)

        # Generic exception handling
        self._track_error(e)
        self._total_errors += 1
        # REMEMBER WHAT THE PROVIDER SAID (CIRISAgent#1062 follow-up).
        #
        # /v1/system/health reports "no LLM provider is answering" and, before
        # this, could say nothing about WHY — so a revoked key and an unknown
        # model produced the same sentence, pointing the reader at their network.
        # The provider's own words are already unwrapped for the log; keeping the
        # last one lets the health warning name the actual fault.
        self.last_error = _root_provider_error(e)
        # …AND the structured slug, on EVERY failure, not just the instructor one.
        # These two are read as a pair: health prefers last_fault_code over
        # substring-matching last_error. Refreshing only half means a provider
        # whose first failure was `model_not_found` and whose current failure is a
        # timeout keeps telling the user to change the model — the remedy would
        # describe an outage that is already over while the live one goes unnamed.
        # _root_provider_fault returns "" when it cannot name the fault, which is
        # the correct way to say "no structured verdict, fall back to the words".
        self.last_fault_code = _root_provider_fault(e)
        self.last_fault_at = time.monotonic()
        _handle_generic_llm_exception(
            e, self.model_name, self.openai_config.base_url or "", resp_model_name, self.circuit_breaker
        )

    def budget_identity(self) -> Tuple[str, str]:
        """(base URL, truncated key digest): which account's in-flight budget this service spends.

        The LLM bus keys its in-flight pause on this, so every service using the
        same key at the same provider pauses together. Never contains the key.
        """
        endpoints = getattr(self, "_endpoint_urls", None) or []
        base_url = endpoints[0] if endpoints else (self.openai_config.base_url or "")
        return budget_identity(base_url, self.openai_config.api_key)

    def live_fault_code(self) -> str:
        """The provider's structured fault slug, only while no call has succeeded since it."""
        if self.last_fault_code and self.last_fault_at > self.last_success_at:
            return self.last_fault_code
        return ""

    def _get_status(self) -> LLMStatus:
        """Get detailed status including circuit breaker metrics (private method)."""
        # Get circuit breaker stats
        cb_stats = self.circuit_breaker.get_stats()

        # Calculate average response time if we have metrics
        avg_response_time = None
        if hasattr(self, "_response_times") and self._response_times:
            avg_response_time = sum(self._response_times) / len(self._response_times)

        return LLMStatus(
            available=self.circuit_breaker.is_available(),
            model=self.model_name,
            usage=LLMUsageStatistics(
                total_calls=cb_stats.get("call_count", 0),
                failed_calls=cb_stats.get("failure_count", 0),
                success_rate=cb_stats.get("success_rate", 1.0),
            ),
            rate_limit_remaining=None,  # Would need to track from API responses
            response_time_avg=avg_response_time,
        )

    async def _retry_with_backoff(
        self,
        func: StructuredCallFunc,
        messages: List[MessageDict],
        response_model: Type[BaseModel],
        max_tokens: int,
        temperature: float,
        retry_state: Optional[RetryState] = None,
    ) -> Tuple[BaseModel, ResourceUsage]:
        """Retry with exponential backoff (private method).

        Args:
            func: The callable to retry
            messages: LLM messages
            response_model: Pydantic response model
            max_tokens: Max tokens
            temperature: Temperature
            retry_state: Optional RetryState to track retry info for CIRIS proxy metadata
        """
        last_exception = None
        # Make a working copy of `messages` so remediation injections don't
        # mutate the caller's list. Each retry appends its remediation to this
        # local copy, so attempt N sees the original messages + N-1 remediations
        # describing what went wrong on each prior attempt — same shape as
        # instructor v2's native ValidationError reask, extended to API errors.
        working_messages: List[MessageDict] = list(messages)
        for attempt in range(self.max_retries):
            try:
                return await func(working_messages, response_model, max_tokens, temperature)
            except self.retryable_exceptions as e:
                last_exception = e

                # Categorize error for retry metadata + remediation lookup
                error_category = self._categorize_llm_error(e)

                # MODEL_NOT_AVAILABLE is a config error — wrong model name
                # in .env or manager-injected OPENAI_MODEL_NAME. Retrying
                # with the same model name will keep failing forever.
                # Surface it immediately so the operator sees "you typo'd
                # the model name" without burning 3× retry budget × 5
                # parallel DMA calls × 600s qa_runner timeout per cell.
                if error_category == "MODEL_NOT_AVAILABLE":
                    logger.error(
                        f"[LLM_MODEL_NOT_AVAILABLE] model={getattr(self, 'model_name', '<unknown>')} "
                        f"error={str(e)[:200]} — config bug, raising without retry"
                    )
                    raise

                # A model whose reasoning cannot be turned off: learn it once and
                # retry at once with the least reasoning it accepts. The request is
                # rebuilt on every attempt, so the next one carries the new extras.
                if (
                    isinstance(e, BadRequestError)
                    and is_reasoning_mandatory_error(e)
                    and note_reasoning_mandatory(getattr(self, "model_name", "") or "")
                ):
                    continue

                # If a BadRequestError surfaces with a category we don't
                # remediate (e.g. malformed request, missing field), retry
                # provides no value — raise immediately to surface the bug.
                if isinstance(e, BadRequestError) and error_category not in LLM_ERROR_REMEDIATIONS:
                    logger.error(
                        f"[LLM_BAD_REQUEST_NON_REMEDIABLE] category={error_category} "
                        f"error={str(e)[:200]} — raising without retry"
                    )
                    raise

                # Update retry state for next attempt's metadata
                if retry_state is not None:
                    retry_state.count = attempt + 1
                    retry_state.previous_error = error_category

                if attempt < self.max_retries - 1:
                    delay = min(self.base_delay * (2**attempt), self.max_delay)

                    # Inject remediation message into the message history for
                    # the NEXT attempt iff the category is LLM-fault (not a
                    # transient infra issue). The LLM sees what went wrong on
                    # the previous attempt and can self-correct — same pattern
                    # instructor's native reask uses for ValidationError, just
                    # extended here to API-level errors instructor doesn't
                    # handle natively.
                    remediation = LLM_ERROR_REMEDIATIONS.get(error_category)
                    if remediation:
                        working_messages = working_messages + [
                            {"role": "user", "content": remediation},
                        ]
                        logger.info(
                            f"[LLM_REMEDIATION] category={error_category} "
                            f"attempt={attempt + 1}/{self.max_retries} "
                            f"injected_remediation={remediation[:80]!r}..."
                        )

                    logger.warning(
                        f"[LLM_RETRY_SCHEDULED] attempt={attempt + 1}/{self.max_retries} "
                        f"error={error_category} delay={delay:.1f}s "
                        f"remediated={'yes' if remediation else 'no'}"
                    )
                    import asyncio

                    await asyncio.sleep(delay)
                    continue
                raise
            except self.non_retryable_exceptions:
                raise

        if last_exception:
            raise last_exception
        raise RuntimeError("Retry logic failed without exception")

    @staticmethod
    def _categorize_llm_error(error: Exception) -> str:
        """Categorize an LLM error for retry metadata.

        Returns error category string for proxy correlation:
        - TIMEOUT: Request timed out
        - CONNECTION_ERROR: Could not connect
        - RATE_LIMIT: Rate limit exceeded (429)
        - CONTEXT_LENGTH_EXCEEDED: Input too long (400)
        - VALIDATION_ERROR: Response didn't match schema
        - AUTH_ERROR: Authentication failed (401)
        - INTERNAL_ERROR: Provider error (500/503)
        - CIRCUIT_OPEN: no request sent, the provider's breaker is open
        - UNKNOWN: Unrecognized error
        """
        error_str = str(error).lower()

        # A provider spending-limit refusal, read from its structure (#1366).
        if provider_limit_fault(error) is not None:
            return "PROVIDER_LIMIT"

        # An open breaker sent no request: the message embeds the provider's
        # last real error ("last: LLM API timeout"), which must not be read as
        # a fresh timeout -- retrying into an open breaker fails identically.
        if isinstance(error, CircuitBreakerError) or "circuit breaker open for" in error_str:
            return "CIRCUIT_OPEN"

        # Check for timeout errors
        if "timeout" in error_str or "timed out" in error_str:
            return "TIMEOUT"

        # Check for connection errors
        if isinstance(error, APIConnectionError):
            if "timeout" in error_str:
                return "TIMEOUT"
            return "CONNECTION_ERROR"

        # Check for rate limit
        if isinstance(error, RateLimitError) or ERROR_PATTERN_RATE_LIMIT in error_str or ERROR_PATTERN_429 in error_str:
            return "RATE_LIMIT"

        # Check model-not-available BEFORE context-length / validation /
        # rate-limit, because Together's "Unable to access model X" 404s
        # match validation patterns too — the model-not-available signal
        # is the most specific and actionable, so prefer it.
        if _is_model_not_available_error(error_str):
            return "MODEL_NOT_AVAILABLE"

        # Check for context length exceeded — delegates to the shared
        # detector so we catch every phrasing in one place (Groq's
        # "must be less than or equal to N" and the generic "exceed" patterns
        # both land here, both get the same CONTEXT_LENGTH_EXCEEDED remediation).
        if _is_context_length_error(error_str):
            return "CONTEXT_LENGTH_EXCEEDED"

        # Check for content filter / safety blocks
        if _is_content_filter_error(error_str):
            return "CONTENT_FILTER"

        # Check for validation errors
        if _is_validation_error(error_str):
            return "VALIDATION_ERROR"

        # Check for auth errors
        if isinstance(error, AuthenticationError) or "401" in error_str or "unauthorized" in error_str:
            return "AUTH_ERROR"

        # Check for server errors
        if isinstance(error, InternalServerError) or "500" in error_str or "503" in error_str:
            return "INTERNAL_ERROR"

        return "UNKNOWN"

    def _signal_token_refresh_needed(self) -> None:
        """Ask the client for a fresh proxy token.

        The path, the filename and the logging live in
        `ciris_engine.logic.utils.token_handshake`. This method used to resolve
        CIRIS_HOME and spell the filename itself — and so did a second copy in
        the billing provider, and three Kotlin clients each had their own
        constants. That is exactly how the desktop half came to write a token
        variable this half never read.
        """
        from ciris_engine.logic.utils.token_handshake import request_token_refresh

        request_token_refresh(reason=f"proxy 401 on model {self.model_name}")
