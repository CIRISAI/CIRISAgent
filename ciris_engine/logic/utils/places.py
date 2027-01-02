"""Towns of the world, looked up on this device, and how people there count.

``data/geo/cities.dat`` ships with CIRIS: 34,000 towns with their region, country, coordinates and time zone, and the names
people have for them in every language and script: Munich, München, Monaco di Baviera, Мюнхен, ミュンヘン. Whoever asks for the
weather in Chicago needs nobody on the internet to know where that is, and nobody learns that they asked.
"""

import logging
import math
import os
import re
from functools import lru_cache
from heapq import heappush, heappushpop
from pathlib import Path
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from ciris_engine.logic.utils.location_utils import get_user_location
from ciris_engine.logic.utils.place_names import as_compared, plain
from ciris_engine.logic.utils.town_list import BETWEEN_SPELLINGS, Country, Names, Town, TownList

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: See ``town_list.py`` for what is in it. Not named ``.db``: what is staged for the phones and for the file check leaves
#: out every ``.db``, and so the list was missing from the Android app up to 3.1.5.
TOWNS_PATH = Path(__file__).parent.parent.parent / "data" / "geo" / "cities.dat"

#: Where people speak of degrees Fahrenheit, and where of miles.
_FAHRENHEIT = frozenset({"US", "LR", "MM", "BS", "BZ", "KY", "PW", "FM", "MH", "PR", "GU", "VI", "AS", "MP"})
_MILES = _FAHRENHEIT - {"MM", "BZ"} | {"GB", "IM", "JE", "GG"}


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


def _asked(question: Callable[[TownList], List[T]]) -> List[T]:
    """What the list answers, or nothing where this install has none that can be read."""
    try:
        with TownList(TOWNS_PATH) as towns:
            return question(towns)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        logger.warning("The towns could not be read: %s", error)
        return []


def towns_are_here() -> bool:
    """Whether this install has the list at all. Without it every search finds nothing, which must not be told to
    anybody as "no town of that name"."""
    return bool(_asked(lambda towns: [towns]))


def countries() -> List[Country]:
    """Every country, by its name."""
    return _asked(lambda towns: sorted(towns.countries().values(), key=lambda country: country.name))


def _named(towns: TownList, region: str) -> Dict[str, str]:
    """What a region ("DE.02") and its country are called."""
    code = region.partition(".")[0]
    country = towns.countries().get(code)
    return {
        "region": towns.regions().get(region, ""),
        "country": country.name if country else code,
        "country_code": code,
    }


