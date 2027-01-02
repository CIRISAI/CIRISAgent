"""
Error message emitter for system/error messages to UI/UX.

This module provides a centralized way to emit error messages that can be
displayed in the UI. Messages are sent through the communication service
and appear in the /v1/agent/history endpoint.
"""

import asyncio
import logging
from typing import Awaitable, Callable, List, Optional

logger = logging.getLogger(__name__)

# The callbacks registered, oldest first. The newest is the one that is called. When it is cleared, the one before it
# is the newest again: an adapter that stops (or never came up, CIRISAgent#1579) gives the errors back to the one that
# had them before it. Registered by an adapter in start(), cleared by it in stop().
_error_callbacks: List[Callable[[str, str, str], Awaitable[None]]] = []

# Rate limiting to avoid flooding
_last_emit_times: dict[str, float] = {}
_MIN_EMIT_INTERVAL = 5.0  # Minimum seconds between same-category messages


def set_error_callback(callback: Callable[[str, str, str], Awaitable[None]]) -> None:
    """
    Register the error callback. It is the one called from now on.

    Args:
        callback: Async function(channel_id, content, message_type) -> None
    """
    _error_callbacks[:] = [known for known in _error_callbacks if known is not callback] + [callback]
    logger.info("Error emitter callback registered")


def clear_error_callback(callback: Optional[Callable[[str, str, str], Awaitable[None]]] = None) -> None:
    """Clear the error callback.

    Whoever stops names its own and only that one is cleared: one registered after it stays the one called, and one
    registered before it is called again. With none named, all are cleared.
    """
    if callback is None:
        _error_callbacks.clear()
    else:
        _error_callbacks[:] = [known for known in _error_callbacks if known is not callback]


def current_error_callback() -> Optional[Callable[[str, str, str], Awaitable[None]]]:
    """The callback an error is handed to now, if there is one."""
    return _error_callbacks[-1] if _error_callbacks else None


async def emit_error(
    content: str,
    channel_id: str = "system",
    category: str = "general",
    message_type: str = "error",
) -> bool:
    """
    Emit an error message to the UI.

    Args:
        content: Error message content (kept concise, <200 chars recommended)
        channel_id: Target channel (defaults to "system")
        category: Category for rate limiting (e.g., "rate_limit", "dma_failure")
        message_type: "error" or "system"

    Returns:
        True if message was emitted, False if rate-limited or no callback
    """
    callback = current_error_callback()
    if callback is None:
        logger.debug(f"Error emitter not configured, skipping: {content[:100]}")
        return False

    # Rate limiting by category
    import time

    now = time.time()
    last_time = _last_emit_times.get(category, 0)
    if now - last_time < _MIN_EMIT_INTERVAL:
        logger.debug(f"Rate limiting error emission for category '{category}'")
        return False

    _last_emit_times[category] = now

    try:
        await callback(channel_id, content, message_type)
        logger.debug(f"Emitted {message_type} message to {channel_id}: {content[:50]}...")
        return True
    except Exception as e:
        logger.warning(f"Failed to emit error message: {e}")
        return False


async def emit_rate_limit_error(
    provider: str,
    wait_time: float,
    channel_id: str = "system",
) -> bool:
    """Emit a rate limit error message."""
    content = f"Rate limited by {provider}. Retrying in {wait_time:.1f}s..."
    return await emit_error(
        content=content,
        channel_id=channel_id,
        category="rate_limit",
        message_type="error",
    )


async def emit_llm_failure(
    error_summary: str,
    retry_count: int,
    max_retries: int,
    channel_id: str = "system",
) -> bool:
    """Emit an LLM failure error message."""
    content = f"LLM error ({retry_count}/{max_retries}): {error_summary[:100]}"
    return await emit_error(
        content=content,
        channel_id=channel_id,
        category="llm_failure",
        message_type="error",
    )


async def emit_circuit_breaker_open(
    service_name: str,
    channel_id: str = "system",
) -> bool:
    """Emit a circuit breaker open error message."""
    content = f"LLM service '{service_name}' temporarily unavailable. Will retry shortly."
    return await emit_error(
        content=content,
        channel_id=channel_id,
        category="circuit_breaker",
        message_type="error",
    )


async def emit_dma_failure(
    dma_name: str,
    error_summary: str,
    channel_id: str = "system",
) -> bool:
    """Emit a DMA failure error message."""
    content = f"Processing error in {dma_name}: {error_summary[:80]}"
    return await emit_error(
        content=content,
        channel_id=channel_id,
        category=f"dma_{dma_name}",
        message_type="error",
    )
