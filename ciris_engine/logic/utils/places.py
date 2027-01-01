"""Towns of the world, looked up on this device, and how people there count.

``data/geo/cities.dat`` ships with CIRIS: 34,000 towns with their region, country, coordinates and time zone, and the names
people have for them in every language and script: Munich, München, Monaco di Baviera, Мюнхен, ミュンヘン. Whoever asks for the
weather in Chicago needs nobody on the internet to know where that is, and nobody learns that they asked.
"""

import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.location_utils import get_user_location
from ciris_engine.logic.utils.place_names import as_compared, plain, with_such_words

logger = logging.getLogger(__name__)

#: A SQLite file. Not named ``.db``: what is staged for the phones and for the file check leaves out every ``.db``
#: (databases a running agent writes), and so the list was missing from the Android app up to 3.1.5.
GEO_DB_PATH = Path(__file__).parent.parent.parent / "data" / "geo" / "cities.dat"

#: Where people speak of degrees Fahrenheit, and where of miles.
_FAHRENHEIT = frozenset({"US", "LR", "MM", "BS", "BZ", "KY", "PW", "FM", "MH", "PR", "GU", "VI", "AS", "MP"})
_MILES = _FAHRENHEIT - {"MM", "BZ"} | {"GB", "IM", "JE", "GG"}

_SELECT = """
    SELECT c.id, c.name, c.country_code, c.latitude, c.longitude, c.population, c.timezone,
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


#: Only the towns that have words beginning like those asked for are looked at: the list's index.
_WITH_SUCH_WORDS = "n.city IN (SELECT rowid FROM begins WHERE begins MATCH :words) AND"
#: A SQLite that was built without that kind of index reads every town, which takes a hundred times as long.
_index_is_read = True


def open_towns() -> sqlite3.Connection:
    """The list, to read. It is one of the files an install is checked by, so nothing may ever write into it."""
    connection = sqlite3.connect(f"{GEO_DB_PATH.as_uri()}?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def towns_are_here() -> bool:
    """Whether this install has the list at all. Without it every search finds nothing, which must not be told to
    anybody as "no town of that name"."""
    if not GEO_DB_PATH.exists():
        return False
    try:
        connection = open_towns()
        try:
            connection.execute("SELECT 1 FROM cities LIMIT 1").fetchone()
        finally:
            connection.close()
    except sqlite3.Error as error:
        logger.warning("The list of towns cannot be read: %s", error)
        return False
    return True


def _rows(sql: str, values: Union[List[float], Dict[str, Union[str, int]]]) -> List[sqlite3.Row]:
    """What the list says. ``{indexed}`` in ``sql`` is where the index narrows the towns down."""
    global _index_is_read
    if not GEO_DB_PATH.exists():
        return []
    connection = open_towns()
    try:
        if _index_is_read and "{indexed}" in sql:
            try:
                return connection.execute(sql.format(indexed=_WITH_SUCH_WORDS), values).fetchall()
            except sqlite3.OperationalError as error:
                logger.warning("The towns are read without their index: %s", error)
                # Not asked for again where this SQLite has no such index at all; else only this once.
                _index_is_read = "no such" not in str(error)
        return connection.execute(sql.format(indexed=""), values).fetchall()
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


class Found(NamedTuple):
    """A town somebody may mean by what they typed."""

    town: Place
    #: The name it was found under where that isn't its own, as people write it: "München" for Munich.
    under: str


#: The names of every town: ``own`` and ``others`` as they are compared, a line each with a space before every word;
#: ``said`` the others as people write them, line for line, with a tab between two spellings of one.
_NAMES = "names"
#: The same with no spaces in them, for خرم آباد that somebody writes خرم‌آباد, and ድሬዳዋ written ድሬ ዳዋ.
_NAMES_IN_ONE = "(SELECT city, said, replace(own, ' ', '') AS own, replace(others, ' ', '') AS others FROM names)"

#: How many times as big a town counts whose whole name was typed: nobody can narrow it down by typing on. Then one of
#: its names begins like this, then a later word of its name does: "York" is not what New York is looked for under. A
#: name in another language counts for less, or Shanghai (Šangaj) stood before San Antonio for everybody who types "San".
_WHOLE_NAME, _WHOLE_OTHER_NAME, _NAME_BEGINS, _A_WORD, _OTHER_NAME_BEGINS, _A_WORD_OF_ANOTHER = 100, 30, 3, 1, 0.1, 0.02
#: And how many times one that is spelled as it was typed, where the accents say which is meant: "Köl" is Köln and not
#: Kolkata, "Łód" Łódź and not Lod.
_AS_TYPED = 10
#: The towns looked at for that, beyond those asked for.
_SOME_MORE = 20
_TYPED = f"""
    SELECT found.*, n.own, n.others, n.said, (found.population + 1) * CASE
        WHEN instr(n.own, :whole) THEN {_WHOLE_NAME} WHEN instr(n.others, :whole) THEN {_WHOLE_OTHER_NAME}
        WHEN instr(n.own, :name) THEN {_NAME_BEGINS} WHEN instr(n.own, :word) THEN {_A_WORD}
        WHEN instr(n.others, :name) THEN {_OTHER_NAME_BEGINS} ELSE {_A_WORD_OF_ANOTHER}
    END AS counts
    FROM ({_SELECT}) found JOIN {{names}} n ON n.city = found.id
    WHERE {{{{indexed}}}} (instr(n.own, :word) OR instr(n.others, :word)) AND :country IN ('', found.country_code)
    ORDER BY counts DESC, found.id
    LIMIT :limit
