"""From the words somebody uses for a place to where it is.

Towns come from the list on this device, under the names people have for them in any language. Only what isn't in it,
an address, a landmark, a village, is asked for outside: at Photon, else at Nominatim, both on the data of OpenStreetMap.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from ciris_engine.logic.utils.localization import get_preferred_language
from ciris_engine.logic.utils.open_services import Answer, NotAnswered, ask
from ciris_engine.logic.utils.places import Place, at_coordinates, distance_km, find_towns, nearest_town

logger = logging.getLogger(__name__)

#: The languages Photon has names in; for others it gives those of the place itself.
_PHOTON_SPEAKS = frozenset({"de", "en", "fr"})
_TOWNS = frozenset({"city", "town", "municipality", "state", "country"})


class PlaceNotFound(Exception):
    """Nobody knows a place of that name, said for the person."""


def _coordinates(latitude: Any, longitude: Any) -> Optional[Place]:
    try:
        north, east = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (-90 <= north <= 90 and -180 <= east <= 180):
        raise PlaceNotFound(f"{latitude}, {longitude} is no point on the earth: north is -90 to 90, east -180 to 180.")
    return at_coordinates(north, east)


async def find_place(
    text: Any, latitude: Any = None, longitude: Any = None, near: Optional[Place] = None, around_here: bool = True
) -> List[Place]:
    """The place that is most likely meant, and after it others of that name.

    Without any words or coordinates it is ``near``, the person's own. ``around_here``: whoever asks the way to
    Starbucks means the next one; whoever asks for the weather at the Eiffel Tower means the one in Paris.

    Empty when nothing was named and nobody knows where the person is. Raises ``PlaceNotFound``, and ``NotAnswered``
    when the name isn't in our list and nobody could be asked.
    """
    named = " ".join(str(text or "").split())
    if not named:
        point = _coordinates(latitude, longitude) or near
        return [point] if point else []
    return await find_places(named, near, limit=4, around_here=around_here)


async def find_places(text: str, near: Optional[Place] = None, limit: int = 5, around_here: bool = True) -> List[Place]:
    """The places that can be meant, the likeliest first."""
    towns = find_towns(text, near, limit)
    if towns:
        return towns
    refusal: Optional[NotAnswered] = None
    for search in (_photon, _nominatim):
        try:
            found = await search(text, near if around_here else None, limit)
            if found:
                return found
        except NotAnswered as error:
            refusal = refusal or error
        except (KeyError, ValueError, TypeError, IndexError) as error:
            logger.warning("%s sent something that can't be read: %s", search.__name__, type(error).__name__)
    if refusal is not None:
        raise refusal
    raise PlaceNotFound(f"No place called '{text}' was found.")


def photon_language() -> str:
    language = get_preferred_language()
    return language if language in _PHOTON_SPEAKS else "default"


async def _photon(text: str, near: Optional[Place], limit: int) -> List[Place]:
    """What Photon finds: around here first, but for a town the one everybody means, wherever it is."""
    params: Dict[str, Any] = {"q": text, "limit": limit, "lang": photon_language()}
    everywhere = _of_photon(await ask("photon", "/api/", params))
    if near is None or not everywhere:
        return everywhere[:limit]
    where = {"lat": round(near.latitude, 1), "lon": round(near.longitude, 1)}
    around = _of_photon(await ask("photon", "/api/", {**params, **where}))
    best_known = everywhere[0]
    found = [best_known, *around] if best_known.kind in _TOWNS else [*around, best_known]
    return _each_once(found)[:limit]


def _of_photon(answer: Answer) -> List[Place]:
    features: List[Any] = answer.json_object()["features"]  # type: ignore[assignment]
    return _each_once([place_of_photon(feature) for feature in features])


def _each_once(places: List[Place]) -> List[Place]:
    """The map has many things twice, as a point and as an area, or a street in each of its pieces."""
    kept: List[Place] = []
    for place in places:
        if not any(place.full_name == other.full_name and distance_km(place, other) < 3 for other in kept):
            kept.append(place)
    return kept


def place_of_photon(feature: Dict[str, Any]) -> Place:
    """One find of Photon's, with a name somebody can go to: "REWE City, Litfaß-Platz 4, Berlin"."""
    told = feature["properties"]
    east, north = feature["geometry"]["coordinates"]
    street = " ".join(filter(None, (told.get("street"), told.get("housenumber"))))
    name = told.get("name") or street
    town = told.get("city") or told.get("county") or ""
    parts = [name, street if street != name else "", town if town != name else ""]
    code = str(told.get("countrycode") or "").upper()
    return Place(
        name=", ".join(filter(None, parts)) or "?",
        region=told.get("state") or "",
        country=told.get("country") or "",
        country_code=code,
        latitude=north,
        longitude=east,
        timezone=_zone_near(north, east),
        kind=_kind(told),
    )