def _place(towns: TownList, where: int) -> Place:
    town = towns.town(where)
    return Place(
        name=town.name,
        **_named(towns, town.region or town.country),
        latitude=town.latitude,
        longitude=town.longitude,
        timezone=town.timezone,
        population=town.population,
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


#: How many times as big a town counts whose whole name was typed: nobody can narrow it down by typing on. Then one of
#: its names begins like this, then a later word of its name does: "York" is not what New York is looked for under. A
#: name in another language counts for less, or Shanghai (Šangaj) stood before San Antonio for everybody who types "San".
_WHOLE_NAME, _WHOLE_OTHER_NAME, _NAME_BEGINS, _A_WORD, _OTHER_NAME_BEGINS, _A_WORD_OF_ANOTHER = 100, 30, 3, 1, 0.1, 0.02
#: And how many times one that is spelled as it was typed, where the accents say which is meant: "Köl" is Köln and not
#: Kolkata, "Łód" Łódź and not Lod.
_AS_TYPED = 10
#: The towns looked at for that, beyond those asked for.
_SOME_MORE = 20


def _counts(town: Names, whole: str, name: str, word: str) -> float:
    """How a town's names begin like what was typed, in the order of what that counts."""
    for asked, names, counts in (
        (whole, town.own, _WHOLE_NAME),
        (whole, town.others, _WHOLE_OTHER_NAME),
        (name, town.own, _NAME_BEGINS),
        (word, town.own, _A_WORD),
        (name, town.others, _OTHER_NAME_BEGINS),
    ):
        if asked in names:
            return counts * (town.population + 1)
    return _A_WORD_OF_ANOTHER * (town.population + 1)


def _likeliest(
    found: Iterable[Names], asked: Tuple[str, str, str], there: Callable[[str], bool], most: int
) -> List[Tuple[float, Names]]:
    """The towns that count most, and what each does: no more than so many, and only from where they may be."""
    counted: List[Tuple[float, Names]] = []
    best: List[float] = []
    for town in found:
        if len(best) == most and (town.population + 1) * _WHOLE_NAME < best[0]:
            break  # the biggest come first, so none of the others can count as much
        if not there(town.region):
            continue
        counts = _counts(town, *asked)
        counted.append((counts, town))
        if len(best) < most:
            heappush(best, counts)
        else:
            heappushpop(best, counts)
    counted.sort(key=lambda one: (-one[0], one[1].where))
    return counted[:most]


def towns_typed(text: str, country: str = "", limit: int = 10) -> List[Found]:
    """The towns somebody can mean who is still typing: a word of one of their names begins like this.

    In any language and script, and however it is spelled: "munch", "MÜNCH" and "Мюнх" are Munich. What stands after a
    comma is where the town is, "Paris, Tex", if there is one there."""
    typed, *rest = [re.sub(r"\(.*", "", part).strip() for part in text.split(",")]
    wanted = as_compared(typed)
    if not wanted:
        return []
    parts = [plain(part) for part in rest if part]
    accents_say = as_compared(typed, exactly=True) != wanted
    most, begins = limit + _SOME_MORE if accents_say else limit, f"|{wanted.replace(' ', '')}"

    def search(towns: TownList) -> List[Found]:
        @lru_cache(None)
        def there(region: str) -> bool:
            named = Place(name="", latitude=0, longitude=0, **_named(towns, region))
            return country.upper() in ("", named.country_code) and all(_begins_in(named, part) for part in parts)

        def anywhere(region: str) -> bool:
            return country.upper() in ("", region[:2])

        # A town of that name there, else one somewhere else; and only then one that writes its name in one word.
        found: List[Tuple[float, Names]] = []
        for in_one, asked in (
            (False, (f"| {wanted}|", f"| {wanted}", f" {wanted}")),
            (True, (f"{begins}|", begins, begins)),
        ):
            for where in (there, anywhere) if parts else (anywhere,):
                found = found or _likeliest(towns.named(asked[-1], in_one), asked, where, most)
        spelled = [
            (_place(towns, names.where), counts, *_under(typed, names, towns.town(names.where)))
            for counts, names in found
        ]
        if accents_say:
            spelled.sort(key=lambda one: -one[1] * (_AS_TYPED if one[3] else 1))
        return [Found(town, under) for town, _, under, _ in spelled[:limit]]

    return _asked(search)


def _under(typed: str, names: Names, town: Town) -> Tuple[str, bool]:
    """The name the town was found under as people write it, or nothing where it is its own; and whether that is spelled
    as it was typed, accents and all."""
    wanted, exact = as_compared(typed), as_compared(typed, exactly=True)

    def fits(name: str, wanted: str = wanted) -> bool:
        return f" {wanted}" in f" {name}" or name.replace(" ", "").startswith(wanted.replace(" ", ""))

    def each(compared: str) -> List[str]:
        return [name.lstrip(" ") for name in compared.split("|")[1:-1]]

    def as_typed(spelling: str) -> bool:
        return fits(as_compared(spelling, exactly=True), exact)

    others = [(one, spelled.split(BETWEEN_SPELLINGS)) for one, spelled in zip(each(names.others), town.said.split("|"))]
    # The whole name before one that begins so, before one with such a word in it; of those the shortest.
    others = sorted(
        (one for one in others if fits(one[0])),
        key=lambda n: (n[0] not in (wanted, wanted.replace(" ", "")), not fits(n[0][: len(wanted)]), len(n[1][0])),
    )
    its_own = any(fits(one) for one in each(names.own))
    if exact != wanted:  # the accents say which spelling is meant
        if as_typed(town.name):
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


def _called(towns: TownList, wanted: str) -> List[Tuple[Place, float]]:
    """The towns of that name, else those whose name begins with these words, else those that write it in one; and what
    each counts against one that is called so itself."""
    for in_one, name in ((False, f"| {wanted}|"), (False, f"| {wanted} "), (True, f"|{wanted.replace(' ', '')}|")):
        found = [
            (_place(towns, one.where), 1.0 if name in one.own else _ANOTHER_NAME) for one in towns.named(name, in_one)
        ]
        if found:
            return found
    return []


def find_towns(text: str, near: Optional[Place] = None, limit: int = 5) -> List[Place]:
    """The towns somebody can mean by "Springfield", "Springfield, Illinois", "Frankfurt" or "Мюнхен", the likeliest first.

    Towns of that very name, in whatever language, else those whose name begins with these words: Frankfurt am Main, New
    York City. A part of a word ("Lond") is no answer to "how is the weather there".
    """
    name, *rest = [part.strip() for part in text.split(",")]
    wanted = as_compared(name)
    if not wanted:
        return []
    found = _asked(lambda towns: _called(towns, wanted))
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
    here = Place(name="here", latitude=latitude, longitude=longitude)

    def away(town: Tuple[float, float, int]) -> float:
        return distance_km(here, Place(name="", latitude=town[0], longitude=town[1]))

    def search(towns: TownList) -> List[Place]:
        for reach in (0.5, 2.0, 8.0):
            east = reach / max(math.cos(math.radians(latitude)), 0.05)
            around = towns.within(latitude - reach, latitude + reach, longitude - east, longitude + east)
            if around:
                return [_place(towns, min(around, key=away)[2])]
        return []

    return next(iter(_asked(search)), None)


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
    "countries",
    "direction",
    "distance_km",
    "far",
    "find_towns",
    "Found",
    "home",
    "nearest_town",
    "Place",
    "plain",
    "says_fahrenheit",
    "says_miles",
    "TOWNS_PATH",
    "towns_are_here",
    "towns_typed",
]