"""


def _asked(wanted: str, between: str = " ") -> Dict[str, Union[str, int]]:
    """A compared name as the list is asked for it: as a whole name, as the beginning of one, as a word in one."""
    wanted = wanted if between else wanted.replace(" ", "")
    return {"whole": f"\n{between}{wanted}\n", "name": f"\n{between}{wanted}", "word": f"{between or chr(10)}{wanted}"}


def towns_typed(text: str, country: str = "", limit: int = 10) -> List[Found]:
    """The towns somebody can mean who is still typing: a word of one of their names begins like this.

    In any language and script, and however it is spelled: "munch", "MÜNCH" and "Мюнх" are Munich. What stands after a
    comma is where the town is, "Paris, Tex", if there is one there."""
    typed, *rest = [re.sub(r"\(.*", "", part).strip() for part in text.split(",")]
    wanted = as_compared(typed)
    if not wanted:
        return []
    there = [plain(part) for part in rest if part]
    accents_say = as_compared(typed, exactly=True) != wanted
    looked_at = limit + _SOME_MORE if accents_say else limit
    more: Dict[str, Union[str, int]] = {"country": country.upper(), "limit": -1 if there else looked_at}
    rows = _rows(_TYPED.format(names=_NAMES), {**_asked(wanted), **more, "words": with_such_words(wanted)})
    if not rows:
        rows = _rows(_TYPED.format(names=_NAMES_IN_ONE).format(indexed=""), {**_asked(wanted, between=""), **more})
    found = [(_place(row), row) for row in rows]
    narrowed = [one for one in found if all(_begins_in(one[0], part) for part in there)]
    spelled = [
        (town, row["counts"], *_under(typed, row["name"], row["own"], row["others"], row["said"]))
        for town, row in (narrowed or found)[:looked_at]
    ]
    if accents_say:
        spelled.sort(key=lambda one: -one[1] * (_AS_TYPED if one[3] else 1))
    return [Found(town, under) for town, _, under, _ in spelled[:limit]]


def _under(typed: str, its_name: str, own: str, others_compared: str, said: str) -> Tuple[str, bool]:
    """The name the town was found under as people write it, or nothing where it is its own; and whether that is spelled
    as it was typed, accents and all. Given the town's name and its three columns of the list of names."""
    wanted, exact = as_compared(typed), as_compared(typed, exactly=True)

    def fits(name: str, wanted: str = wanted) -> bool:
        return f" {wanted}" in f" {name}" or name.replace(" ", "").startswith(wanted.replace(" ", ""))

    def lines(names: str) -> List[str]:
        return [line.lstrip(" ") for line in names.split("\n")[1:-1]]

    def as_typed(spelling: str) -> bool:
        return fits(as_compared(spelling, exactly=True), exact)

    others = [(one, spelled.split("\t")) for one, spelled in zip(lines(others_compared), said.split("\n"))]
    # The whole name before one that begins so, before one with such a word in it; of those the shortest.
    others = sorted(
        (one for one in others if fits(one[0])),
        key=lambda n: (n[0] not in (wanted, wanted.replace(" ", "")), not fits(n[0][: len(wanted)]), len(n[1][0])),
    )
    its_own = any(fits(one) for one in lines(own))
    if exact != wanted:  # the accents say which spelling is meant
        if as_typed(its_name):
            return "", True
        for _, spellings in others:
            for spelling in spellings:
                if as_typed(spelling):
                    return spelling, True
    if its_own or not others:
        return "", exact == wanted
    # Of two spellings the one that goes furthest with what was typed.
    letters = typed.casefold()
    return max(others[0][1], key=lambda s: len(os.path.commonprefix([s.casefold(), letters]))), exact == wanted


