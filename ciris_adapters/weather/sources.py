"""Forecasts for any place on earth, from whoever answers, in one shape.

MET Norway gives its data away to everybody, for any use, for the whole world. Open-Meteo is asked when it doesn't
answer. The third way needs neither of them: the forecast of the European centre, kept on IPFS (``ipfs_forecast.py``).

Everything here is in degrees Celsius, metres per second and millimetres, and in UTC. What the person is told is in
``words.py``.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.open_services import Answer, ask, credit_of
from ciris_engine.logic.utils.places import Place


class Span(BaseModel):
    """An hour of weather, or six where the forecast looks far ahead."""

    at: datetime
    hours: int = Field(1, description="How long it holds for")
    temperature: Optional[float] = Field(None, description="At its beginning, °C")
    low: Optional[float] = None
    high: Optional[float] = None
    wind: Optional[float] = Field(None, description="m/s")
    gusts: Optional[float] = Field(None, description="m/s")
    wind_from: Optional[float] = Field(None, description="Degrees")
    humidity: Optional[float] = Field(None, description="Percent")
    rain: float = Field(0.0, description="Rain or melted snow in the whole span, mm")
    rain_chance: Optional[float] = Field(None, description="Percent")
    sky: str = Field("", description='"light rain showers"')


class Forecast(BaseModel):
    spans: List[Span]
    source: str
    credit: str
    made_at: datetime = Field(..., description="When the forecast was made, or fetched where nobody says")
    old: bool = False


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


# --- MET Norway -------------------------------------------------------------------------------------------------------

_SKY = {"clearsky": "clear", "fair": "mostly clear", "partlycloudy": "partly cloudy", "cloudy": "cloudy", "fog": "fog"}
_SYMBOL = re.compile(r"(light|heavy)?s?(rain|sleet|snow)(showers)?(andthunder)?$")


def sky_of_symbol(symbol: str) -> str:
    """ "lightrainshowersandthunder_day" -> "light rain showers and thunder"."""
    name = symbol.split("_")[0]
    if name in _SKY:
        return _SKY[name]
    match = _SYMBOL.match(name)
    if not match:
        return name
    strength, kind, showers, thunder = match.groups()
    return " ".join(filter(None, (strength, kind, "showers" if showers else "", "and thunder" if thunder else "")))


async def met_norway(place: Place) -> Forecast:
    # They ask for no more than four decimals; two (1 km) say no more about the person than the weather needs.
    where = {"lat": round(place.latitude, 2), "lon": round(place.longitude, 2)}
    answer = await ask("met_norway", "/locationforecast/2.0/complete", where)
    return read_met_norway(answer)


def read_met_norway(answer: Answer) -> Forecast:
    told: Dict[str, Any] = answer.json_object()["properties"]  # type: ignore[assignment]
    spans: List[Span] = []
    for entry in told["timeseries"]:
        at = datetime.fromisoformat(entry["time"].replace("Z", "+00:00"))
        if spans and at < spans[-1].at + timedelta(hours=spans[-1].hours):
            continue  # six hours are told already
        now = entry["data"]["instant"]["details"]
        hours = next((n for n in (1, 6) if f"next_{n}_hours" in entry["data"]), 0)
        if not hours:
            continue
        ahead = entry["data"][f"next_{hours}_hours"]
        details = ahead.get("details", {})
        spans.append(
            Span(
                at=at,
                hours=hours,
                temperature=_number(now.get("air_temperature")),
                low=_number(details.get("air_temperature_min")),
                high=_number(details.get("air_temperature_max")),
                wind=_number(now.get("wind_speed")),
                gusts=_number(now.get("wind_speed_of_gust")),
                wind_from=_number(now.get("wind_from_direction")),
                humidity=_number(now.get("relative_humidity")),
                rain=_number(details.get("precipitation_amount")) or 0.0,
                rain_chance=_number(details.get("probability_of_precipitation")),
                sky=sky_of_symbol(ahead.get("summary", {}).get("symbol_code", "")),
            )
        )
    made = str(told.get("meta", {}).get("updated_at", "")).replace("Z", "+00:00")
    return Forecast(
        spans=spans,
        source="MET Norway",
        credit=credit_of("met_norway"),
        made_at=datetime.fromisoformat(made) if made else answer.asked_at,
        old=answer.old,
    )


# --- Open-Meteo -------------------------------------------------------------------------------------------------------

#: The World Meteorological Organization's numbers for the sky.
_WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light rain showers", 81: "rain showers", 82: "heavy rain showers", 85: "light snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with heavy hail",
}  # fmt: skip

_HOURLY = "temperature_2m,relative_humidity_2m,precipitation,precipitation_probability,weather_code,wind_speed_10m,wind_gusts_10m,wind_direction_10m"


async def open_meteo(place: Place) -> Forecast:
    answer = await ask(
        "open_meteo",
        "/forecast",
        {
            "latitude": round(place.latitude, 2),
            "longitude": round(place.longitude, 2),
            "hourly": _HOURLY,
            "wind_speed_unit": "ms",
            "timezone": "UTC",
            "forecast_days": 10,
        },
    )
    hourly: Dict[str, List[Any]] = answer.json_object()["hourly"]  # type: ignore[assignment]
    this_hour = answer.asked_at.replace(minute=0, second=0, microsecond=0)
    spans = []
    for i, time in enumerate(hourly["time"]):
        at = datetime.fromisoformat(time).replace(tzinfo=timezone.utc)
        temperature = _number(hourly["temperature_2m"][i])
        if at < this_hour or temperature is None:
            continue
        spans.append(
            Span(
                at=at,
                temperature=temperature,
                wind=_number(hourly["wind_speed_10m"][i]),
                gusts=_number(hourly["wind_gusts_10m"][i]),
                wind_from=_number(hourly["wind_direction_10m"][i]),
                humidity=_number(hourly["relative_humidity_2m"][i]),
                rain=_number(hourly["precipitation"][i]) or 0.0,
                rain_chance=_number(hourly["precipitation_probability"][i]),
                sky=_WMO.get(int(hourly["weather_code"][i] or 0), ""),
            )
        )
    return Forecast(
        spans=spans, source="Open-Meteo", credit=credit_of("open_meteo"), made_at=answer.asked_at, old=answer.old
    )


__all__ = ["Forecast", "Span", "met_norway", "open_meteo", "read_met_norway", "sky_of_symbol"]
