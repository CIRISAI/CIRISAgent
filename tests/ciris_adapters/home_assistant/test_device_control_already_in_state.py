"""ha_device_control on an entity already in the requested state succeeds (phone run 2, 2026-12-14).

At 20:18:18 the agent asked Home Assistant to turn the bedroom lamp on at brightness 128. It already was: HA answered
200 with an empty list (nothing changed), the adapter reported "had no effect ... Entity may not exist", the action
was recorded FAILED and the task went on to defer. The adapter now reads the entity back: already in the requested
state is a success with "already at <state>" in the result. An unknown entity, or one in another state, still fails.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, Optional
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_adapters.home_assistant.service import HAIntegrationService
from ciris_adapters.home_assistant.tool_service import HAToolService

LAMP = "light.ikea_of_sweden_tradfri_bulb_e26_ws_opal_1000lm"


class FakeHomeAssistant:
    """Every service call changes nothing (HA's empty list); states are what the test sets."""

    def __init__(self) -> None:
        self.states: Dict[str, Dict[str, Any]] = {}
        self.changed: list = []  # what a service call answers: [] changes nothing

    async def service(self, request: web.Request) -> web.Response:
        return web.json_response(self.changed)

    async def state(self, request: web.Request) -> web.Response:
        entity = self.states.get(request.match_info["entity_id"])
        if entity is None:
            return web.json_response({"message": "Entity not found."}, status=404)
        return web.json_response(entity)


@pytest.fixture
async def home_assistant() -> AsyncIterator[FakeHomeAssistant]:
    fake = FakeHomeAssistant()
    app = web.Application()
    app.router.add_post("/api/services/{domain}/{service}", fake.service)
    app.router.add_get("/api/states/{entity_id}", fake.state)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    fake.url = f"http://127.0.0.1:{server.port}"  # type: ignore[attr-defined]
    try:
        yield fake
    finally:
        await server.close()


@pytest.fixture
def ha(monkeypatch: pytest.MonkeyPatch, home_assistant: FakeHomeAssistant) -> HAIntegrationService:
    for name in ("SUPERVISOR_TOKEN", "HOME_ASSISTANT_TOKEN", "HOME_ASSISTANT_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    service = HAIntegrationService()
    service.ha_url = home_assistant.url  # type: ignore[attr-defined]
    service.ha_token = "token-under-test"
    service._ensure_initialized = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return service


def _lamp(state: str, brightness: Optional[int]) -> Dict[str, Any]:
    attributes: Dict[str, Any] = {"friendly_name": "Bedroom lamp"}
    if brightness is not None:
        attributes["brightness"] = brightness
    return {"entity_id": LAMP, "state": state, "attributes": attributes}


async def test_already_on_at_that_brightness_is_a_success(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.states[LAMP] = _lamp("on", 128)
    result = await ha.control_device(LAMP, "turn_on", brightness=128)
    assert result.success and result.error is None
    assert result.note == "already at on, brightness 128 (50%)"


async def test_the_tool_result_says_already_at(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.states[LAMP] = _lamp("on", 128)
    tool = HAToolService(ha)
    ha.resolve_entity_by_name = AsyncMock(return_value=LAMP)  # type: ignore[method-assign]
    out = await tool._execute_device_control({"entity_id": LAMP, "action": "turn_on", "brightness": 128})
    assert out.success
    assert out.data is not None and out.data["result"] == "already at on, brightness 128 (50%)"
    assert out.data["state"] == {"state": "on", "brightness": 128, "brightness_pct": 50}


async def test_already_off_is_a_success(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.states[LAMP] = _lamp("off", None)
    result = await ha.control_device(LAMP, "turn_off")
    assert result.success and result.note == "already at off"


async def test_on_at_another_brightness_still_fails(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.states[LAMP] = _lamp("on", 255)
    result = await ha.control_device(LAMP, "turn_on", brightness=128)
    assert not result.success and "had no effect" in (result.error or "")


async def test_an_unknown_entity_still_fails(ha: HAIntegrationService):
    result = await ha.control_device("light.no_such_lamp", "turn_on")
    assert not result.success and result.note is None and "had no effect" in (result.error or "")


async def test_an_action_with_no_readable_target_still_fails(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.states[LAMP] = _lamp("on", 128)
    result = await ha.control_device(LAMP, "toggle")
    assert not result.success


# --- the resulting state reaches the result (phone run 3: brightness 3 is 1%, and nothing said so) ---------------------


async def test_a_change_returns_the_state_ha_reports(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.changed = [
        {
            "entity_id": LAMP,
            "state": "on",
            "attributes": {"brightness": 3, "color_mode": "color_temp", "color_temp_kelvin": 2702},
        },
        {"entity_id": "light.other", "state": "off", "attributes": {}},
    ]
    tool = HAToolService(ha)
    ha.resolve_entity_by_name = AsyncMock(return_value=LAMP)  # type: ignore[method-assign]
    out = await tool._execute_device_control({"entity_id": LAMP, "action": "turn_on", "brightness": 3})
    assert out.success
    assert out.data is not None and out.data["state"] == {
        "state": "on",
        "brightness": 3,
        "brightness_pct": 1,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2702,
    }


async def test_a_response_without_the_entity_reads_it_back(ha: HAIntegrationService, home_assistant: FakeHomeAssistant):
    home_assistant.changed = [{"entity_id": "light.other", "state": "on", "attributes": {}}]
    home_assistant.states[LAMP] = _lamp("on", 254)
    result = await ha.control_device(LAMP, "turn_on", brightness=254)
    assert result.success and result.resulting_state is not None
    assert (result.resulting_state.brightness, result.resulting_state.brightness_pct) == (254, 100)
