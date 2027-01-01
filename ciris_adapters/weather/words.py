"""A forecast in the words and units somebody there would use: "6 °C", "14 km/h from the south-west".

One value for each thing, with its unit in it. Whoever reads a bare 77 has to guess, and guesses wrong
(CIRISAgent#1521).
"""

import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.places import Place, compass

from .sources import Forecast, Span

#: What a part of the day is remembered for, the worst first.
_MATTERS = ("thunder", "hail", "heavy", "freezing", "snow", "sleet", "rain", "drizzle", "fog")
_PARTS = (("night", 0, 6), ("morning", 6, 12), ("afternoon", 12, 18), ("evening", 18, 24))


class Units(BaseModel):
    fahrenheit: bool = False
    miles: bool = False

    def degrees(self, celsius: float) -> str:
        return f"{round(celsius * 9 / 5 + 32)} °F" if self.fahrenheit else f"{round(celsius) + 0} °C"

    def speed(self, metres_a_second: float) -> str:
        return f"{round(metres_a_second * 2.23694)} mph" if self.miles else f"{round(metres_a_second * 3.6)} km/h"

    def rain(self, millimetres: float) -> str:
        if self.fahrenheit:
            return f"{millimetres / 25.4:.2f} inches"
        return f"{millimetres:.1f} mm" if millimetres < 10 else f"{round(millimetres)} mm"


class Moment(BaseModel):
    """What somebody is told of an hour."""

    time: str
    temperature: str = ""
    conditions: str = ""
    wind: str = ""
    humidity: str = ""
    rain: str = Field("", description="Rain or snow in this hour, or in these six")
    chance_of_rain: str = ""

    def in_a_line(self) -> str:
        """As somebody would say it: "18 °C, light rain, 0.6 mm (chance 60%), wind 14 km/h from the south-west"."""
        rain = "no rain" if self.rain == "none" else self.rain
        if self.chance_of_rain:
            rain += f" (chance {self.chance_of_rain})"
        return ", ".join(filter(None, (self.temperature, self.conditions, rain, self.wind and f"wind {self.wind}")))


class Day(BaseModel):
    """What somebody is told of a day."""

    day: str
    low: str = ""
    high: str = ""
    conditions: Dict[str, str] = Field(default_factory=dict, description="By part of the day")
    rain: str = ""
    chance_of_rain: str = ""
    wind: str = ""
    sunrise: str = ""
    sunset: str = ""


def _wind(span: Span, units: Units) -> str:
    if span.wind is None:
        return ""
    text = units.speed(span.wind)
    if span.wind_from is not None and span.wind >= 0.5:
        text += f" from the {compass(span.wind_from)}"
    if span.gusts is not None and span.gusts > max(span.wind * 1.4, 8.0):
        text += f", gusts up to {units.speed(span.gusts)}"
    return text


def moment(span: Span, zone: tzinfo, units: Units) -> Moment:
    at = span.at.astimezone(zone)
    until = (span.at + timedelta(hours=span.hours)).astimezone(zone)
    return Moment(
        time=f"{at:%Y-%m-%d %H:%M}" + (f" to {until:%H:%M}" if span.hours > 1 else ""),
        temperature=units.degrees(span.temperature) if span.temperature is not None else "",
        conditions=span.sky,
        wind=_wind(span, units),
        humidity=f"{round(span.humidity)}%" if span.humidity is not None else "",
        rain=units.rain(span.rain) if span.rain > 0 else "none",
        chance_of_rain=f"{round(span.rain_chance)}%" if span.rain_chance is not None else "",
    )


def by_the_hour(spans: List[Span], zone: tzinfo, units: Units, today: date) -> Dict[str, str]:
    """Each hour in a line, under its time: "15:00", and "Friday 03:00" when that is another day than ``today``."""
    told: Dict[str, str] = {}
    for span in spans:
        at = span.at.astimezone(zone)
        time = f"{at:%H:%M}" if at.date() == today else f"{at:%A %H:%M}"
        if span.hours > 1:
            time += f" to {(span.at + timedelta(hours=span.hours)).astimezone(zone):%H:%M}"
        # In the night in which summer time ends, one hour comes twice.
        told[f"{time} once more" if time in told else time] = moment(span, zone, units).in_a_line()
    return told


