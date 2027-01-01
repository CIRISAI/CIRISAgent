"""Official warnings for a place, worldwide.

In the United States the National Weather Service answers for a point on the map. For everywhere else the World
Meteorological Organization collects what the national services of 150 countries put out, in one public list. That list
is fetched whole and searched here, so nobody is told whose place it is about.

Nothing here ever says "no warnings" when it could not look. And because not every service sends everything to the WMO,
"none in the list" is told with the name of the service that has the last word.
"""

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.localization import get_preferred_language
from ciris_engine.logic.utils.open_services import NotAnswered, ask, credit_of
from ciris_engine.logic.utils.places import Place, distance_km, find_towns, plain

logger = logging.getLogger(__name__)

#: How many single warnings are opened to see where exactly they hold.
_MOST_OPENED = 80
_AT_ONCE = 8
_CLOSE_KM = 30
_CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"

#: The WMO's list says "uk" where everybody else says "gb".
_THEIRS = {"GB": "uk"}


class OfficialWarning(BaseModel):
    """One warning, in the words of the service that gave it."""

    event: str
    severity: str = ""
    area: str = ""
    headline: str = ""
    starts: str = ""
    ends: str = ""
    text: str = ""
    what_to_do: str = ""


class Warnings(BaseModel):
    """What could be found out for a place."""

    looked: bool = Field(..., description="False: nobody could be asked, and nothing follows from that")
    here: List[OfficialWarning] = Field(default_factory=list)
    maybe_here: List[OfficialWarning] = Field(
        default_factory=list, description="They name the region or a district close by, and draw no borders"
    )
    elsewhere: List[str] = Field(default_factory=list, description="Others in force in the country, with their areas")
    elsewhere_count: int = 0
    not_placed: int = Field(0, description="In force in the country, and it isn't known whether here")
    asked: str = ""
    credit: str = ""
    national_service: str = ""
    why_not: str = ""
    old: bool = False


def _short(text: Optional[str], most: int = 400) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= most else text[: most - 1].rsplit(" ", 1)[0] + "…"


async def warnings_for(place: Place) -> Warnings:
    if place.country_code in ("US", "PR", "GU", "VI", "AS", "MP"):
        try:
            return await _of_the_us(place)
        except (NotAnswered, KeyError, ValueError) as error:
            logger.info("US warnings: %s; the WMO's list is searched", error)
    try:
        return await _of_the_wmo(place)
    except (NotAnswered, KeyError, ValueError, TypeError) as error:
        why = str(error) if isinstance(error, NotAnswered) else "the list of warnings could not be read"
        return Warnings(looked=False, why_not=why)


async def _of_the_us(place: Place) -> Warnings:
    where = f"{round(place.latitude, 2)},{round(place.longitude, 2)}"
    answer = await ask("nws", "/alerts/active", {"point": where}, accept="application/geo+json")
    features: List[Any] = answer.json_object()["features"]  # type: ignore[assignment]
    here = []
    for feature in features:
        told: Dict[str, Any] = feature["properties"]
        here.append(
            OfficialWarning(
                event=told.get("event") or "",
                severity=told.get("severity") or "",
                area=_short(told.get("areaDesc"), 200),
                headline=_short(told.get("headline"), 200),
                starts=told.get("onset") or told.get("effective") or "",
                ends=told.get("ends") or told.get("expires") or "",
                text=_short(told.get("description"), 700),
                what_to_do=_short(told.get("instruction")),
            )
        )
    return Warnings(
        looked=True,
        here=here,
        asked="the US National Weather Service",
        credit=credit_of("nws"),
        national_service="weather.gov",
        old=answer.old,
    )


# --- The WMO's list ---------------------------------------------------------------------------------------------------

_SEVERITY = {4: "Extreme", 3: "Severe", 2: "Moderate", 1: "Minor"}


