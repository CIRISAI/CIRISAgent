"""POST /v1/setup/complete must answer what it built, and /v1/setup/status names the claim PIN file.

CIRISClient's run on 39f092c0e: setup completed (partnership, services resumed, base-link deferral) and then
answered HTTP 500, because the route was declared ``SuccessResponse[Dict[str, str]]`` while
``trace_capture_not_applied`` is an object (``CaptureSwitchRefusal``). FastAPI validates the response against the
declared model, so these tests use that model, as FastAPI does, not the dict the route builds.
"""

import typing
from typing import Dict

import pytest
from fastapi.routing import APIRoute
from pydantic import TypeAdapter, ValidationError

from ciris_engine.logic.adapters.api.routes.setup import complete as complete_mod
from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteResponse, SetupStatusResponse
from ciris_engine.schemas.api.responses import SuccessResponse
from ciris_engine.schemas.consent.trace_sharing import CaptureSwitch, CaptureSwitchRefusal

REFUSAL = CaptureSwitchRefusal(message="trace capture is node configuration", requested=True, switch=CaptureSwitch.OFF)


def _route(path_suffix: str, method: str) -> APIRoute:
    for route in complete_mod.router.routes:
        if isinstance(route, APIRoute) and route.path.endswith(path_suffix) and method in route.methods:
            return route
    raise AssertionError(f"no {method} route ending {path_suffix}")


def _complete_body(with_refusal: bool) -> dict:
    data = {
        "status": "completed",
        "message": "Setup completed successfully. Starting agent processor...",
        "config_path": "/tmp/x/.env",
        "username": "owner",
        "next_steps": "Configuration completed.",
    }
    if with_refusal:
        data["trace_capture_not_applied"] = REFUSAL.model_dump(mode="json")
    return {"success": True, "data": data}


@pytest.mark.parametrize("with_refusal", [False, True])
def test_the_declared_complete_response_admits_what_the_route_returns(with_refusal: bool) -> None:
    route = _route("/complete", "POST")
    adapter = TypeAdapter(route.response_model)
    parsed = adapter.validate_python(_complete_body(with_refusal))
    refusal = parsed.data.trace_capture_not_applied
    if with_refusal:
        assert refusal is not None and refusal.error == "capture_switch_is_node_config"
    else:
        assert refusal is None


def test_the_old_declaration_is_the_500() -> None:
    """Negative control: the shape the route used to declare rejects the object, which FastAPI answered 500."""
    with pytest.raises(ValidationError):
        TypeAdapter(SuccessResponse[Dict[str, str]]).validate_python(_complete_body(True))


def test_the_complete_route_declares_the_typed_response() -> None:
    assert _route("/complete", "POST").response_model == SuccessResponse[SetupCompleteResponse]


def test_status_carries_the_claim_pin_file_path_only() -> None:
    hints = typing.get_type_hints(SetupStatusResponse)
    assert "claim_pin_file" in hints
    status = SetupStatusResponse(
        is_first_run=True, config_exists=False, setup_required=True, claim_pin_file="/home/x/ciris/claim_pin"
    )
    assert status.claim_pin_file == "/home/x/ciris/claim_pin"


@pytest.mark.parametrize("required", [True, False])
async def test_the_status_route_names_the_pin_file_while_setup_is_required(
    monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from fastapi import Response

    from ciris_engine.logic.adapters.api.routes.setup import status as status_mod

    monkeypatch.setattr(status_mod, "is_setup_required", AsyncMock(return_value=required))
    monkeypatch.setattr(status_mod, "claim_pin_file", lambda: "/home/x/ciris/claim_pin")
    result = await status_mod.get_setup_status(MagicMock(), Response())
    assert result.data.claim_pin_file == ("/home/x/ciris/claim_pin" if required else None)