def _begins_in(place: Place, wanted: str) -> bool:
    return _is_in(place, wanted) or any(plain(name).startswith(wanted) for name in (place.region, place.country))


#: What a town counts that has the name in another language, against one that is called so.
_ANOTHER_NAME = 0.2
_CALLED = f"""
    SELECT found.*, instr(n.own, :name) AS own FROM ({_SELECT}) found JOIN {{names}} n ON n.city = found.id
    WHERE {{{{indexed}}}} (instr(n.own, :name) OR instr(n.others, :name))
"""


def _called(wanted: str) -> List[sqlite3.Row]:
    """The towns of that name, else those whose name begins with these words, else those that write it in one."""
    words = {"words": with_such_words(wanted)}
    return (
        _rows(_CALLED.format(names=_NAMES), {"name": f"\n {wanted}\n", **words})
        or _rows(_CALLED.format(names=_NAMES), {"name": f"\n {wanted} ", **words})
        or _rows(
            _CALLED.format(names=_NAMES_IN_ONE).format(indexed=""), {"name": "\n" + wanted.replace(" ", "") + "\n"}
        )
    )


def find_towns(text: str, near: Optional[Place] = None, limit: int = 5) -> List[Place]:
    """The towns somebody can mean by "Springfield", "Springfield, Illinois", "Frankfurt" or "Мюнхен", the likeliest first.

    Towns of that very name, in whatever language, else those whose name begins with these words: Frankfurt am Main, New
    York City. A part of a word ("Lond") is no answer to "how is the weather there".
    """
    name, *rest = [part.strip() for part in text.split(",")]
    wanted = as_compared(name)
    if not wanted:
        return []
    found = [(_place(row), 1.0 if row["own"] else _ANOTHER_NAME) for row in _called(wanted)]
    for part in filter(None, rest):
        found = [(place, counts) for place, counts in found if _is_in(place, plain(part))]

    def likely(entry: Tuple[Place, float]) -> float:
        place, counts = entry
        if near is None or any(rest):
            return (place.population + 1) * counts
        # A small namesake next door counts for more than one far away, a big city for more than that.
        return (place.population + 1) * counts / math.pow(50.0 + distance_km(near, place), 0.7)

    return [place for place, _ in sorted(found, key=likely, reverse=True)][:limit]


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
    "at_coordinates",
    "compass",
    "direction",
    "distance_km",
    "far",
    "find_towns",
    "Found",
    "GEO_DB_PATH",
    "home",
    "nearest_town",
    "open_towns",
    "Place",
    "plain",
    "says_fahrenheit",
    "says_miles",
    "towns_are_here",
    "towns_typed",
]
