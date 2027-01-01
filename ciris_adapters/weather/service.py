"""
Weather for any place on earth, without a key or an account.

Three tools: what it is like now, what it will be like, and which official warnings are in force. A place is named in
words ("Nairobi", "Springfield, Illinois"); left out, it is the person's own. Where a town lies is looked up on this
device.

LIABILITY: This is informational only, not professional meteorological advice.
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from ciris_engine.logic.utils.open_services import NotAnswered, address_of
from ciris_engine.logic.utils.place_search import PlaceNotFound, find_place
from ciris_engine.logic.utils.places import Place, home, says_fahrenheit, says_miles
from ciris_engine.schemas.adapters.tools import (
    ToolDMAGuidance,
    ToolDocumentation,
    ToolExecutionResult,
    ToolExecutionStatus,
    ToolInfo,
    ToolParameterSchema,
)
from ciris_engine.schemas.services.core import ServiceCapabilities

from .alerts import warnings_for
from .ipfs_forecast import from_ipfs
from .ipfs_forecast import is_ready as ipfs_is_ready
from .sources import Forecast, Span, met_norway, open_meteo
from .words import Units, by_the_hour, days, moment

logger = logging.getLogger(__name__)

#: The tools by their names, as the assistant calls them.
CURRENT, FORECAST = "weather:current", "weather:forecast"
ALERTS, MY_LOCATION = "weather:alerts", "weather:my_location"
_MOST_DAYS = 9
_FOR_THE_CONTEXT = 5.0  # seconds

Source = Callable[[Place], Awaitable[Forecast]]

_SOURCES: Dict[str, Source] = {"met_norway": met_norway, "open_meteo": open_meteo, "ipfs": from_ipfs}


def _order() -> List[str]:
    """Whom to ask, one after the other. CIRIS_WEATHER_SOURCE puts one of them first."""
    order = ["met_norway", "open_meteo"] + (["ipfs"] if ipfs_is_ready() else [])
    first = os.environ.get("CIRIS_WEATHER_SOURCE", "").strip().lower()
    return sorted(order, key=lambda name: name != first)


async def forecast_for(place: Place) -> Forecast:
    """The first forecast somebody gives. Raises ``NotAnswered`` when nobody does."""
    refusals = []
    for name in _order():
        try:
            forecast = await _SOURCES[name](place)
            if forecast.spans:
                return forecast
            refusals.append(NotAnswered(name, "has nothing for this place"))
        except NotAnswered as error:
            refusals.append(error)
        except (KeyError, ValueError, TypeError, IndexError) as error:
            logger.warning("The forecast of %s could not be read: %s", name, type(error).__name__)
            refusals.append(NotAnswered(name, "sent something that can't be read"))
    raise refusals[0]


_PLACE = {
    "place": {
        "type": "string",
        "description": "Town, address or landmark, with its region or country where the name alone is not clear: "
        "'Nairobi', 'Springfield, Illinois'. Leave it out for where the person lives.",
    },
    "latitude": {"type": "number", "description": "Instead of a place: degrees north"},
    "longitude": {"type": "number", "description": "Instead of a place: degrees east"},
}


class WeatherToolService:
    """
    The weather, from public weather services.

    SAFE DOMAIN: Weather and atmospheric conditions only.
    NO medical/health capabilities.
    """

    def __init__(self) -> None:
        self._running = False
        self._home: Optional[Place] = home()
        self._tools: Dict[str, ToolInfo] = self._define_tools()

    # ========== What the assistant is told of the tools ==========

    def _define_tools(self) -> Dict[str, ToolInfo]:
        lives = f" The person lives in {self._home.full_name}." if self._home else ""
        guidance = ToolDMAGuidance(
            when_not_to_use="Not for medical decisions, and not the only source where a life depends on it."
        )
        tools = [
            ToolInfo(
                name=CURRENT,
                description=f"The weather now, and in the next hours, anywhere in the world.{lives}",
                parameters=ToolParameterSchema(type="object", properties=_PLACE, required=[]),
                category="weather",
                when_to_use="How is the weather, is it raining, how warm is it, do I need an umbrella now",
                dma_guidance=guidance,
            ),
            ToolInfo(
                name=FORECAST,
                description=f"The weather of the next days, anywhere in the world, for up to {_MOST_DAYS} days.{lives}",
                parameters=ToolParameterSchema(
                    type="object",
                    properties={
                        **_PLACE,
                        "days": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MOST_DAYS,
                            "description": "How many days, today included. 3 when left out; enough to reach the day that is asked for.",
                        },
                        "by_hour": {
                            "type": "string",
                            "description": "A day (YYYY-MM-DD) to be told hour by hour, for 'when will it stop raining'",
                        },
                    },
                    required=[],
                ),
                category="weather",
                when_to_use="Tomorrow, the weekend, a day of the next nine: rain, temperature, wind, sunrise and sunset",
                dma_guidance=guidance,
            ),
            ToolInfo(
                name=ALERTS,
                description=f"Official weather warnings in force for a place, worldwide.{lives}",
                parameters=ToolParameterSchema(type="object", properties=_PLACE, required=[]),
                category="weather",
                when_to_use="Storm, flood, heat or snow warnings; is it safe to travel",
                documentation=ToolDocumentation(
                    quick_start="Read 'result' first: it says whether anybody could be asked at all.",
                    detailed_instructions="Never say that there is no warning when 'result' says that it could not be "
                    "looked up. When none is found, pass on the name of the national service, which has the last word.",
                ),
                dma_guidance=guidance,
            ),
        ]
        if self._home is not None:
            tools.append(
                ToolInfo(
                    name=MY_LOCATION,
                    description=f"The weather now where the person lives ({self._home.full_name})",
                    parameters=ToolParameterSchema(type="object", properties={}, required=[]),
                    category="weather",
                    when_to_use="The weather at home",
                    context_enrichment=True,
                    # The setup promises that nothing is sent before the person asks.
                    context_enrichment_params={"_cache_ttl": 900.0, "_when_asked": True},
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
        logger.info("Weather tools ready: %s", ", ".join(self._tools))

    async def stop(self) -> None:  # NOSONAR - the tool service's interface is async
        self._running = False

    async def is_healthy(self) -> bool:  # NOSONAR - the tool service's interface is async
        """Started, and not stopped. That a service outside doesn't answer is no fault of the agent's: the tools say it."""
        return self._running

    def get_capabilities(self) -> ServiceCapabilities:
        return ServiceCapabilities(
            service_name="weather",
            actions=list(self._tools),
            version="2.0.0",
            dependencies=[],
            metadata={"capabilities": [CURRENT, FORECAST, ALERTS, "domain:weather"]},
        )

    def get_service_metadata(self) -> Dict[str, Any]:
        return {
            "data_source": True,
            "data_source_type": "rest",
            "contains_pii": False,
            "gdpr_applicable": False,
            "connector_id": "weather",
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

    async def validate_parameters(  # NOSONAR - the interface's signature; each tool checks its own parameters
        self, tool_name: str, parameters: Dict[str, Any]
    ) -> bool:
        return tool_name in self._tools

    async def get_tool_result(self, correlation_id: str, timeout: float = 30.0) -> Optional[ToolExecutionResult]:
        return None

    async def execute_tool(self, tool_name: str, parameters: Dict[str, Any]) -> ToolExecutionResult:
        tools: Dict[str, Callable[[Place, Dict[str, Any]], Awaitable[Dict[str, Any]]]] = {
            CURRENT: self._now,
            MY_LOCATION: self._at_home,
            FORECAST: self._forecast,
            ALERTS: self._warnings,
        }
        if tool_name not in tools:
            return self._result(tool_name, ToolExecutionStatus.NOT_FOUND, error=f"Unknown tool: {tool_name}")
        try:
            found = await self._places({} if tool_name == MY_LOCATION else parameters)
            if not found:
                raise PlaceNotFound("Which place is meant? The person hasn't said where they live, so name one.")
            told = await tools[tool_name](found[0], parameters)
            if len(found) > 1:
                told["others_of_that_name"] = [place.full_name for place in found[1:]]
            return self._result(tool_name, ToolExecutionStatus.COMPLETED, data=told)
        except (NotAnswered, PlaceNotFound) as error:
            return self._result(tool_name, ToolExecutionStatus.FAILED, error=str(error))

    @staticmethod
    def _result(
        tool: str, status: ToolExecutionStatus, data: Optional[Dict[str, Any]] = None, error: Optional[str] = None
    ) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=tool,
            status=status,
            success=status == ToolExecutionStatus.COMPLETED,
            data=data,
            error=error,
            correlation_id=str(uuid4()),
        )

    # ========== The tools ==========

    async def _places(self, parameters: Dict[str, Any]) -> List[Place]:
        named = parameters.get("place") or parameters.get("location")
        where = parameters.get("latitude"), parameters.get("longitude")
        return await find_place(named, *where, near=self._home, around_here=False)

    def _units(self, place: Place) -> Units:
        """The person's own, wherever they ask about; those of the place where nobody knows the person's."""
        chosen = os.environ.get("CIRIS_WEATHER_UNITS", "").strip().lower()
        if chosen in ("metric", "imperial"):
            return Units(fahrenheit=chosen == "imperial", miles=chosen == "imperial")
        whose = self._home or place
        return Units(fahrenheit=says_fahrenheit(whose), miles=says_miles(whose))

    async def _now(self, place: Place, _: Dict[str, Any]) -> Dict[str, Any]:
        forecast = await forecast_for(place)
        spans, now = forecast.spans, datetime.now(timezone.utc)
        first = next((i for i, span in enumerate(spans) if span.at + timedelta(hours=span.hours) > now), 0)
        units, zone = self._units(place), place.zone()
        return {
            "place": place.full_name,
            "local_time": f"{now.astimezone(zone):%A %Y-%m-%d %H:%M}",
            "now": moment(spans[first], zone, units).model_dump(exclude_defaults=True, exclude={"time"}),
            "next_hours": by_the_hour(_some_hours(spans[first + 1 :]), zone, units, now.astimezone(zone).date()),
            **_source(forecast),
        }

    async def _at_home(self, place: Place, _: Dict[str, Any]) -> Dict[str, Any]:
        """For whoever looks at it, and for the context of the thoughts after that: it keeps nobody waiting, and a missing
        network is no error of the agent's."""
        try:
            return await asyncio.wait_for(self._now(place, {}), _FOR_THE_CONTEXT)
        except (NotAnswered, asyncio.TimeoutError) as error:
            why = str(error) if isinstance(error, NotAnswered) else "nobody answered in time"
            here = datetime.now(timezone.utc).astimezone(place.zone())
            told = {"place": place.full_name, "local_time": f"{here:%A %Y-%m-%d %H:%M}"}
            return {**told, "weather": f"Not known at the moment: {why}. Asking again later may help."}

    async def _forecast(self, place: Place, parameters: Dict[str, Any]) -> Dict[str, Any]:
        forecast = await forecast_for(place)
        units, zone, now = self._units(place), place.zone(), datetime.now(timezone.utc)
        hour_by_hour = str(parameters.get("by_hour") or "")[:10]
        told: Dict[str, Any] = {"place": place.full_name, "local_time": f"{now.astimezone(zone):%A %Y-%m-%d %H:%M}"}
        count = _whole(parameters.get("days"), 3)
        told["days"] = [d.model_dump(exclude_defaults=True) for d in days(forecast, place, units, count, now)]
        if hour_by_hour:
            that_day = [span for span in forecast.spans if span.at.astimezone(zone).date().isoformat() == hour_by_hour]
            told["hours"] = (
                by_the_hour(that_day, zone, units, that_day[0].at.astimezone(zone).date())
                if that_day
                else f"The forecast doesn't reach {hour_by_hour}"
            )
        return {**told, **_source(forecast)}

    async def _warnings(self, place: Place, _: Dict[str, Any]) -> Dict[str, Any]:
        found = await warnings_for(place)
        told: Dict[str, Any] = {"place": place.full_name}
        if not found.looked:
            told["result"] = f"It could not be looked up whether a warning is in force: {found.why_not}."
            return told
        if found.here:
            told["result"] = f"{len(found.here)} official warning{'s' if len(found.here) > 1 else ''} in force here."
            told["warnings"] = [w.model_dump(exclude_defaults=True) for w in found.here[:6]]
        else:
            itself = " itself" if found.maybe_here else ""
            told["result"] = f"No warning for this place{itself} in {found.asked}."
        if found.maybe_here:
            count = len(found.maybe_here)
            told["result"] += f" {count} for the region or a district close by, which may hold here: see 'maybe_here'."
            told["maybe_here"] = [w.model_dump(exclude_defaults=True) for w in found.maybe_here[:4]]
        if found.elsewhere_count:
            told["elsewhere_in_the_country"] = {"count": found.elsewhere_count, "some_of_them": found.elsewhere}
        if found.not_placed:
            told["not_known_whether_here"] = (
                f"{found.not_placed} more in {place.country} don't say in the list where they hold"
            )
        if found.national_service:
            told["has_the_last_word"] = found.national_service
        if found.old:
            told["note"] = "The list could not be fetched now; this is what it said within the last six hours."
        return {**told, "source": found.credit}


def _some_hours(spans: List[Span]) -> List[Span]:
    """Every third hour of the next twelve."""
    return [span for i, span in enumerate(spans[:12]) if i % 3 == 2 or span.hours > 1][:4]


def _whole(value: Any, otherwise: int) -> int:
    try:
        return max(1, min(int(value), _MOST_DAYS))
    except (TypeError, ValueError):
        return otherwise


def _source(forecast: Forecast) -> Dict[str, Any]:
    told: Dict[str, Any] = {"source": forecast.credit}
    if forecast.old:
        told["note"] = (
            f"{forecast.source} doesn't answer now; this is its forecast of {forecast.made_at:%Y-%m-%d %H:%M} UTC."
        )
    return told


def asks() -> List[str]:
    """Whom the weather tools ask, for the switch in the setup."""
    names = {"met_norway": "MET Norway", "open_meteo": "Open-Meteo", "ipfs": "IPFS"}
    first = [names[source] for source in _order() if address_of(source)][:1]
    return [*first, *(["WMO"] if address_of("wmo_warnings") else [])]


__all__: Tuple[str, ...] = ("WeatherToolService", "asks", "forecast_for")
