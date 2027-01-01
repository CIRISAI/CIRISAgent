"""An address or a landmark is asked for outside only when our own list doesn't have it."""

from typing import Any, Dict

import pytest

from ciris_engine.logic.utils.open_services import NotAnswered
from ciris_engine.logic.utils.place_search import PlaceNotFound, find_place, find_places, what_is_at
from ciris_engine.logic.utils.places import find_towns
from tests.fixtures.open_services import OpenAnswers

PHOTON = "https://photon.komoot.io"
NOMINATIM = "https://nominatim.openstreetmap.org"


def found(name: str, lat: float, lon: float, value: str, type_: str = "house", **more: str) -> Dict[str, Any]:
    """As Photon answers."""
    told = {"name": name, "osm_value": value, "osm_key": "tourism", "type": type_, "countrycode": "DE"}
    return {"properties": {**told, **more}, "geometry": {"type": "Point", "coordinates": [lon, lat]}}


async def test_a_town_of_our_list_is_asked_for_nowhere(open_answers: OpenAnswers) -> None:
    assert (await find_place("Nairobi"))[0].country_code == "KE"
    assert len(await find_place("Springfield")) == 4
    assert not open_answers.asked


async def test_nothing_named_is_where_the_person_lives(open_answers: OpenAnswers) -> None:
    lives = find_towns("Berlin")[0]
    assert await find_place("", near=lives) == [lives]
    assert await find_place(None) == []
    assert (await find_place(None, "48.14", 11.58, near=lives))[0].name == "Munich"


async def test_no_point_on_the_earth(open_answers: OpenAnswers) -> None:
    with pytest.raises(PlaceNotFound, match="no point on the earth"):
        await find_place(None, 91, 0)


async def test_a_landmark(open_answers: OpenAnswers) -> None:
    cathedral = found("Cologne Cathedral", 50.94, 6.96, "place_of_worship", city="Cologne", country="Germany")
    open_answers.give(PHOTON, {"features": [cathedral, cathedral]})
    places = await find_places("Kölner Dom")
    assert [p.full_name for p in places] == ["Cologne Cathedral, Cologne, Germany"]  # the map has it twice
    assert places[0].kind == "place of worship"
    assert places[0].timezone == "Europe/Berlin"


async def test_a_town_under_its_name_in_another_language_is_asked_for_nowhere(open_answers: OpenAnswers) -> None:
    assert [p.full_name for p in await find_places("München", find_towns("Berlin")[0])] == ["Munich, Bavaria, Germany"]
    assert (await find_place("Москва"))[0].country_code == "RU"
    assert (await find_place("東京"))[0].timezone == "Asia/Tokyo"
    assert not open_answers.asked


async def test_a_village_the_list_does_not_have_comes_before_a_hamlet_around_here(open_answers: OpenAnswers) -> None:
    village = found("Hallstatt", 47.56, 13.65, "village", "city", state="Upper Austria", country="Austria")
    hamlet = found("Hallstatt", 51.61, 13.31, "hamlet", "locality", country="Germany")
    open_answers.give(PHOTON, {"features": [village, hamlet]})
    open_answers.give(f"{PHOTON}/api/?q=Hallstatt&limit=5&lang=en&lat", {"features": [hamlet]})
    places = await find_places("Hallstatt", find_towns("Berlin")[0])
    assert [p.region for p in places] == ["Upper Austria", ""]
    assert places[0].kind == "city"


async def test_a_shop_around_here_comes_before_one_far_away(open_answers: OpenAnswers) -> None:
    far_away = found("Starbucks", 44.87, -91.93, "cafe", city="Menomonie", country="United States", countrycode="US")
    here = found("Starbucks", 52.51, 13.38, "cafe", city="Berlin", country="Germany")
    open_answers.give(PHOTON, {"features": [far_away]})
    open_answers.give(f"{PHOTON}/api/?q=Starbucks&limit=5&lang=en&lat", {"features": [here]})
    assert [p.country_code for p in await find_places("Starbucks", find_towns("Berlin")[0])] == ["DE", "US"]
    # Whoever asks for the weather somewhere means the one everybody knows
    assert [p.country_code for p in await find_places("Starbucks", None, around_here=False)] == ["US"]


async def test_no_more_than_a_tenth_of_a_degree_is_said_about_the_person(open_answers: OpenAnswers) -> None:
    open_answers.give(PHOTON, {"features": [found("X", 52.5, 13.4, "cafe")]})
    lives = find_towns("Berlin")[0].model_copy(update={"latitude": 52.52437, "longitude": 13.41053})
    await find_places("Some street 5", lives)
    said = [q for q in open_answers.params(PHOTON) if "lat" in q]
    assert [(q["lat"], q["lon"]) for q in said] == [("52.5", "13.4")]


async def test_nominatim_when_photon_does_not_answer(open_answers: OpenAnswers) -> None:
    open_answers.give(PHOTON, status=503)
    entry = {"lat": "52.51", "lon": "13.37", "name": "Brandenburg Gate", "type": "attraction"}
    address = {"road": "Pariser Platz", "city": "Berlin", "country": "Germany", "country_code": "de"}
    open_answers.give(NOMINATIM, [{**entry, "address": address}])
    place = (await find_places("Brandenburger Tor"))[0]
    assert place.full_name == "Brandenburg Gate, Pariser Platz, Berlin, Germany"
    assert place.country_code == "DE"


async def test_nobody_answers_is_not_there_is_no_such_place(open_answers: OpenAnswers) -> None:
    with pytest.raises(NotAnswered):
        await find_places("Brandenburger Tor")
    open_answers.give(PHOTON, {"features": []})
    open_answers.give(NOMINATIM, [])
    with pytest.raises(PlaceNotFound, match="No place called 'Xyzzyqqq'"):
        await find_places("Xyzzyqqq")


async def test_what_is_at_a_point(open_answers: OpenAnswers) -> None:
    street = {"street": "Avenue Anatole France", "housenumber": "5", "city": "Paris", "country": "France"}
    there = [
        found("Eiffel Tower", 48.8584, 2.2945, "tower", **street),
        found("Shop", 48.8585, 2.2946, "gift", **street),
    ]
    open_answers.give(PHOTON, {"features": there})
    place, names = await what_is_at(48.8584, 2.2945)
    assert place.full_name == "Avenue Anatole France 5, Paris, France"
    assert place.kind == "address"
    assert names == ["Eiffel Tower", "Shop"]


async def test_a_point_without_a_network_is_named_after_the_next_town(open_answers: OpenAnswers) -> None:
    place, names = await what_is_at(48.8584, 2.2945)
    assert place.country_code == "FR"
    assert place.region == "Île-de-France"
    assert names == []
