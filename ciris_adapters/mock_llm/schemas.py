"""
Schemas for MockLLM service.

Defines configuration and response structures specific to mock operations.
"""

import os
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class MockLLMConfig(BaseModel):
    """The mock LLM's settings. Each is read from ``MOCK_LLM_<NAME>`` in the environment (README.md)."""

    url: Optional[str] = Field(
        default=None, description="Base URL of a mock server that is already running; without it the agent starts one"
    )
    delay_ms: int = Field(default=0, ge=0, description="How long each answer waits, in milliseconds")
    failure_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Share of requests answered with HTTP 503, evenly spaced (0.0-1.0)"
    )
    record_file: Optional[Path] = Field(
        default=None, description="Append every request, as received, and its answer to this file (JSON lines)"
    )

    @classmethod
    def from_env(cls) -> "MockLLMConfig":
        """The settings in the environment now."""
        values = {name: os.environ.get(f"MOCK_LLM_{name.upper()}", "").strip() for name in cls.model_fields}
        return cls.model_validate({name: value for name, value in values.items() if value})


class MockLLMStatus(BaseModel):
    """Status information for MockLLM service."""

    response_count: int = Field(..., description="Total responses generated")
    failure_count: int = Field(..., description="Total simulated failures")
    average_delay_ms: float = Field(..., description="Average response delay")
    is_healthy: bool = Field(..., description="Service health status")


class MockResponseOverride(BaseModel):
    """Override configuration for specific mock responses."""

    pattern: str = Field(..., description="Pattern to match in request")
    response: Dict[str, Any] = Field(..., description="Response to return")
    delay_ms: Optional[int] = Field(None, description="Override delay for this response")
    fail: bool = Field(default=False, description="Whether to simulate failure")
