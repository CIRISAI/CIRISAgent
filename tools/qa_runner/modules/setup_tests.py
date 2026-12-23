"""
Setup wizard test module.

Tests the first-run setup wizard API endpoints.
"""

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import QAConfig, QAModule, QATestCase

# ============================================================================
# API Key Loading for Live Provider Tests
# ============================================================================

_KEY_FILES: Dict[str, str] = {
    "anthropic": os.path.expanduser("~/.anthropic_key"),
    "google": os.path.expanduser("~/.google_key"),
    "groq": os.path.expanduser("~/.groq_key"),
    "openrouter": os.path.expanduser("~/.openrouter_key"),
    "together": os.path.expanduser("~/.together_key"),
}


def _load_api_key(provider: str) -> Optional[str]:
    """Load API key from key file, or return None if not available."""
    key_file = _KEY_FILES.get(provider)
    if not key_file or not Path(key_file).exists():
        return None
    try:
        return Path(key_file).read_text().strip()
    except Exception:
        return None


def _validate_templates_response(response: Any, config: Any) -> Dict[str, Any]:
    """Validate that templates response contains required templates.

    Args:
        response: The requests.Response from /v1/setup/templates
        config: QA runner config (unused but required by runner)

    Returns:
        Dict with {"passed": bool, "errors": list}
    """
    errors: List[str] = []

    # Response is a requests.Response object, need to parse JSON
    try:
        json_data = response.json() if hasattr(response, "json") else response
    except Exception as e:
        return {"passed": False, "errors": [f"Failed to parse response JSON: {e}"]}

    data = json_data.get("data", [])

    if not data:
        errors.append(f"No templates returned in response. Got: {response}")
        return {"passed": False, "errors": errors}

    # Extract template IDs
    template_ids = [t.get("id") for t in data]

    # Required templates that must be present
    # Note: "ally" is now the default template (default.yaml has name "Ally")
    required_templates = ["default"]

    missing = [t for t in required_templates if t not in template_ids]
    if missing:
        errors.append(f"Missing required templates: {missing}. Found: {template_ids}")

    # Verify default template has name "Ally" (ally is now the default)
    default_template = next((t for t in data if t.get("id") == "default"), None)
    if not default_template:
        errors.append("Default template not found in response")
    elif default_template.get("name") != "Ally":
        errors.append(f"Default template should have name 'Ally', got: {default_template.get('name')}")

    # Verify minimum expected templates
    expected_min_count = 4  # default (Ally), sage, scout, echo at minimum
    if len(data) < expected_min_count:
        errors.append(f"Expected at least {expected_min_count} templates, got {len(data)}: {template_ids}")

    return {"passed": len(errors) == 0, "errors": errors}


def _validate_list_models_response(response: Any, config: Any) -> Dict[str, Any]:
    """Validate that list-models response contains live model data.

    Args:
        response: The requests.Response from /v1/setup/list-models
        config: QA runner config (unused but required by runner)

    Returns:
        Dict with {"passed": bool, "errors": list}
    """
    errors: List[str] = []

    try:
        json_data = response.json() if hasattr(response, "json") else response
    except Exception as e:
        return {"passed": False, "errors": [f"Failed to parse response JSON: {e}"]}

    data = json_data.get("data", {})

    if not data:
        return {"passed": False, "errors": ["No data in response"]}

    # Check required fields
    if "provider" not in data:
        errors.append("Missing 'provider' field in response")
    if "models" not in data:
        errors.append("Missing 'models' field in response")
    if "source" not in data:
        errors.append("Missing 'source' field in response")

    source = data.get("source", "")
    models = data.get("models", [])

    if source == "live":
        # Live query succeeded - should have models
        if not models:
            errors.append("Live query returned 0 models")
        else:
            # Verify model structure
            first_model = models[0]
            required_fields = ["id", "display_name", "source"]
            for field in required_fields:
                if field not in first_model:
                    errors.append(f"Model missing required field: {field}")
    elif source == "static":
        # Static fallback - error should be set
        if not data.get("error"):
            errors.append("Static fallback response missing 'error' field")

    return {"passed": len(errors) == 0, "errors": errors}


def _build_list_models_tests(mock_llm: bool) -> List[QATestCase]:
    """Build live model listing tests for providers with available API keys.

    Under the mock LLM the agent lists the mock's one model and calls no provider, so the
    per-provider live cases would pass on nothing; they run only with the mock off.
    """
    tests: List[QATestCase] = []

    provider_configs = [
        ("anthropic", "anthropic", None),
        ("google", "google", None),
        ("groq", "groq", None),
        ("openrouter", "openrouter", None),
        ("together", "together", None),
    ]

    for provider, key_name, base_url in [] if mock_llm else provider_configs:
        api_key = _load_api_key(key_name)
        if not api_key:
            continue

        payload: Dict[str, Any] = {
            "provider": provider,
            "api_key": api_key,
        }
        if base_url:
            payload["base_url"] = base_url

        tests.append(
            QATestCase(
                name=f"List models from {provider} (live)",
                module=QAModule.SETUP,
                endpoint="/v1/setup/list-models",
                method="POST",
                payload=payload,
                expected_status=200,
                requires_auth=False,
                timeout=15.0,
                description=f"Query {provider} API for available models with CIRIS compatibility annotations",
                custom_validation=_validate_list_models_response,
            )
        )

    # Always add a static fallback test (no valid key needed)
    tests.append(
        QATestCase(
            name="List models from the mock" if mock_llm else "List models with invalid key (static fallback)",
            module=QAModule.SETUP,
            endpoint="/v1/setup/list-models",
            method="POST",
            payload={
                "provider": "openai",
                "api_key": "sk-invalid-key-for-fallback-test",
            },
            expected_status=200,
            requires_auth=False,
            timeout=15.0,
            description="The mock's one model" if mock_llm else "Verify static fallback when live query fails with invalid credentials",
            custom_validation=_validate_list_models_response,
        )
    )

    return tests


