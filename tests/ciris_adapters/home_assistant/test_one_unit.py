"""One number for everybody, in the unit a person would say it in (CIRISAgent#1521).

Seen by the Client with a real model and a real Home Assistant (2026-12-28). "Can you dim it to about 30 percent?": the
model asked rightly for brightness 77, which is 30 percent of 255. A judge took it for 77 percent and stopped it, the
model then sent 30, and the lamp stood at 12 percent while the person was told 30.
"""

import json
from typing import Any, AsyncIterator, Dict, List
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_adapters.home_assistant.schemas import HAResultingState, in_our_units
from ciris_adapters.home_assistant.service import HAIntegrationService
from ciris_adapters.home_assistant.tool_service import HAToolService

LAMP, PLAYER, THERMOSTAT = "light.living_room", "media_player.mass_kitchen", "climate.hall"


class Home:
    """Devices that do what Home Assistant's own do: the lamp, asked in percent, keeps 0-255 and says so."""

    def __init__(self) -> None:
        self.brightness, self.kelvin = 255, 2700
        self.volume, self.muted, self.target, self.unit = 0.8, False, 19.0, "°C"
        self.asked: List[Dict[str, Any]] = []
        self.url = ""
        #: A player that says how loud it is only at a later look. What Home Assistant names as changed meanwhile:
        self.late, self.names = 0, "nothing"

    def lamp(self) -> Dict[str, Any]:
        mireds = round(1_000_000 / self.kelvin)
        kept = {"brightness": self.brightness, "color_temp_kelvin": self.kelvin, "color_temp": mireds}
        return {"entity_id": LAMP, "state": "on", "attributes": {"friendly_name": "Lamp", **kept}}

    def player(self) -> Dict[str, Any]:
        volume, muted = (self.volume, self.muted) if self.late <= 0 else (0.8, False)
        self.late -= 1
        kept = {"friendly_name": "Kitchen", "volume_level": volume, "is_volume_muted": muted}
        return {"entity_id": PLAYER, "state": "playing", "attributes": kept}

    def thermostat(self) -> Dict[str, Any]:
        kept = {"friendly_name": "Hall", "current_temperature": 18.5, "temperature": self.target}
        return {"entity_id": THERMOSTAT, "state": "heat", "attributes": kept}

    def _changed(self) -> List[Dict[str, Any]]:
        if self.late <= 0:
            return [self.player()]
        helper = {"entity_id": "input_number.volume", "state": str(self.volume), "attributes": {}}
        return {"nothing": [], "its helper": [helper], "how it was": [self.player()]}[self.names]

    async def state(self, request: web.Request) -> web.Response:
        devices = {LAMP: self.lamp, PLAYER: self.player, THERMOSTAT: self.thermostat}
        return web.json_response(devices[request.match_info["entity_id"]]())

    async def all(self, _: web.Request) -> web.Response:
        return web.json_response([self.lamp(), self.player(), self.thermostat()])

    async def config(self, _: web.Request) -> web.Response:
        if not self.unit:
            return web.json_response({"message": "starting"}, status=503)
        return web.json_response({"unit_system": {"temperature": self.unit, "length": "km"}})

    async def volume_set(self, request: web.Request) -> web.Response:
        self.asked.append(await request.json())
        self.volume = self.asked[-1]["volume_level"]
        return web.json_response(self._changed())

    async def volume_mute(self, request: web.Request) -> web.Response:
        self.asked.append(await request.json())
        if "is_volume_muted" not in self.asked[-1]:
            return web.json_response({"message": "required key not provided"}, status=400)
        self.muted = self.asked[-1]["is_volume_muted"]
        return web.json_response(self._changed())

    async def set_temperature(self, request: web.Request) -> web.Response:
        self.asked.append(await request.json())
        self.target = self.asked[-1]["temperature"]
        return web.json_response([self.thermostat()])

    async def turn_on(self, request: web.Request) -> web.Response:
        asked = await request.json()
        self.asked.append(asked)
        before = (self.brightness, self.kelvin)
        if "brightness_pct" in asked:
            self.brightness = round(255 * asked["brightness_pct"] / 100)
        self.kelvin = asked.get("color_temp_kelvin", self.kelvin)
        return web.json_response([] if before == (self.brightness, self.kelvin) else [self.lamp()])