def _their_time(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def _of_the_wmo(place: Place) -> Warnings:
    country = _THEIRS.get(place.country_code, place.country_code.lower())
    if not country:
        return Warnings(looked=False, why_not="the country of this place isn't known")
    services = await _services_of(country)
    if not services:
        return Warnings(
            looked=False, why_not=f"{place.country} sends no warnings to the World Meteorological Organization"
        )
    names, link = services
    answer = await ask("wmo_warnings", "/json/wmo_all.json", timeout=30)
    items: List[Any] = answer.json_object()["items"]  # type: ignore[assignment]
    now = datetime.now(timezone.utc)
    in_force = []
    for item in items:
        ends = _their_time(str(item.get("expires") or ""))
        if _file_of(item).startswith(country + "-") and (ends is None or ends > now):
            in_force.append(item)
    in_force.sort(key=lambda item: (-int(item.get("s") or 0), str(item.get("sent"))))
    found = await _sort_by_place(in_force, place)
    return Warnings(
        looked=True,
        here=found.here,
        maybe_here=found.maybe_here,
        elsewhere=_in_short(found.elsewhere),
        elsewhere_count=len(found.elsewhere),
        not_placed=found.not_placed,
        asked=f"the World Meteorological Organization's list, with the warnings of {names}",
        credit=credit_of("wmo_warnings"),
        national_service=link,
        old=answer.old,
    )


def _in_short(items: Sequence[Dict[str, Any]]) -> List[str]:
    """ "Wind warning: Trnava, Nitra and 12 more areas", each kind of warning once."""
    areas: Dict[str, List[str]] = {}
    for item in items:
        areas.setdefault(_short(str(item.get("event") or "Warning"), 60), []).append(str(item.get("areaDesc") or ""))
    told = []
    for event, where in list(areas.items())[:8]:
        named = [_short(area, 60) for area in dict.fromkeys(where) if area][:3]
        more = len(where) - len(named)
        rest = ""
        if more:
            rest = f"{more} {'more ' if named else ''}area{'s' if more > 1 else ''}"
        told.append(f"{event}: {' and '.join(filter(None, (', '.join(named), rest)))}")
    return told


def _file_of(item: Dict[str, Any]) -> str:
    return str(item.get("capURL") or item.get("url") or "")


async def _services_of(country: str) -> Optional[Tuple[str, str]]:
    """The services of a country that send their warnings to the WMO, and where to read more."""
    answer = await ask("wmo_warnings", "/json/sources.json", timeout=30)
    names, link = [], ""
    sources: List[Any] = answer.json_object()["sources"]  # type: ignore[assignment]
    for source in (entry["source"] for entry in sources):
        if str(source.get("sourceId", "")).startswith(country + "-"):
            said = source.get("byLanguage") or [{}]
            names.append(str(said[0].get("name") or source.get("authorityAbbrev") or "").split(": ", 1)[-1])
            link = link or str(source.get("metLink") or "")
    return (" and ".join(dict.fromkeys(names)), link) if names else None


class _Sorted(BaseModel):
    here: List[OfficialWarning] = Field(default_factory=list)
    maybe_here: List[OfficialWarning] = Field(default_factory=list)
    elsewhere: List[Dict[str, Any]] = Field(default_factory=list)
    not_placed: int = Field(0, description="They don't say where, or were too many to open")


async def _sort_by_place(items: Sequence[Dict[str, Any]], place: Place) -> _Sorted:
    """Which of a country's warnings hold for this place: by the areas drawn in them, and by the names of the areas.

    Some only name a district. The town it is called after is on our list, so one close by is told as such: the place
    may well lie in it.
    """
    gate = asyncio.Semaphore(_AT_ONCE)

    async def opened(item: Dict[str, Any]) -> Optional[ET.Element]:
        async with gate:
            try:
                answer = await ask("wmo_warnings", f"/v2/cap-alerts/{_file_of(item)}", accept="application/xml")
                return answer.xml()
            except (NotAnswered, ET.ParseError, ValueError):
                return None

    first = sorted(items, key=lambda item: (not _names(item, place.name), not _names(item, place.region)))[
        :_MOST_OPENED
    ]
    alerts = await asyncio.gather(*(opened(item) for item in first))
    found = _Sorted(not_placed=len(items) - len(first))
    for item, alert in zip(first, alerts):
        _sort_one(found, item, alert, place)
    return found


def _sort_one(found: _Sorted, item: Dict[str, Any], alert: Optional[ET.Element], place: Place) -> None:
    """One warning: here, maybe here, elsewhere, or nobody says where."""
    inside = _is_inside(alert, place) if alert is not None else None
    if inside or (inside is None and _names(item, place.name)):
        found.here.append(_told(item, alert))
    elif inside is None and (_names(item, place.region) or _is_close(str(item.get("areaDesc") or ""), place)):
        found.maybe_here.append(_told(item, alert))
    elif inside is False or item.get("areaDesc"):
        found.elsewhere.append(item)
    else:
        found.not_placed += 1


def _names(item: Dict[str, Any], name: str) -> bool:
    """Whether the name stands in the warning's list of areas."""
    return len(name) > 2 and bool(re.search(rf"\b{re.escape(plain(name))}\b", plain(str(item.get("areaDesc")))))


def _is_close(areas: str, place: Place) -> bool:
    """Whether one of the areas is called after a town close to the place."""
    for area in re.split(r"[;,]", areas)[:20]:
        towns = find_towns(f"{area}, {place.country_code}", limit=1) if area.strip() else []
        if towns and distance_km(towns[0], place) < _CLOSE_KM:
            return True
    return False


def _is_inside(alert: ET.Element, place: Place) -> Optional[bool]:
    """Whether the place lies in the areas that are drawn; None where none is."""
    drawn = False
    for area in alert.iter(f"{_CAP}area"):
        for holds in _shapes_hold(area, place):
            if holds:
                return True
            drawn = drawn or holds is False
    return False if drawn else None


def _shapes_hold(area: ET.Element, place: Place) -> Iterator[Optional[bool]]:
    """For each shape drawn in the area, the polygons first: whether the place lies in it. One at a time, as asked."""
    for shape in area.findall(f"{_CAP}polygon"):
        yield _in_drawn_polygon(shape.text or "", place)
    for shape in area.findall(f"{_CAP}circle"):
        yield _in_drawn_circle(shape.text or "", place)


def _in_drawn_polygon(drawn: str, place: Place) -> Optional[bool]:
    """Whether the place lies in this polygon; None where the text draws none."""
    points = [tuple(map(float, pair.split(","))) for pair in drawn.split() if pair.count(",") == 1]
    if len(points) <= 2:
        return None
    return _in_polygon(place.latitude, place.longitude, points)  # type: ignore[arg-type]


def _in_drawn_circle(drawn: str, place: Place) -> Optional[bool]:
    """Whether the place lies in this circle; None where the text draws none."""
    match = re.match(r"\s*([-\d.]+),([-\d.]+)\s+([\d.]+)", drawn)
    if not match or float(match.group(3)) <= 0:
        return None
    middle = Place(name="", latitude=float(match.group(1)), longitude=float(match.group(2)))
    return distance_km(middle, place) <= float(match.group(3))


def _in_polygon(latitude: float, longitude: float, points: Sequence[Tuple[float, float]]) -> bool:
    inside = False
    for (la, lo), (lb, lp) in zip(points, [*points[1:], points[0]]):
        if (lo > longitude) != (lp > longitude) and latitude < (lb - la) * (longitude - lo) / (lp - lo) + la:
            inside = not inside
    return inside


def _speaks(info: ET.Element) -> int:
    """The person's language first, then English, then whatever there is."""
    language = (info.findtext(f"{_CAP}language") or "").lower()[:2]
    return [get_preferred_language()[:2], "en", language].index(language)


def _listed(item: Dict[str, Any]) -> OfficialWarning:
    """What the list itself says of a warning, for where its own file says nothing or was not opened."""
    return OfficialWarning(
        event=str(item.get("event") or ""),
        severity=_SEVERITY.get(int(item.get("s") or 0), ""),
        area=_short(str(item.get("areaDesc") or ""), 200),
        headline=_short(str(item.get("headline") or ""), 200),
        starts=f"{item.get('effective') or ''} UTC",
        ends=f"{item['expires']} UTC" if item.get("expires") else "",
    )


def _told(item: Dict[str, Any], alert: Optional[ET.Element]) -> OfficialWarning:
    told = alert.findall(f"{_CAP}info") if alert is not None else []
    info = min(told, key=_speaks, default=None)
    listed = _listed(item)
    if info is None:
        return listed

    def said(tag: str) -> str:
        return info.findtext(f"{_CAP}{tag}") or ""

    return OfficialWarning(
        event=said("event") or listed.event,
        severity=said("severity") or listed.severity,
        area=listed.area,
        headline=_short(said("headline") or str(item.get("headline") or ""), 200),
        starts=said("onset") or said("effective") or listed.starts,
        ends=said("expires") or listed.ends,
        text=_short(said("description"), 700),
        what_to_do=_short(said("instruction")),
    )


__all__ = ["OfficialWarning", "Warnings", "warnings_for"]
