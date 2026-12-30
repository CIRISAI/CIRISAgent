"""How a device stands is read when somebody asks, and never said from memory.

Seen by the Client with a real model and a real Home Assistant (2026-12-28): the thermometer went from 20.5 to 14, a
second later the agent was asked how warm it is, called ha_sensor_query and answered "currently 20.5". The state came from
a cache with one timestamp for all devices, which every other read renewed.
"""

from typing import Any, AsyncIterator, Dict, List
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_adapters.home_assistant.service import HAIntegrationService
from ciris_adapters.home_assistant.tool_service import HAToolService

THERMOMETER, LAMP, PLAYER = "sensor.living_room", "light.lamp", "media_player.mass_kitchen"


class Home:
    """A Home Assistant with three devices, whose states a test changes at any time."""

    def __init__(self) -> None:
        self.states = {THERMOMETER: "20.5", LAMP: "off", PLAYER: "idle"}
        self.answers = True
        self.reads: List[str] = []
        #: What the player says at the next looks, one after the other.
        self.player_goes_on: List[str] = []
        self.url = ""

    def _entity(self, entity_id: str) -> Dict[str, Any]:
        return {"entity_id": entity_id, "state": self.states[entity_id], "attributes": {"friendly_name": entity_id}}

    async def one(self, request: web.Request) -> web.Response:
        entity_id = request.match_info["entity_id"]
        self.reads.append(entity_id)
        if entity_id == PLAYER and self.player_goes_on:
            self.states[PLAYER] = self.player_goes_on.pop(0)
        return web.json_response(self._entity(entity_id))

    async def all(self, _: web.Request) -> web.Response:
        if not self.answers:
            return web.json_response({"message": "starting"}, status=503)
        self.reads.append("all")
        return web.json_response([self._entity(entity_id) for entity_id in self.states])

    async def service(self, _: web.Request) -> web.Response:
        return web.json_response([])


@pytest.fixture
async def home() -> AsyncIterator[Home]:
    home, app = Home(), web.Application()
    app.router.add_get("/api/states/{entity_id}", home.one)
    app.router.add_get("/api/states", home.all)
    app.router.add_post("/api/services/{domain}/{service}", home.service)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    home.url = f"http://127.0.0.1:{server.port}"
    yield home
    await server.close()


@pytest.fixture
def ha(monkeypatch: pytest.MonkeyPatch, home: Home) -> HAIntegrationService:
    for name in ("SUPERVISOR_TOKEN", "HOME_ASSISTANT_TOKEN", "HOME_ASSISTANT_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    service = HAIntegrationService()
    service.ha_url, service.ha_token = home.url, "token-under-test"
    monkeypatch.setattr(service, "_ensure_initialized", AsyncMock(return_value=True))
    return service


@pytest.fixture
def tools(ha: HAIntegrationService) -> HAToolService:
    return HAToolService(ha)


async def test_a_reading_is_the_present_one_however_often_others_are_read(tools: HAToolService, home: Home) -> None:
    async def says(entity_id: str) -> str:
        result = await tools.execute_tool("ha_sensor_query", {"entity_id": entity_id})
        assert result.success and result.data is not None
        return str(result.data["state"])

    assert await says(THERMOMETER) == "20.5"
    assert await says(LAMP) == "off"
    home.states.update({THERMOMETER: "14", LAMP: "on"})
    assert await says(LAMP) == "on"
    assert await says(THERMOMETER) == "14"


async def test_music_that_begins_after_a_second_is_seen_to_play(ha: HAIntegrationService, home: Home) -> None:
    """Every look in the five seconds got the first state again, and playing music was reported as "did not start"."""
    home.player_goes_on = ["idle", "idle", "playing"]
    result = await ha.ma_play("a song", PLAYER)
    assert result["success"] and result["verified"], result
    assert home.reads.count(PLAYER) == 3


async def test_the_list_somebody_asks_for_is_read_now(tools: HAToolService, home: Home) -> None:
    async def lists() -> Dict[str, str]:
        result = await tools.execute_tool("ha_list_entities", {})
        assert result.success and result.data is not None
        return {e["entity_id"]: e["state"] for e in result.data["entities"]}

    assert (await lists())[LAMP] == "off"
    home.states[LAMP] = "on"
    assert (await lists())[LAMP] == "on"

    home.answers = False
    result = await tools.execute_tool("ha_list_entities", {})
    assert not result.success and "did not answer" in str(result.error), "an old list would pass for the present one"


@pytest.mark.parametrize("tool, listed", [("ha_list_entities", "entities"), ("ma_players", "players")])
async def test_the_list_in_the_context_names_devices_and_no_state(
    tools: HAToolService, home: Home, tool: str, listed: str
) -> None:
    """It is kept for five minutes. A state in it is taken for the present one."""
    info = await tools.get_tool_info(tool)
    assert info is not None and info.context_enrichment and info.context_enrichment_params is not None
    params = {k: v for k, v in info.context_enrichment_params.items() if k != "_cache_ttl"}
    for _ in range(2):
        result = await tools.execute_tool(tool, params)
        assert result.success and result.data is not None
        assert {e["state"] for e in result.data[listed]} == {"ask ha_sensor_query"}
        assert PLAYER in {e["entity_id"] for e in result.data[listed]}
    assert home.reads == ["all"], "names are kept for half a minute"