class SetupTestModule:
    """Test module for setup wizard endpoints."""

    @staticmethod
    def get_setup_tests(
        mock_llm: bool = True,
        admin_username: str = QAConfig.admin_username,
        admin_password: str = QAConfig.admin_password,
    ) -> List[QATestCase]:
        """Get setup wizard test cases.

        These tests verify the first-run setup wizard functionality.
        All tests run without authentication during first-run mode.
        """
        return [
            # GET /v1/setup/status - Check setup status
            QATestCase(
                name="Get setup status",
                module=QAModule.SETUP,
                endpoint="/v1/setup/status",
                method="GET",
                expected_status=200,
                requires_auth=False,
                description="Check if setup is required (first-run detection)",
            ),
            # GET /v1/setup/providers - List LLM providers
            QATestCase(
                name="List LLM providers",
                module=QAModule.SETUP,
                endpoint="/v1/setup/providers",
                method="GET",
                expected_status=200,
                requires_auth=False,
                description="Get list of supported LLM providers (OpenAI, local, other)",
            ),
            # GET /v1/setup/templates - List agent templates
            QATestCase(
                name="List agent templates",
                module=QAModule.SETUP,
                endpoint="/v1/setup/templates",
                method="GET",
                expected_status=200,
                requires_auth=False,
                description="Get list of agent identity templates - must include default (Ally)",
                custom_validation=_validate_templates_response,
            ),
            # GET /v1/setup/adapters - List available adapters
            QATestCase(
                name="List available adapters",
                module=QAModule.SETUP,
                endpoint="/v1/setup/adapters",
                method="GET",
                expected_status=200,
                requires_auth=False,
                description="Get list of communication adapters (api, cli, discord, reddit)",
            ),
            # POST /v1/setup/validate-llm - Validate LLM configuration (success)
            QATestCase(
                name="Validate LLM configuration (mock)",
                module=QAModule.SETUP,
                endpoint="/v1/setup/validate-llm",
                method="POST",
                payload={
                    "provider": "local",
                    "api_key": "mock_key",
                    "base_url": "http://localhost:11434",
                    "model": "llama3",
                },
                expected_status=200,
                requires_auth=False,
                description="Test LLM connection validation (mock mode: valid, no provider called)",
            ),
            # POST /v1/setup/validate-llm - Invalid OpenAI key
            QATestCase(
                name="Validate LLM with invalid OpenAI key",
                module=QAModule.SETUP,
                endpoint="/v1/setup/validate-llm",
                method="POST",
                payload={
                    "provider": "openai",
                    "api_key": "",
                    "base_url": None,
                    "model": None,
                },
                expected_status=200,  # Endpoint returns 200 with valid: false
                requires_auth=False,
                description="Test LLM validation with invalid OpenAI key (returns valid: false)",
            ),
            # POST /v1/setup/list-models - Live model listing tests
            *_build_list_models_tests(mock_llm),
            # NOTE: GET /v1/setup/config test removed - requires actual first-run state
            # which QA runner cannot easily simulate. This endpoint is tested in unit tests.
            # POST /v1/setup/complete - Complete setup (minimal config)
            QATestCase(
                name="Complete setup (minimal config)",
                module=QAModule.SETUP,
                endpoint="/v1/setup/complete",
                method="POST",
                payload={
                    "llm_provider": "openai",
                    "llm_api_key": "sk-test_qa_key_12345",
                    "llm_base_url": None,
                    "llm_model": None,
                    "template_id": "general",
                    "enabled_adapters": ["api"],
                    "adapter_config": {},
                    "admin_username": "qa_test_user",  # Not the owner's name: still a 200, and no second user
                    "admin_password": "qa_test_password_12345",
                    "system_admin_password": "qa_test_password_12345",  # Keep default to not break other tests
                    "agent_port": 8080,
                },
                expected_status=200,
                requires_auth=False,
                description="Complete initial setup with minimal configuration",
            ),
            # POST /v1/auth/login - Setup creates no user (see node_claim.py): the node's owner is the user
            QATestCase(
                name="Login as the owner after setup",
                module=QAModule.SETUP,
                endpoint="/v1/auth/login",
                method="POST",
                payload={
                    "username": admin_username,
                    "password": admin_password,
                },
                expected_status=200,
                requires_auth=False,
                description="Verify that the node's owner can log in once setup is complete",
            ),
        ]

    @staticmethod
    def get_all_tests() -> List[QATestCase]:
        """Get all setup tests."""
        return SetupTestModule.get_setup_tests()