def _kind(told: Dict[str, Any]) -> str:
    """What sort of thing it is: "restaurant"; and "building" where the map only says building=yes."""
    value = told.get("osm_value")
    if told.get("type") in _TOWNS:
        value = told["type"]
    return str((told.get("osm_key") if value in (None, "yes") else value) or "place").replace("_", " ")


async def _nominatim(text: str, near: Optional[Place], limit: int) -> List[Place]:
    params: Dict[str, Any] = {
        "q": text,
        "format": "jsonv2",
        "limit": limit,
        "addressdetails": 1,
        "accept-language": get_preferred_language(),
    }
    answer = await ask("nominatim", "/search", params)
    return [_place_of_nominatim(entry) for entry in _list(answer.body)]


def _list(body: bytes) -> List[Dict[str, Any]]:
    import json

    said = json.loads(body)
    return [entry for entry in said if isinstance(entry, dict)] if isinstance(said, list) else []


def _place_of_nominatim(entry: Dict[str, Any]) -> Place:
    address = entry.get("address") or {}
    north, east = float(entry["lat"]), float(entry["lon"])
    street = " ".join(filter(None, (address.get("road"), address.get("house_number"))))
    town = address.get("city") or address.get("town") or address.get("village") or ""
    name = entry.get("name") or street or str(entry.get("display_name", "")).split(",")[0]
    return Place(
        name=", ".join(filter(None, [name, street if street != name else "", town if town != name else ""])) or "?",
        region=address.get("state") or "",
        country=address.get("country") or "",
        country_code=str(address.get("country_code") or "").upper(),
        latitude=north,
        longitude=east,
        timezone=_zone_near(north, east),
        kind=str(entry.get("type") or "place").replace("_", " "),
    )


def _zone_near(latitude: float, longitude: float) -> str:
    town = nearest_town(latitude, longitude)
    return town.timezone if town else ""


async def what_is_at(latitude: float, longitude: float) -> Tuple[Place, List[str]]:
    """The address at a point and what is known there, or the nearest town when nobody can be asked."""
    point = Place(name="", latitude=latitude, longitude=longitude)
    where = {"lat": round(latitude, 5), "lon": round(longitude, 5)}
    try:
        answer = await ask("photon", "/reverse", {**where, "limit": 6, "radius": 0.2, "lang": photon_language()})
        features: List[Any] = answer.json_object()["features"]  # type: ignore[assignment]
    except (NotAnswered, KeyError, ValueError, TypeError) as error:
        logger.info("the address at a point: %s", type(error).__name__)
        features = []
    there = [place_of_photon(feature) for feature in features]
    if not there:
        return at_coordinates(latitude, longitude), []
    names = [str(feature["properties"]["name"]) for feature in features if feature["properties"].get("name")]
    first = min(features, key=lambda f: ("housenumber" not in f["properties"], distance_km(point, place_of_photon(f))))
    address = {**first, "properties": {k: v for k, v in first["properties"].items() if k != "name"}}
    has_street = bool(first["properties"].get("street"))
    named = place_of_photon(address if has_street else first)
    here = {"latitude": latitude, "longitude": longitude, "kind": "address" if has_street else named.kind}
    return named.model_copy(update=here), list(dict.fromkeys(names))


__all__ = ["PlaceNotFound", "find_place", "find_places", "photon_language", "place_of_photon", "what_is_at"]