@pytest.fixture
async def home() -> AsyncIterator[Home]:
    home, app = Home(), web.Application()
    app.router.add_get("/api/states/{entity_id}", home.state)
    app.router.add_get("/api/states", home.all)
    app.router.add_get("/api/config", home.config)
    app.router.add_post("/api/services/light/turn_on", home.turn_on)
    app.router.add_post("/api/services/media_player/volume_set", home.volume_set)
    app.router.add_post("/api/services/media_player/volume_mute", home.volume_mute)
    app.router.add_post("/api/services/climate/set_temperature", home.set_temperature)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    home.url = f"http://127.0.0.1:{server.port}"
    yield home
    await server.close()


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch, home: Home) -> HAToolService:
    for name in ("SUPERVISOR_TOKEN", "HOME_ASSISTANT_TOKEN", "HOME_ASSISTANT_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    service = HAIntegrationService()
    service.ha_url, service.ha_token = home.url, "token-under-test"
    monkeypatch.setattr(service, "_ensure_initialized", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "resolve_entity_by_name", AsyncMock(side_effect=lambda entity_id: entity_id))
    return HAToolService(service)


async def _on(tool: HAToolService, **how: object) -> Any:
    return await _do(tool, LAMP, "turn_on", **how)


async def _do(tool: HAToolService, entity_id: str, action: str, **how: object) -> Any:
    return await tool._execute_device_control({"entity_id": entity_id, "action": action, **how})


async def test_thirty_percent_is_thirty_for_everybody(tool: HAToolService, home: Home) -> None:
    out = await _on(tool, brightness_pct=30)
    assert out.success and home.asked == [{"entity_id": LAMP, "brightness_pct": 30}]
    assert home.brightness == 76
    assert out.data["state"] == {"state": "on", "brightness_pct": 30, "color_temp_kelvin": 2700}


@pytest.mark.parametrize("percent", range(0, 101))
async def test_asked_twice_it_is_already_so(tool: HAToolService, home: Home, percent: int) -> None:
    home.brightness = round(255 * percent / 100)
    out = await _on(tool, brightness_pct=percent)
    assert out.success and out.data["result"] == f"now at on, brightness {percent}%"


async def test_a_lamp_with_steps_of_its_own_is_already_so(tool: HAToolService, home: Home) -> None:
    home.brightness, home.kelvin = 79, 2703  # 31 percent
    current = await tool.ha_service._read_back(LAMP)
    assert current is not None
    assert tool.ha_service._is_requested_state(current, "turn_on", {"brightness_pct": 30, "color_temp_kelvin": 2700})
    assert not tool.ha_service._is_requested_state(current, "turn_on", {"brightness_pct": 12})
    assert not tool.ha_service._is_requested_state(current, "turn_on", {"color_temp_kelvin": 4000})


@pytest.mark.parametrize(
    "how, use",
    [
        ({"brightness": 30}, "brightness_pct"),
        ({"color_temp": 370}, "color_temp_kelvin"),
        ({"volume_level": 30}, "volume_pct"),
    ],
)
async def test_a_number_without_its_unit_changes_nothing(
    tool: HAToolService, home: Home, how: Dict[str, int], use: str
) -> None:
    out = await _on(tool, **how)
    assert not out.success and use in out.error and home.asked == []


async def test_the_warmth_is_asked_and_told_in_kelvin(tool: HAToolService, home: Home) -> None:
    out = await _on(tool, color_temp_kelvin=4000)
    assert out.success and home.asked == [{"entity_id": LAMP, "color_temp_kelvin": 4000}]
    assert out.data["state"] == {"state": "on", "brightness_pct": 100, "color_temp_kelvin": 4000}


async def test_a_volume_is_asked_and_told_in_percent(tool: HAToolService, home: Home) -> None:
    out = await _do(tool, PLAYER, "volume_set", volume_pct=35)
    assert out.success and home.asked == [{"entity_id": PLAYER, "volume_level": 0.35}]
    assert out.data["state"] == {"state": "playing", "volume_pct": 35, "is_volume_muted": False}
    (player,) = (await tool.ha_service.ma_get_players())["players"]
    assert player["attributes"] == {"friendly_name": "Kitchen", "volume_pct": 35, "is_volume_muted": False}


@pytest.mark.parametrize(
    "ask, muted", [("volume_mute", True), ("mute", True), ("volume_unmute", False), ("unmute", False)]
)
async def test_a_player_is_told_which_of_the_two(tool: HAToolService, home: Home, ask: str, muted: bool) -> None:
    home.muted = not muted
    out = await _do(tool, PLAYER, ask)
    assert out.success and home.asked == [{"entity_id": PLAYER, "is_volume_muted": muted}]
    assert out.data["state"] == {"state": "playing", "volume_pct": 80, "is_volume_muted": muted}


@pytest.mark.parametrize("looks", [1, 2, 3])
@pytest.mark.parametrize("names", ["nothing", "its helper", "how it was"])
async def test_a_player_that_says_it_a_moment_later_has_done_it(
    tool: HAToolService, home: Home, looks: int, names: str
) -> None:
    home.late, home.names = looks, names
    out = await _do(tool, PLAYER, "volume_set", volume_pct=35)
    assert out.success and out.data["state"] == {"state": "playing", "volume_pct": 35, "is_volume_muted": False}
    assert out.data.get("result") == ("now at playing, volume 35%" if names == "nothing" else None)
    home.late = looks
    out = await _do(tool, PLAYER, "volume_mute")
    assert out.success and out.data["state"] == {"state": "playing", "volume_pct": 35, "is_volume_muted": True}


async def test_a_player_that_stays_as_it_was_has_not(tool: HAToolService, home: Home) -> None:
    home.late = 99
    out = await _do(tool, PLAYER, "volume_set", volume_pct=35)
    assert not out.success and "had no effect" in out.error


@pytest.mark.parametrize("unit, target", [("°C", 21), ("°F", 70)])
async def test_a_thermostat_says_in_which_unit(tool: HAToolService, home: Home, unit: str, target: int) -> None:
    home.unit = unit
    out = await _do(tool, THERMOSTAT, "set_temperature", temperature=target)
    assert out.success and home.asked == [{"entity_id": THERMOSTAT, "temperature": target}]
    assert out.data["state"] == {"state": "heat", "temperature": target, "temperature_unit": unit}
    read = (await tool._execute_sensor_query({"entity_id": THERMOSTAT})).data["attributes"]
    assert (read["temperature"], read["current_temperature"], read["temperature_unit"]) == (target, 18.5, unit)


async def test_without_its_unit_a_temperature_is_told_all_the_same(tool: HAToolService, home: Home) -> None:
    home.unit = ""
    out = await _do(tool, THERMOSTAT, "set_temperature", temperature=21)
    assert out.success and out.data["state"] == {"state": "heat", "temperature": 21}


@pytest.mark.parametrize(
    "action, given, state, attributes, already",
    [
        ("set_temperature", {"temperature": 21}, "heat", {"temperature": 21.0}, True),
        ("set_temperature", {"temperature": 21}, "heat", {"temperature": 19.0}, False),
        ("set_temperature", {}, "heat", {"temperature": 19.0}, False),
        ("set_hvac_mode", {"hvac_mode": "heat"}, "heat", {}, True),
        ("set_hvac_mode", {"hvac_mode": "heat"}, "off", {}, False),
        ("set_hvac_mode", {}, "off", {}, False),
        ("volume_set", {"volume_level": 0.35}, "playing", {"volume_level": 0.35}, True),
        ("volume_set", {"volume_level": 0.35}, "playing", {"volume_level": 0.8}, False),
        ("volume_mute", {"is_volume_muted": True}, "playing", {"is_volume_muted": True}, True),
        ("volume_mute", {"is_volume_muted": True}, "playing", {"is_volume_muted": False}, False),
        ("set_percentage", {"percentage": 40}, "on", {"percentage": 40}, True),
        ("close_cover", {}, "closed", {}, True),
        ("close_cover", {}, "open", {}, False),
        ("lock", {}, "locked", {}, True),
        ("unlock", {}, "locked", {}, False),
        ("media_play", {}, "playing", {}, False),
        ("stop_cover", {}, "closed", {}, False),
    ],
)
def test_what_is_already_so_is_no_failure(
    tool: HAToolService, action: str, given: Dict[str, Any], state: str, attributes: Dict[str, Any], already: bool
) -> None:
    current = HAResultingState.from_state(state, attributes)
    assert tool.ha_service._is_requested_state(current, action, given) is already


async def test_what_is_read_speaks_of_percent_as_well(tool: HAToolService, home: Home) -> None:
    home.brightness = 77
    out = await tool._execute_sensor_query({"entity_id": LAMP})
    assert out.data["attributes"] == {"friendly_name": "Lamp", "brightness_pct": 30, "color_temp_kelvin": 2700}


async def test_a_thermometer_has_no_brightness(
    tool: HAToolService, home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(home, "lamp", lambda: {"entity_id": LAMP, "state": "20.5", "attributes": {"unit": "C"}})
    out = await tool._execute_sensor_query({"entity_id": LAMP})
    assert out.data["attributes"] == {"unit": "C"}


def test_what_the_model_reads_names_no_other_scale() -> None:
    tools = HAToolService.TOOL_DEFINITIONS
    for name in ("ha_device_control", "ha_sensor_query", "ma_players"):
        told = json.dumps(tools[name].model_dump(mode="json"))
        for other in ("0-255", "0.0-1.0", "0.0 - 1.0", "mired", "volume_level", '"brightness"', '"color_temp"'):
            assert other not in told, (name, other)
    assert "volume_set" in tools["ha_device_control"].parameters.properties["action"]["enum"]


@pytest.mark.parametrize("kept, percent", [(0, 0), (3, 1), (77, 30), (128, 50), (254, 100), (127.5, 50)])
def test_percent_of_255(kept: float, percent: int) -> None:
    assert in_our_units({"brightness": kept}) == {"brightness_pct": percent}


def test_a_lamp_that_is_off_has_no_brightness() -> None:
    assert in_our_units({"brightness": None, "color_temp": None, "volume_level": "loud", "on": True}) == {"on": True}
