"""Towns of the world, looked up on this device, and how people there count.

``data/geo/cities.db`` ships with CIRIS: 33,000 towns with their region, country, coordinates and time zone. Whoever asks
for the weather in Chicago needs nobody on the internet to know where that is, and nobody learns that they asked.
"""

import logging
import math
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.location_utils import get_user_location

logger = logging.getLogger(__name__)

GEO_DB_PATH = Path(__file__).parent.parent.parent / "data" / "geo" / "cities.db"

#: Where people speak of degrees Fahrenheit, and where of miles.
_FAHRENHEIT = frozenset({"US", "LR", "MM", "BS", "BZ", "KY", "PW", "FM", "MH", "PR", "GU", "VI", "AS", "MP"})
_MILES = _FAHRENHEIT - {"MM", "BZ"} | {"GB", "IM", "JE", "GG"}

_SELECT = """
    SELECT c.name, c.ascii_name, c.country_code, c.latitude, c.longitude, c.population, c.timezone,
           co.name AS country_name, a.name AS region_name
    FROM cities c
    LEFT JOIN countries co ON c.country_code = co.code
    LEFT JOIN admin1 a ON c.admin1_code = a.code
"""


class Place(BaseModel):
    """Somewhere on earth, with a name somebody would say."""

    name: str = Field(..., description="Its own name")
    region: str = Field("", description="State, province")
    country: str = Field("", description="Country")
    country_code: str = Field("", description="ISO 3166-1, two letters")
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    timezone: str = Field("", description="IANA name")
    population: int = Field(0)
    kind: str = Field("town", description="What it is: town, street, shop, ...")

    @property
    def full_name(self) -> str:
        parts: List[str] = []
        for part in (self.name, self.region, self.country):
            if part and part not in parts:
                parts.append(part)
        return ", ".join(parts)

    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return ZoneInfo("UTC")


def plain(text: str) -> str:
    """Without accents and capitals: Zürich, ZURICH and zurich are one."""
    apart = unicodedata.normalize("NFKD", text)
    return "".join(c for c in apart if not unicodedata.combining(c)).casefold().strip()


