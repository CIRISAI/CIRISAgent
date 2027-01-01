"""Places, ways and what is near: from the open map, and what this device can work out itself where nobody answers."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from ciris_adapters.navigation import Adapter
from ciris_adapters.navigation.service import NavigationToolService
from ciris_engine.schemas.adapters.tools import ToolExecutionResult
from tests.fixtures.open_services import OpenAnswers

PHOTON = "https://photon.komoot.io"
VALHALLA = "https://valhalla1.openstreetmap.de/route"
OSRM = "https://routing.openstreetmap.de"
TRANSITOUS = "https://api.transitous.org/api/v5/plan"


async def tell(tool: str, service: Optional[NavigationToolService] = None, **parameters: Any) -> ToolExecutionResult:
    return await (service or NavigationToolService()).execute_tool(f"navigation:{tool}", parameters)


async def told(tool: str, **parameters: Any) -> Dict[str, Any]:
    result = await tell(tool, **parameters)
    assert result.success, result.error
    assert result.data is not None, result.error
    return result.data


@pytest.fixture
def berlin(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> OpenAnswers:
    monkeypatch.setenv("CIRIS_USER_CITY", "Berlin")
    return open_answers


def shop(name: str, lat: float, lon: float, value: str = "pharmacy") -> Dict[str, Any]:
    where = {"street": "Rathausstraße", "housenumber": "5", "city": "Berlin", "country": "Germany", "countrycode": "DE"}
    told = {"name": name, "osm_key": "amenity", "osm_value": value, "type": "house", **where}
    return {"properties": told, "geometry": {"coordinates": [lon, lat]}}


def way(length: float, seconds: float, steps: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    leg = {"maneuvers": steps} if steps else {}
    return {"trip": {"summary": {"length": length, "time": seconds}, "legs": [leg]}}


async def test_where_a_town_is_needs_no_network(berlin: OpenAnswers) -> None:
    munich = await told("geocode", location="Munich")
    assert munich["name"] == "Munich, Bavaria, Germany"
    assert munich["time_zone"] == "Europe/Berlin"
    assert munich["away"] == "505 km south, in a straight line"
    assert "GeoNames" in munich["source"]
    springfields = await told("geocode", location="Springfield")
    assert len(springfields["others_of_that_name"]) == 4
    assert not berlin.asked


async def test_what_is_at_a_point(berlin: OpenAnswers) -> None:
    berlin.give(PHOTON, {"features": [shop("Bezirksapotheke", 52.5187, 13.4080)]})
    there = await told("reverse_geocode", latitude=52.5187, longitude=13.4080)
    assert there["name"] == "Rathausstraße 5, Berlin, Germany"
    assert there["what_is_there"] == ["Bezirksapotheke"]
    assert "OpenStreetMap" in there["source"]
    refused = await tell("reverse_geocode", latitude="x")
    assert not refused.success
    assert "'latitude' and 'longitude'" in str(refused.error)


async def test_the_way_from_home(berlin: OpenAnswers) -> None:
    berlin.give(VALHALLA, way(36.9, 2820))
    there = await told("route", end="Potsdam")
    assert (there["distance"], there["takes"], there["by"]) == ("37 km", "47 min", "car")
    assert there["from"].startswith("Berlin")
    assert "directions" not in there
    asked = json.loads(berlin.params(VALHALLA)[0]["json"])
    assert asked["costing"] == "auto"
    assert asked["directions_type"] == "none"
    assert asked["units"] == "kilometers"


async def test_directions_in_miles_where_people_speak_of_miles(
    open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CIRIS_USER_CITY", "Boston")
    steps = [{"instruction": "Drive south.", "length": 12.0}, {"instruction": "You have arrived.", "length": 0.0}]
    open_answers.give(VALHALLA, way(12.0, 5400, steps))
    there = await told("route", end="Quincy, Massachusetts", by="bicycle", directions=True)
    assert (there["distance"], there["takes"]) == ("12 miles", "1 h 30 min")
    assert there["directions"] == ["Drive south. (12 miles)", "You have arrived."]


async def test_the_second_router_when_the_first_does_not_answer(berlin: OpenAnswers) -> None:
    berlin.give(VALHALLA, status=400)  # further than it goes
    berlin.give(
        OSRM, {"routes": [{"distance": 2316000, "duration": 80000}], "waypoints": [{"distance": 20}, {"distance": 9}]}
    )
    there = await told("route", end="Lisbon, Portugal")
    assert (there["distance"], there["takes"]) == ("2316 km", "22 h 13 min")


async def test_no_way_over_an_ocean(berlin: OpenAnswers) -> None:
    """The router goes on from the nearest street it has, and that was on this side: "New York, 2829 km, 29 hours"."""
    berlin.give(VALHALLA, status=400)
    berlin.give(
        OSRM,
        {"routes": [{"distance": 2829480, "duration": 104922}], "waypoints": [{"distance": 20}, {"distance": 4e6}]},
    )
    there = await told("route", end="New York")
    assert "distance" not in there
    assert there["in_a_straight_line"] == "6385 km north-west"
    assert "knows no way between these two" in there["note"]


async def test_how_far_it_is_without_a_network(berlin: OpenAnswers) -> None:
    there = await told("route", end="Hamburg")
    assert there["in_a_straight_line"] == "255 km north-west"
    assert "can't be reached" in there["note"]


async def test_trains_and_buses_in_local_time(berlin: OpenAnswers) -> None:
    leave = (datetime.now(timezone.utc) + timedelta(days=3)).replace(hour=6, minute=3, second=0, microsecond=0)
    arrive = leave + timedelta(hours=2, minutes=5)

    def at(when: datetime) -> str:
        return f"{when:%Y-%m-%dT%H:%M:%SZ}"

    def leg(mode: str, start: datetime, end: datetime, **more: Any) -> Dict[str, Any]:
        times = {"startTime": at(start), "endTime": at(end), "duration": (end - start).total_seconds()}
        return {"mode": mode, **times, "from": {"name": "START"}, "to": {"name": "Berlin Hbf"}, **more}

    train = {
        "from": {"name": "Berlin Hbf"},
        "to": {"name": "Hamburg Hbf"},
        "routeShortName": "ICE 802",
        "realTime": True,
    }
    legs = [
        leg("WALK", leave - timedelta(minutes=7), leave),
        leg("HIGHSPEED_RAIL", leave, arrive, headsign="Hamburg-Altona", **train),
        leg("WALK", arrive, arrive + timedelta(seconds=30)),
    ]
    trip = {
        "startTime": at(leave - timedelta(minutes=7)),
        "endTime": at(arrive),
        "duration": 7920,
        "transfers": 0,
        "legs": legs,
    }
    berlin.give(TRANSITOUS, {"itineraries": [trip]})
    there = await told("route", end="Hamburg", by="transit", leave_at=f"{leave:%Y-%m-%d}T06:00")
    one = there["connections"][0]
    from ciris_engine.logic.utils.places import find_towns

    local = leave.astimezone(find_towns("Berlin")[0].zone())
    assert one["takes"] == "2 h 12 min"
    assert one["changes"] == 0
    assert len(one["legs"]) == 2
    assert one["legs"][1].startswith(
        f"{local:%Y-%m-%d %H:%M} highspeed rail ICE 802 towards Hamburg-Altona from Berlin Hbf"
    )
    assert one["legs"][1].endswith(", live")
    # Six o'clock was said, and six o'clock in Berlin is meant
    there_time = datetime.fromisoformat(berlin.params(TRANSITOUS)[0]["time"].replace("Z", "+00:00"))
    assert there_time.astimezone(local.tzinfo).hour == 6


async def test_a_time_nobody_can_read(berlin: OpenAnswers) -> None:
    result = await tell("route", end="Hamburg", by="transit", leave_at="tomorrow")
    assert not result.success
    assert "2026-12-31T18:30" in str(result.error)


async def test_what_is_near_with_the_nearest_first(berlin: OpenAnswers) -> None:
    far_away = shop("Too far", 53.5, 13.4)
    berlin.give(PHOTON, {"features": [far_away, shop("Second", 52.53, 13.41053), shop("First", 52.525, 13.41053)]})
    near = await told("nearby", what="Pharmacy")
    assert [place["name"].split(",")[0] for place in near["found"]] == ["First", "Second"]
    assert near["found"][0]["away"] == "70 m north"
    assert near["within"] == "3.0 km"
    asked = berlin.params(PHOTON)[0]
    assert asked["osm_tag"] == "amenity:pharmacy"
    assert "q" not in asked


async def test_a_chain_is_looked_for_by_its_name(berlin: OpenAnswers) -> None:
    berlin.give(PHOTON, {"features": []})
    near = await told("nearby", what="IKEA", within_km=500)
    assert near["found"] == []
    assert "doesn't prove" in near["result"]
    assert near["within"] == "50 km"
    assert berlin.params(PHOTON)[0]["q"] == "IKEA"


async def test_what_is_missing_is_said(open_answers: OpenAnswers) -> None:
    for tool, parameters, said in (
        ("route", {"end": "Hamburg"}, "Where from?"),
        ("route", {}, "Where to?"),
        ("nearby", {"what": "cafe"}, "near which place?"),
        ("geocode", {}, "Which place is meant?"),
        ("my_location", {}, "hasn't said where they live"),
        ("route", {"start": "Berlin", "end": "Hamburg", "by": "plane"}, "'by' is one of car, bicycle, foot, transit"),
    ):
        result = await tell(tool, **parameters)
        assert not result.success, tool
        assert said in str(result.error), tool


async def test_what_the_assistant_is_told_follows_where_the_person_lives(
    open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = NavigationToolService()
    route = await service.get_tool_info("navigation:route")
    assert route is not None
    assert route.parameters.required == ["start", "end"]
    assert not await service.validate_parameters("navigation:route", {"end": "Hamburg"})
    monkeypatch.setenv("CIRIS_USER_CITY", "Berlin")
    assert service.refresh_location()
    route = await service.get_tool_info("navigation:route")
    assert route is not None
    assert route.parameters.required == ["end"]
    assert "Berlin" in route.description
    assert await service.validate_parameters("navigation:route", {"end": "Hamburg"})
    here = (await tell("my_location", service)).data
    assert here is not None
    assert here["name"].startswith("Berlin")
    assert here["time_zone"] == "Europe/Berlin"


async def test_the_adapter(open_answers: OpenAnswers) -> None:
    adapter = Adapter(runtime=None)
    assert [r.provider for r in adapter.get_services_to_register()] == [adapter.navigation_service]
    assert not await adapter.navigation_service.is_healthy()
    await adapter.start()
    assert await adapter.navigation_service.is_healthy()
    await adapter.stop()
    assert not await adapter.navigation_service.is_healthy()
    assert adapter.get_config().settings == {"asks": "Photon, FOSSGIS, Transitous"}
