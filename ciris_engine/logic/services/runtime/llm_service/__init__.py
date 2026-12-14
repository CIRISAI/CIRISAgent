"""Multi-Provider LLM Service module.

Supports native SDKs for:
- OpenAI (GPT models)
- Anthropic (Claude models)
- Google (Gemini models)
"""

import instructor

# Import dependencies used by tests for mocking
from openai import AsyncOpenAI

# Re-export CircuitBreaker for backwards compatibility
from ciris_engine.logic.registries.circuit_breaker import CircuitBreaker

from .service import (
    PRIMARY_BASE_URL_ENV,
    PRIMARY_MODEL_ENV,
    LLMProvider,
    OpenAICompatibleClient,
    OpenAIConfig,
    _detect_provider_from_env,
    _get_api_key_for_provider,
    first_env,
    provider_api_key_from_env,
)

# Export the main classes and dependencies for external use
__all__ = [
    "OpenAICompatibleClient",
    "OpenAIConfig",
    "LLMProvider",
    "_detect_provider_from_env",
    "_get_api_key_for_provider",
    "PRIMARY_BASE_URL_ENV",
    "PRIMARY_MODEL_ENV",
    "first_env",
    "provider_api_key_from_env",
    "AsyncOpenAI",
    "instructor",
    "CircuitBreaker",
]
