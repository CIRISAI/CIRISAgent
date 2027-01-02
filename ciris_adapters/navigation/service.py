"""
Places, ways and what is near, on the open map of the world (OpenStreetMap), without a key or an account.

Where a town lies is looked up on this device. Addresses are asked for at Photon, ways by car, bicycle and on foot at the
Valhalla of the German OpenStreetMap association, trains and buses at Transitous. All of them are run by volunteers for
everybody; what they ask in return stands in ``open_services.py``, and another address can be named there.

How far it is in a straight line this device works out itself, so "how far is it" has an answer without a network.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from ciris_engine.logic.utils.localization import get_preferred_language
from ciris_engine.logic.utils.open_services import Answer, NotAnswered, address_of, ask, credit_of
from ciris_engine.logic.utils.place_search import (
    PlaceNotFound,
    find_place,
    find_places,
    photon_language,
    place_of_photon,
    what_is_at,
)
from ciris_engine.logic.utils.places import Place, direction, distance_km, far, home, says_miles
from ciris_engine.schemas.adapters.tools import (
    ToolDMAGuidance,
    ToolExecutionResult,
    ToolExecutionStatus,
    ToolInfo,
    ToolParameterSchema,
)
from ciris_engine.schemas.services.core import ServiceCapabilities

logger = logging.getLogger(__name__)

#: The tools by their names, as the assistant calls them.
GEOCODE, REVERSE_GEOCODE, ROUTE = "navigation:geocode", "navigation:reverse_geocode", "navigation:route"
NEARBY, MY_LOCATION = "navigation:nearby", "navigation:my_location"
_BY = ("car", "bicycle", "foot", "transit")
_COSTING = {"car": "auto", "bicycle": "bicycle", "foot": "pedestrian"}
_OSRM = {
    "car": "routed-car/route/v1/driving",
    "bicycle": "routed-bike/route/v1/driving",
    "foot": "routed-foot/route/v1/driving",
}

#: The languages Valhalla tells the way in.
_VALHALLA_SPEAKS = {
    "de": "de-DE", "en": "en-US", "es": "es-ES", "fr": "fr-FR", "hi": "hi-IN", "it": "it-IT", "ja": "ja-JP", "ko": "ko-KR",
    "pt": "pt-BR", "ru": "ru-RU", "tr": "tr-TR", "uk": "uk-UA", "vi": "vi-VN", "zh": "zh-CN",
}  # fmt: skip

#: What people look for nearby, as the map calls it.
_NEARBY = {
    "supermarket": "shop:supermarket", "bakery": "shop:bakery", "pharmacy": "amenity:pharmacy", "restaurant": "amenity:restaurant",
    "cafe": "amenity:cafe", "bar": "amenity:bar", "fast_food": "amenity:fast_food", "atm": "amenity:atm", "bank": "amenity:bank",
    "post_office": "amenity:post_office", "fuel": "amenity:fuel", "charging_station": "amenity:charging_station",
    "parking": "amenity:parking", "toilets": "amenity:toilets", "drinking_water": "amenity:drinking_water",
    "library": "amenity:library", "school": "amenity:school", "police": "amenity:police", "playground": "leisure:playground",
    "park": "leisure:park", "hotel": "tourism:hotel", "museum": "tourism:museum", "cinema": "amenity:cinema",
    "bus_stop": "highway:bus_stop", "train_station": "railway:station", "hairdresser": "shop:hairdresser",
    "bicycle_shop": "shop:bicycle", "hardware_store": "shop:doityourself", "hospital": "amenity:hospital",
}  # fmt: skip

_MOST_STEPS = 25
_OUR_LIST = "GeoNames, CC BY 4.0, on this device"


class NavigationToolService:
    """The open map of the world, as tools."""

    def __init__(self) -> None:
        self._running = False
        self._home: Optional[Place] = home()
        self._tools: Dict[str, ToolInfo] = self._define_tools()

    # ========== What the assistant is told of the tools ==========

    def _define_tools(self) -> Dict[str, ToolInfo]:
        lives = f" The person lives in {self._home.full_name}." if self._home else ""
        start = (
            "Left out, it is where the person lives."
            if self._home
            else "Needed: the person hasn't said where they live."
        )
        tools = [
            ToolInfo(
                name=GEOCODE,
                description=f"Find a place, an address or a landmark: where it is, and how far away.{lives}",
                parameters=ToolParameterSchema(
                    type="object",
                    properties={
                        "location": {"type": "string", "description": "Name or address, with the town if known"}
                    },
                    required=["location"],
                ),
                category="navigation",
                when_to_use="Where is X, which of several places of that name is meant",
            ),
            ToolInfo(
                name=REVERSE_GEOCODE,
                description="What is at a point on the map: the address, or the nearest town",
                parameters=ToolParameterSchema(
                    type="object",
                    properties={
                        "latitude": {"type": "number", "description": "Degrees north"},
                        "longitude": {"type": "number", "description": "Degrees east"},
                    },
                    required=["latitude", "longitude"],
                ),
                category="navigation",
                when_to_use="Somebody gives coordinates",
            ),
            ToolInfo(
                name=ROUTE,
                description=f"The way from one place to another: how far, how long, and the directions.{lives}",
                parameters=ToolParameterSchema(
                    type="object",
                    properties={
                        "end": {"type": "string", "description": "Where to"},
                        "start": {"type": "string", "description": f"Where from. {start}"},
                        "by": {
                            "type": "string",
                            "enum": list(_BY),
                            "description": "car (when left out), bicycle, foot, or transit for train and bus with their times",
                        },
                        "leave_at": {
                            "type": "string",
                            "description": "Only for transit: local time YYYY-MM-DDTHH:MM. Now, when left out",
                        },
                        "directions": {
                            "type": "boolean",
                            "description": "True for every turn, not only distance and time",
                        },
                    },
                    required=["end"] if self._home else ["start", "end"],
                ),
                category="navigation",
                when_to_use="How far is it, how long does it take, how do I get there, when does the next train go",
                dma_guidance=ToolDMAGuidance(
                    ethical_considerations="Times are without traffic jams. Say so when it matters."
                ),
            ),
            ToolInfo(
                name=NEARBY,
                description=f"What there is near a place: shops, pharmacies, cafés, cash machines, stops and more.{lives}",
                parameters=ToolParameterSchema(
                    type="object",
                    properties={
                        "what": {
                            "type": "string",
                            "description": f"One of: {', '.join(_NEARBY)}. Or a name, such as that of a chain",
                        },
                        "near": {"type": "string", "description": f"Near which place. {start}"},
                        "within_km": {
                            "type": "number",
                            "description": "How far around, in kilometres. 3 when left out",
                        },
                    },
                    required=["what"] if self._home else ["what", "near"],
                ),
                category="navigation",
                when_to_use="Where is the nearest X, is there an X around here",
            ),
        ]
        if self._home is not None:
            tools.append(
                ToolInfo(
                    name=MY_LOCATION,
                    description=f"Where the person lives ({self._home.full_name}), with coordinates and time zone",
                    parameters=ToolParameterSchema(type="object", properties={}, required=[]),
                    category="navigation",
                    when_to_use="Something depends on where the person is at home",
                    context_enrichment=True,
                    context_enrichment_params={"_cache_ttl": 3600.0},
                )
            )
        return {tool.name: tool for tool in tools}

    def refresh_location(self) -> bool:
        """The person has moved, or has said for the first time where they live. True when that changed anything."""
        before, self._home = self._home, home()
        if before == self._home:
            return False
        self._tools = self._define_tools()
        return True

    # ========== Tool Service Protocol Methods ==========

    async def start(self) -> None:
        self._running = True
        logger.info("Navigation tools ready: %s", ", ".join(self._tools))

    async def stop(self) -> None:  # NOSONAR - the tool service's interface is async
        self._running = False

    async def is_healthy(self) -> bool:  # NOSONAR - the tool service's interface is async
        """Started, and not stopped. That a service outside doesn't answer is no fault of the agent's: the tools say it."""
        return self._running

    def get_capabilities(self) -> ServiceCapabilities:
        capabilities = [GEOCODE, REVERSE_GEOCODE, ROUTE, "domain:navigation"]
        return ServiceCapabilities(
            service_name="navigation",
            actions=list(self._tools),
            version="2.0.0",
            dependencies=[],
            metadata={"capabilities": capabilities},
        )

    def get_service_metadata(self) -> Dict[str, Any]:
        return {
            "data_source": True,
            "data_source_type": "rest",
            "contains_pii": False,
            "gdpr_applicable": False,
            "connector_id": "openstreetmap",
        }

    async def list_tools(self) -> List[str]:
        return list(self._tools)

    async def get_available_tools(self) -> List[str]:
        return list(self._tools)

    async def get_tool_schema(self, tool_name: str) -> Optional[ToolParameterSchema]:
        tool = self._tools.get(tool_name)
        return tool.parameters if tool else None

    async def get_tool_info(self, tool_name: str) -> Optional[ToolInfo]:
        return self._tools.get(tool_name)

    async def get_all_tool_info(self) -> List[ToolInfo]:
        return list(self._tools.values())

    async def validate_parameters(self, tool_name: str, parameters: Dict[str, Any]) -> bool:
        tool = self._tools.get(tool_name)
        return tool is not None and all(name in parameters for name in tool.parameters.required)

    async def get_tool_result(self, correlation_id: str, timeout: float = 30.0) -> Optional[ToolExecutionResult]:
        return None

    async def execute_tool(self, tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        tools: Dict[str, Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = {
            GEOCODE: self._find,
            REVERSE_GEOCODE: self._name,
            ROUTE: self._route,
            NEARBY: self._nearby,
            MY_LOCATION: self._my_location,
        }
        status, data, error = ToolExecutionStatus.COMPLETED, None, None
        if tool_name not in tools:
            status, error = ToolExecutionStatus.NOT_FOUND, f"Unknown tool: {tool_name}"
        else:
            try:
                data = await tools[tool_name](parameters)
            except (NotAnswered, PlaceNotFound) as refusal:
                status, error = ToolExecutionStatus.FAILED, str(refusal)
        return ToolExecutionResult(
            tool_name=tool_name,
            status=status,
            success=status == ToolExecutionStatus.COMPLETED,
            data=data,
            error=error,
            correlation_id=str(uuid4()),
        )

    # ========== The tools ==========

    def _told(self, place: Place, of: Optional[Place] = None) -> Dict[str, Any]:
        """A place as the assistant is told it, with its distance from ``of``."""
        told: Dict[str, Any] = {"name": place.full_name, "kind": place.kind}
        if of is not None and (of.latitude, of.longitude) != (place.latitude, place.longitude):
            told["away"] = f"{far(distance_km(of, place), self._miles(of))} {direction(of, place)}, in a straight line"
        return {**told, "latitude": round(place.latitude, 5), "longitude": round(place.longitude, 5)}

    def _miles(self, place: Optional[Place]) -> bool:
        return says_miles(self._home or place)

    async def _find(self, parameters: Dict[str, Any]) -> Dict[str, Any]:
        text = " ".join(str(parameters.get("location") or parameters.get("place") or "").split())
        if not text:
            raise PlaceNotFound("Which place is meant? Name one in 'location'.")
        found = await find_places(text, self._home, limit=5)
        first = self._told(found[0], self._home)
        told: Dict[str, Any] = {"asked_for": text, **first, "time_zone": found[0].timezone}
        if len(found) > 1:
            told["others_of_that_name"] = [self._told(place, self._home) for place in found[1:]]
        return {
            **told,
            "source": _OUR_LIST if found[0].kind == "town" else credit_of("photon"),
        }

    async def _name(self, parameters: Dict[str, Any]) -> Dict[str, Any]:
        points = await find_place(None, parameters.get("latitude"), parameters.get("longitude"))
        if not points:
            raise PlaceNotFound("'latitude' and 'longitude' are needed.")
        place, there = await what_is_at(points[0].latitude, points[0].longitude)
        told = self._told(place, self._home)
        if there:
            told["what_is_there"] = there
        return {**told, "source": credit_of("photon") if there or place.kind != "town" else _OUR_LIST}

    async def _my_location(self, _: Dict[str, Any]) -> Dict[str, Any]:  # NOSONAR - called like the tools that ask
        if self._home is None:
            raise PlaceNotFound("The person hasn't said where they live.")
        return {**self._told(self._home), "time_zone": self._home.timezone}

    async def _nearby(self, parameters: Dict[str, Any]) -> Dict[str, Any]:
        what = " ".join(str(parameters.get("what") or "").split())
        middle = next(iter(await find_place(parameters.get("near"), near=self._home)), None)
        if not what or middle is None:
            raise PlaceNotFound("What is looked for, and near which place?")
        try:
            around = max(0.2, min(float(parameters.get("within_km") or 3), 50.0))
        except (TypeError, ValueError):
            around = 3.0
        tag = _NEARBY.get(what.lower().replace(" ", "_").replace("é", "e"))
        where: Dict[str, Any] = {
            "lat": round(middle.latitude, 4),
            "lon": round(middle.longitude, 4),
            "lang": photon_language(),
        }
        if tag:
            answer = await ask("photon", "/reverse", {**where, "radius": around, "limit": 10, "osm_tag": tag})
        else:
            answer = await ask(
                "photon", "/api/", {**where, "q": what, "limit": 15, "zoom": 14, "location_bias_scale": 0.1}
            )
        found = [place_of_photon(feature) for feature in _objects(answer.json_object().get("features"))]
        found = sorted((p for p in found if distance_km(middle, p) <= around), key=lambda p: distance_km(middle, p))
        told: Dict[str, Any] = {
            "near": middle.full_name,
            "looked_for": what,
            "within": far(around, self._miles(middle)),
        }
        told["found"] = [
            {
                "name": place.name,
                "kind": place.kind,
                "away": f"{far(distance_km(middle, place), self._miles(middle))} {direction(middle, place)}",
            }
            for place in found[:8]
        ]
        if not found:
            told["result"] = "The map has none there. That it isn't on the map doesn't prove that there is none."
        return {**told, "note": "The map doesn't say whether it is open now.", "source": credit_of("photon")}

    async def _route(self, parameters: Dict[str, Any]) -> Dict[str, Any]:
        to = parameters.get("end") or parameters.get("destination")
        if not to:
            raise PlaceNotFound("Where to? Name it in 'end'.")
        starts = await find_place(parameters.get("start"), near=self._home)
        if not starts:
            raise PlaceNotFound("Where from? The person hasn't said where they live, so name it in 'start'.")
        start = starts[0]
        ends = await find_place(to, near=start)
        end, by = ends[0], str(parameters.get("by") or "car").lower()
        if by not in _BY:
            raise PlaceNotFound(f"'by' is one of {', '.join(_BY)}.")
        miles = self._miles(start)
        told: Dict[str, Any] = {"from": start.full_name, "to": end.full_name, "by": by}
        if len(ends) > 1 and ends[1].name == end.name:
            told["others_of_that_name"] = [place.full_name for place in ends[1:]]
        try:
            if by == "transit":
                return {**told, **await _transit(start, end, parameters.get("leave_at"))}
            return {**told, **await _way(start, end, by, miles, bool(parameters.get("directions")))}
        except NotAnswered as refusal:
            told["in_a_straight_line"] = f"{far(distance_km(start, end), miles)} {direction(start, end)}"
            told["note"] = f"No way could be worked out: {refusal}. The straight line was worked out on this device."
            return told


def _objects(value: Any) -> List[Dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _lasts(seconds: float) -> str:
    """ "2 h 15 min"."""
    minutes = max(1, round(seconds / 60))
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


class _NoWay(NotAnswered):
    """Somebody was asked, and there is none: another answer than nobody having answered."""


async def _way(start: Place, end: Place, by: str, miles: bool, every_turn: bool) -> Dict[str, Any]:
    try:
        return await _valhalla(start, end, by, miles, every_turn)
    except (KeyError, ValueError, TypeError, IndexError) as error:
        logger.warning("Valhalla sent something that can't be read: %s", type(error).__name__)
        return await _osrm(start, end, by, miles)
    except NotAnswered as first:
        try:
            return await _osrm(start, end, by, miles)
        except _NoWay:
            raise
        except NotAnswered:
            raise first from None


async def _valhalla(start: Place, end: Place, by: str, miles: bool, every_turn: bool) -> Dict[str, Any]:
    question = {
        "locations": [{"lat": round(p.latitude, 5), "lon": round(p.longitude, 5)} for p in (start, end)],
        "costing": _COSTING[by],
        "units": "miles" if miles else "kilometers",
        "language": _VALHALLA_SPEAKS.get(get_preferred_language(), "en-US"),
    }
    if not every_turn:
        question["directions_type"] = "none"
    answer = await ask("valhalla", "/route", {"json": json.dumps(question, separators=(",", ":"))}, timeout=20)
    trip: Dict[str, Any] = answer.json_object()["trip"]  # type: ignore[assignment]
    summary = trip["summary"]
    told: Dict[str, Any] = {"distance": _length(summary["length"], miles), "takes": _lasts(summary["time"])}
    if every_turn:
        steps = [step for leg in trip["legs"] for step in leg.get("maneuvers", [])]
        told["directions"] = [_step(step, miles) for step in steps[:_MOST_STEPS]]
        if len(steps) > _MOST_STEPS:
            told["more_steps"] = len(steps) - _MOST_STEPS
    return {**told, "note": "Without traffic jams or closed roads.", "source": credit_of("valhalla")}


def _length(length: float, miles: bool) -> str:
    return far(length * 1.609344 if miles else length, miles)


def _step(step: Dict[str, Any], miles: bool) -> str:
    length = float(step.get("length") or 0)
    return f"{step['instruction']} ({_length(length, miles)})" if length > 0.01 else str(step["instruction"])


async def _osrm(start: Place, end: Place, by: str, miles: bool) -> Dict[str, Any]:
    points = ";".join(f"{p.longitude:.5f},{p.latitude:.5f}" for p in (start, end))
    answer = await ask("osrm", f"/{_OSRM[by]}/{points}", {"overview": "false"}, timeout=20)
    routes = _objects(answer.json_object().get("routes"))
    if not routes:
        raise _NoWay("osrm", "knows no way between these two")
    # Where there is no street it goes on from the nearest one, and that can be on the other side of an ocean.
    if any(float(point.get("distance") or 0) > 5000 for point in _objects(answer.json_object().get("waypoints"))):
        raise _NoWay("osrm", "knows no way between these two")
    told = {"distance": far(routes[0]["distance"] / 1000, miles), "takes": _lasts(routes[0]["duration"])}
    return {**told, "note": "Without traffic jams or closed roads.", "source": credit_of("osrm")}


async def _transit(start: Place, end: Place, leave_at: Any) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "fromPlace": f"{start.latitude:.5f},{start.longitude:.5f}",
        "toPlace": f"{end.latitude:.5f},{end.longitude:.5f}",
        "numItineraries": 3,
    }
    leave = datetime.now(timezone.utc)
    if leave_at:
        try:
            leave = datetime.fromisoformat(str(leave_at).replace("Z", "+00:00"))
        except ValueError:
            raise PlaceNotFound("'leave_at' is a time like 2026-12-31T18:30.") from None
        leave = leave if leave.tzinfo else leave.replace(tzinfo=start.zone())
    params["time"] = f"{leave.astimezone(timezone.utc):%Y-%m-%dT%H:%M:00Z}"
    answer: Answer = await ask("transitous", "/api/v5/plan", params, timeout=30)
    trips = [_trip(trip, start, end) for trip in _objects(answer.json_object().get("itineraries"))[:3]]
    if not trips:
        raise NotAnswered("transitous", "knows no connection between these two at that time")
    return {
        "connections": trips,
        "note": "Local times. 'live' means with the delays known now.",
        "source": credit_of("transitous"),
    }


def _trip(trip: Dict[str, Any], start: Place, end: Place) -> Dict[str, Any]:
    legs = _objects(trip.get("legs"))
    return {
        "leaves": _clock(trip["startTime"], start),
        "arrives": _clock(trip["endTime"], end),
        "takes": _lasts(trip["duration"]),
        "changes": trip.get("transfers", 0),
        "legs": [
            _leg(leg, start) for leg in legs if leg.get("mode") != "WALK" or float(leg.get("duration") or 0) >= 120
        ],
    }


def _clock(time: str, place: Place) -> str:
    at = datetime.fromisoformat(time.replace("Z", "+00:00")).astimezone(place.zone())
    later = (at.date() - datetime.now(place.zone()).date()) >= timedelta(days=1)
    return f"{at:%Y-%m-%d %H:%M}" if later else f"{at:%H:%M}"


def _leg(leg: Dict[str, Any], start: Place) -> str:
    names = {"START": "the start", "END": "the destination"}
    from_, to = (names.get(leg[k]["name"], leg[k]["name"]) for k in ("from", "to"))
    if leg.get("mode") == "WALK":
        return f"Walk from {from_} to {to}, {_lasts(leg['duration'])}"
    line = " ".join(filter(None, (str(leg.get("mode", "")).replace("_", " ").lower(), leg.get("routeShortName"))))
    live = ", live" if leg.get("realTime") else ""
    heading = f" towards {leg['headsign']}" if leg.get("headsign") else ""
    return f"{_clock(leg['startTime'], start)} {line}{heading} from {from_} to {to}, there {_clock(leg['endTime'], start)}{live}"


def asks() -> List[str]:
    """Whom the navigation tools ask, for the switch in the setup."""
    names = {"photon": "Photon", "valhalla": "FOSSGIS", "transitous": "Transitous"}
    return [title for service, title in names.items() if address_of(service)]


__all__: Tuple[str, ...] = ("NavigationToolService", "asks")