def _the_sky(spans: List[Span]) -> str:
    """One word for several hours: what comes down in them, else what it looks like for most of the time."""
    skies = [span.sky for span in spans if span.sky]
    for word in _MATTERS:
        worst = [sky for sky in skies if word in sky]
        if worst:
            return Counter(worst).most_common(1)[0][0]
    return Counter(skies).most_common(1)[0][0] if skies else ""


def _span_in(span: Span, zone: tzinfo) -> Tuple[date, float]:
    """The day a span belongs to, and the hour in its middle."""
    middle = (span.at + timedelta(hours=span.hours / 2)).astimezone(zone)
    return middle.date(), middle.hour + middle.minute / 60


def days(forecast: Forecast, place: Place, units: Units, count: int, now: Optional[datetime] = None) -> List[Day]:
    zone = place.zone()
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    of_day: Dict[date, List[Span]] = {}
    for span in forecast.spans:
        of_day.setdefault(_span_in(span, zone)[0], []).append(span)
    return [_day(day, spans, place, units, today) for day, spans in sorted(of_day.items()) if day >= today][:count]


def _day(day: date, spans: List[Span], place: Place, units: Units, today: date) -> Day:
    zone = place.zone()
    heat = [t for span in spans for t in (span.temperature, span.low, span.high) if t is not None]
    called = {0: " (today)", 1: " (tomorrow)"}.get((day - today).days, "")
    parts = {}
    for name, first, last in _PARTS:
        within = [span for span in spans if first <= _span_in(span, zone)[1] < last]
        if sky := _the_sky(within):
            parts[name] = sky
    chances = [span.rain_chance for span in spans if span.rain_chance is not None]
    strongest = max((span for span in spans if span.wind is not None), key=lambda s: s.wind or 0, default=None)
    rise, set_ = sun(day, place.latitude, place.longitude)
    rain = sum(span.rain for span in spans)
    return Day(
        day=f"{day:%A} {day.isoformat()}{called}",
        low=units.degrees(min(heat)) if heat else "",
        high=units.degrees(max(heat)) if heat else "",
        conditions=parts,
        rain=units.rain(rain) if rain > 0 else "none",
        chance_of_rain=f"{round(max(chances))}%" if chances else "",
        wind=f"up to {_wind(strongest, units)}" if strongest is not None else "",
        sunrise=f"{rise.astimezone(zone):%H:%M}" if rise else "",
        sunset=f"{set_.astimezone(zone):%H:%M}" if set_ else "",
    )


def sun(day: date, latitude: float, longitude: float) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Sunrise and sunset, by the formula of the American weather service, to a minute or two. None where the sun doesn't
    rise or set that day."""
    year = 2 * math.pi / (366 if day.year % 4 == 0 else 365) * (day.timetuple().tm_yday - 1 + 0.5)
    equation = 229.18 * (
        0.000075
        + 0.001868 * math.cos(year)
        - 0.032077 * math.sin(year)
        - 0.014615 * math.cos(2 * year)
        - 0.040849 * math.sin(2 * year)
    )
    tilt = (
        0.006918 - 0.399912 * math.cos(year) + 0.070257 * math.sin(year) - 0.006758 * math.cos(2 * year)
        + 0.000907 * math.sin(2 * year) - 0.002697 * math.cos(3 * year) + 0.00148 * math.sin(3 * year)
    )  # fmt: skip
    here = math.radians(latitude)
    angle = math.cos(math.radians(90.833)) / (math.cos(here) * math.cos(tilt)) - math.tan(here) * math.tan(tilt)
    if not -1 <= angle <= 1:
        return None, None
    half = math.degrees(math.acos(angle))
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    rise, set_ = (midnight + timedelta(minutes=720 - 4 * (longitude + side * half) - equation) for side in (1, -1))
    return rise, set_


__all__ = ["Day", "Moment", "Units", "by_the_hour", "days", "moment", "sun"]