def _rows(sql: str, values: List[object]) -> List[sqlite3.Row]:
    if not GEO_DB_PATH.exists():
        return []
    connection = sqlite3.connect(f"{GEO_DB_PATH.as_uri()}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        return connection.execute(sql, values).fetchall()
    except sqlite3.Error as error:
        logger.warning("The towns could not be read: %s", error)
        return []
    finally:
        connection.close()


def _place(row: sqlite3.Row) -> Place:
    town = dict(row)  # by the columns' names
    return Place(
        name=town["name"],
        region=town["region_name"] or "",
        country=town["country_name"] or town["country_code"],
        country_code=town["country_code"],
        latitude=town["latitude"],
        longitude=town["longitude"],
        timezone=town["timezone"] or "",
        population=town["population"],
    )


#: What people call a country, beside its name and its two letters.
_ALSO_CALLED = {"uk": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "usa": "US", "america": "US", "uae": "AE"}


def _is_in(place: Place, wanted: str) -> bool:
    names = (plain(place.region), plain(place.country), place.country_code.casefold())
    return wanted in names or _ALSO_CALLED.get(wanted.replace(".", "")) == place.country_code


def find_towns(text: str, near: Optional[Place] = None, limit: int = 5) -> List[Place]:
    """The towns somebody can mean by "Springfield", "Springfield, Illinois" or "Frankfurt", the likeliest first.

    Towns of that very name, else those whose name begins with these words: Frankfurt am Main, New York City. A part of
    a word ("Lond") is no answer to "how is the weather there".
    """
    name, *rest = [part.strip() for part in text.split(",")]
    words = [word for word in re.split(r"[^\w]+", name) if word]
    if not words:
        return []
    rows = _rows(
        _SELECT + " WHERE c.id IN (SELECT rowid FROM cities_fts WHERE cities_fts MATCH ?) ORDER BY c.population DESC",
        [" ".join(f'"{word}"' for word in words)],
    )
    wanted = plain(name)
    names = [(plain(row["name"]), plain(row["ascii_name"]), row) for row in rows]
    found = [_place(row) for a, b, row in names if wanted in (a, b)]
    if not found:
        found = [_place(row) for a, b, row in names if a.startswith(wanted + " ") or b.startswith(wanted + " ")]
    for part in filter(None, rest):
        found = [place for place in found if _is_in(place, plain(part))]
    if near is not None and not any(rest):
        # A small namesake next door counts for more than one far away, a big city for more than that.
        found.sort(key=lambda p: -(p.population + 1) / (50.0 + distance_km(near, p)) ** 0.7)
    return found[:limit]


def nearest_town(latitude: float, longitude: float) -> Optional[Place]:
    """The town these coordinates belong to, for its name, country and time zone."""
    for reach in (0.5, 2.0, 8.0):
        east = reach / max(math.cos(math.radians(latitude)), 0.05)
        rows = _rows(
            _SELECT + " WHERE c.latitude BETWEEN ? AND ? AND c.longitude BETWEEN ? AND ?",
            [latitude - reach, latitude + reach, longitude - east, longitude + east],
        )
        if rows:
            here = Place(name="here", latitude=latitude, longitude=longitude)
            return min((_place(row) for row in rows), key=lambda p: distance_km(here, p))
    return None


def at_coordinates(latitude: float, longitude: float, name: str = "") -> Place:
    """Coordinates as a place: named after the nearest town, and with its country and time zone."""
    town = nearest_town(latitude, longitude)
    if town is None:
        return Place(
            name=name or f"{latitude:.2f}, {longitude:.2f}", latitude=latitude, longitude=longitude, kind="point"
        )
    if not name:
        away = distance_km(town, Place(name="", latitude=latitude, longitude=longitude))
        name = town.name if away < 15 else f"{round(away)} km from {town.name}"
    return town.model_copy(
        update={"name": name, "latitude": latitude, "longitude": longitude, "population": 0, "kind": "point"}
    )


def home() -> Optional[Place]:
    """Where the person said they are, or None."""
    said = get_user_location()
    if said.latitude is None or said.longitude is None:
        towns = find_towns(", ".join(p for p in (said.city, said.region) if p)) if said.city else []
        if said.city and not towns:
            towns = find_towns(said.city)
        if not towns:
            return None
        return towns[0]
    place = at_coordinates(said.latitude, said.longitude, said.city or "")
    changed = {
        "region": said.region or place.region,
        "country": said.country or place.country,
        "timezone": said.timezone or place.timezone,
    }
    return place.model_copy(update=changed)


def distance_km(a: Place, b: Place) -> float:
    """In a straight line over the earth."""
    la, lb = math.radians(a.latitude), math.radians(b.latitude)
    half = math.sin((lb - la) / 2) ** 2
    half += math.cos(la) * math.cos(lb) * math.sin(math.radians(b.longitude - a.longitude) / 2) ** 2
    return 12742.0 * math.asin(min(1.0, math.sqrt(half)))


def direction(a: Place, b: Place) -> str:
    """Where ``b`` lies from ``a``: "north-east"."""
    la, lb, d = math.radians(a.latitude), math.radians(b.latitude), math.radians(b.longitude - a.longitude)
    bearing = math.degrees(
        math.atan2(math.sin(d) * math.cos(lb), math.cos(la) * math.sin(lb) - math.sin(la) * math.cos(lb) * math.cos(d))
    )
    return compass(bearing)


def compass(degrees: float) -> str:
    names = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")
    return names[round((degrees % 360) / 45) % 8]


def says_fahrenheit(place: Optional[Place]) -> bool:
    return place is not None and place.country_code in _FAHRENHEIT


def says_miles(place: Optional[Place]) -> bool:
    return place is not None and place.country_code in _MILES


def far(km: float, miles: bool) -> str:
    """A distance as somebody there would say it: "350 m", "4.2 km", "27 miles"."""
    if miles:
        distance = km / 1.609344
        if distance < 0.2:
            return f"{round(distance * 5280, -1):.0f} feet"
        return f"{distance:.1f} miles" if distance < 10 else f"{distance:.0f} miles"
    if km < 1:
        return f"{round(km * 1000, -1):.0f} m"
    return f"{km:.1f} km" if km < 10 else f"{km:.0f} km"


__all__ = [
    "GEO_DB_PATH",
    "Place",
    "at_coordinates",
    "compass",
    "direction",
    "distance_km",
    "far",
    "find_towns",
    "home",
    "nearest_town",
    "plain",
    "says_fahrenheit",
    "says_miles",
]
