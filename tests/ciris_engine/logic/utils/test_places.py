"""Towns are looked up on this device, by the names people use for them."""

import shutil
import sqlite3
from pathlib import Path
from typing import List, Tuple

import pytest

from ciris_engine.logic.utils import places
from ciris_engine.logic.utils.places import (
    Place,
    at_coordinates,
    direction,
    distance_km,
    far,
    find_towns,
    home,
    nearest_town,
    says_fahrenheit,
    says_miles,
    towns_typed,
)
from tests.fixtures.open_services import OpenAnswers

#: What people write for a town in the languages CIRIS speaks, and the town's own name in the list.
IN_THEIR_LANGUAGE = [
    ("Roma", "Rome", "IT"),
    ("Milano", "Milan", "IT"),
    ("Firenze", "Florence", "IT"),
    ("Wien", "Vienna", "AT"),
    ("München", "Munich", "DE"),
    ("Muenchen", "Munich", "DE"),
    ("Monaco di Baviera", "Munich", "DE"),
    ("Cologne", "Köln", "DE"),
    ("Bruxelles", "Brussels", "BE"),
    ("Genf", "Geneva", "CH"),
    ("Londres", "London", "GB"),
    ("Nueva York", "New York City", "US"),
    ("Lisboa", "Lisbon", "PT"),
    ("Viyana", "Vienna", "AT"),
    ("Kairo", "Cairo", "EG"),
    ("Luân Đôn", "London", "GB"),
    ("Èkó", "Lagos", "NG"),
    ("Москва", "Moscow", "RU"),
    ("Київ", "Kyiv", "UA"),
    ("القاهرة", "Cairo", "EG"),
    ("تهران", "Tehran", "IR"),
    ("کراچی", "Karachi", "PK"),
    ("दिल्ली", "Delhi", "IN"),
    ("मुंबई", "Mumbai", "IN"),
    ("ঢাকা", "Dhaka", "BD"),
    ("ਅੰਮ੍ਰਿਤਸਰ", "Amritsar", "IN"),
    ("சென்னை", "Chennai", "IN"),
    ("విశాఖపట్నం", "Visakhapatnam", "IN"),
    ("กรุงเทพ", "Bangkok", "TH"),
    ("ရန်ကုန်", "Yangon", "MM"),
    ("አዲስ አበባ", "Addis Ababa", "ET"),
    ("北京", "Beijing", "CN"),
    ("纽约", "New York City", "US"),
    ("東京", "Tokyo", "JP"),
    ("ロンドン", "London", "GB"),
    ("서울", "Seoul", "KR"),
]


@pytest.mark.parametrize(
    "said,name,country",
    [
        ("Nairobi", "Nairobi", "KE"),
        ("zurich", "Zürich", "CH"),
        ("ZÜRICH", "Zürich", "CH"),
        ("New York", "New York City", "US"),
        ("Frankfurt", "Frankfurt am Main", "DE"),
        ("London", "London", "GB"),
        ("London, UK", "London", "GB"),
        ("London, Canada", "London", "CA"),
        ("Springfield, Illinois", "Springfield", "US"),
        ("São Paulo", "São Paulo", "BR"),
    ],
)
def test_a_town_is_found_by_the_name_people_use(said: str, name: str, country: str) -> None:
    first = find_towns(said)[0]
    assert (first.name, first.country_code) == (name, country)


@pytest.mark.parametrize("said,name,country", IN_THEIR_LANGUAGE)
def test_a_town_is_found_under_its_name_in_another_language(said: str, name: str, country: str) -> None:
    first = find_towns(said)[0]
    assert (first.name, first.country_code) == (name, country)


@pytest.mark.parametrize("said,name,country", IN_THEIR_LANGUAGE)
def test_who_types_a_name_in_their_language_is_offered_the_town_first(said: str, name: str, country: str) -> None:
    town, under = towns_typed(said)[0]
    assert (town.name, town.country_code) == (name, country)
    # They are shown the name they typed, not only one they may never have read.
    assert under
    assert places.as_compared(under) == places.as_compared(said)


def test_the_list_fills_while_somebody_types() -> None:
    def offered(typed: str) -> List[Tuple[str, str]]:
        return [(found.town.name, found.under) for found in towns_typed(typed)]

    assert ("Munich", "") in offered("Mu")
    assert offered("Münc")[0] == ("Munich", "München")
    # An accent that was typed says which town is meant; without one the bigger town of those letters comes first.
    assert [name for name, _ in offered("Köl")][:2] == ["Köln", "Kolkata"]
    assert offered("Kol")[0][0] == "Kolkata"
    assert offered("Łód")[0][0] == "Łódź"
    assert offered("Lod")[0][0] == "Lod"
    assert offered("sao")[0] == ("São Paulo", "")
    assert offered("Мюнх")[0] == ("Munich", "Мюнхен")
    assert offered("ミュン")[0] == ("Munich", "ミュンヘン")
    assert offered("new y")[0] == ("New York City", "")
    assert offered("NEW YORK")[0] == ("New York City", "")
    # A whole name counts for more than a big city that only begins so, and for more than one with the word in it.
    assert [name for name, _ in offered("York")][:2] == ["York", "New York City"]
    assert offered("Paris")[0][0] == "Paris"
    assert offered("San D")[0][0] == "San Diego"
    assert offered("Wien")[0] == ("Vienna", "Wien")
    # A great city that somebody somewhere calls so doesn't stand before the towns that are called so.
    assert [name for name, _ in offered("San")][:3] == ["Santiago", "San", "Santo Domingo"]
    # Of two spellings the one that was typed is shown.
    assert offered("Roma")[0] == ("Rome", "Roma")
    assert offered("Róma")[0] == ("Rome", "Róma")
    assert offered("Lond")
    assert not offered("Xyzzyqqq")
    assert not offered("  ")
    assert not offered("'; DROP TABLE cities")


def test_where_it_is_can_be_typed_after_a_comma() -> None:
    assert [(f.town.name, f.town.region) for f in towns_typed("Paris, Tex")] == [("Paris", "Texas")]
    assert towns_typed("London, Can")[0].town.country_code == "CA"
    assert towns_typed("Paris, nowhere")[0].town.country_code == "FR"  # a place that isn't one narrows nothing
    assert {f.town.country_code for f in towns_typed("San", country="cr")} == {"CR"}
    assert len(towns_typed("San", limit=3)) == 3


def test_two_words_typed_as_one_and_one_typed_as_two() -> None:
    assert towns_typed("خرم\u200cآباد")[0].town.name == "Khorramabad" == find_towns("خرم\u200cآباد")[0].name
    assert towns_typed("ድሬ ዳዋ")[0].town.name == "Dire Dawa" == find_towns("ድሬ ዳዋ")[0].name


def test_a_town_the_newer_list_left_out_is_still_one() -> None:
    """GeoNames counts fewer than 15,000 people there now. People go on living in it."""
    assert [(town.name, town.country_code) for town in find_towns("Traun")] == [("Traun", "AT")]


def test_without_its_index_the_list_says_the_same(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A SQLite that was built without full-text search reads every town."""
    asked = ["Mün", "new y", "Москва", "北", "San José", "Lond", "ድሬ ዳዋ", "Xyzzyqqq"]

    def answers() -> List[object]:
        return [(towns_typed(text), find_towns(text)) for text in asked]

    with_it = answers()
    bare = tmp_path / "cities.db"
    shutil.copy(places.GEO_DB_PATH, bare)
    with sqlite3.connect(bare) as db:
        db.execute("DROP TABLE begins")
    monkeypatch.setattr(places, "GEO_DB_PATH", bare)
    monkeypatch.setattr(places, "_index_is_read", True)
    assert answers() == with_it
    assert places._index_is_read is False  # it was tried once and is not asked for again


def test_part_of_a_word_is_no_town() -> None:
    assert find_towns("Lond") == []
    assert find_towns("") == []
    assert find_towns("'; DROP TABLE cities") == []


def test_of_several_the_near_one_comes_first_unless_a_big_city_is_meant() -> None:
    chicago, boston = find_towns("Chicago")[0], find_towns("Boston")[0]
    assert find_towns("Springfield", chicago)[0].region == "Illinois"
    assert find_towns("Springfield", boston)[0].region == "Massachusetts"
    assert find_towns("Paris", find_towns("Dallas")[0])[0].country_code == "FR"


def test_coordinates_get_a_name_a_country_and_a_time_zone() -> None:
    here = at_coordinates(51.4816, -3.1791)
    assert here.country_code == "GB"
    assert here.timezone == "Europe/London"
    assert here.name == "Cardiff"
    assert here.latitude == 51.4816
    ocean = at_coordinates(-48.9, -123.4)
    assert nearest_town(-48.9, -123.4) is None
    assert ocean.name == "-48.90, -123.40"
    assert at_coordinates(52.0, 5.0).name


def test_where_the_person_lives(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    assert home() is None
    monkeypatch.setenv("CIRIS_USER_CITY", "Nairobi")
    first = home()
    assert first is not None
    assert first.timezone == "Africa/Nairobi"
    monkeypatch.setenv("CIRIS_USER_LATITUDE", "-1.29")
    monkeypatch.setenv("CIRIS_USER_LONGITUDE", "36.82")
    exactly = home()
    assert exactly is not None
    assert exactly.latitude == -1.29
    assert exactly.name == "Nairobi"


def test_distance_and_direction() -> None:
    berlin, munich = find_towns("Berlin")[0], find_towns("Munich")[0]
    assert distance_km(berlin, munich) == pytest.approx(504, abs=3)
    assert direction(berlin, munich) == "south"
    assert direction(munich, berlin) == "north"


def test_said_as_people_there_say_it() -> None:
    boston, london, berlin = (find_towns(name)[0] for name in ("Boston", "London", "Berlin"))
    assert (says_fahrenheit(boston), says_miles(boston)) == (True, True)
    assert (says_fahrenheit(london), says_miles(london)) == (False, True)
    assert (says_fahrenheit(berlin), says_miles(berlin)) == (False, False)
    assert not says_miles(None)
    assert [far(0.35, False), far(4.24, False), far(505.4, False)] == ["350 m", "4.2 km", "505 km"]
    assert [far(0.1, True), far(4.24, True), far(505.4, True)] == ["330 feet", "2.6 miles", "314 miles"]


def test_a_place_says_each_part_of_its_name_once() -> None:
    assert Place(name="Berlin", region="Berlin", country="Germany", latitude=0, longitude=0).full_name == (
        "Berlin, Germany"
    )


def test_the_list_says_whether_it_is_there(monkeypatch, tmp_path):
    """Without a list every search finds nothing; whoever asks has to be able to tell that from "no such town"."""
    from ciris_engine.logic.utils import places

    assert places.towns_are_here()

    monkeypatch.setattr(places, "GEO_DB_PATH", tmp_path / "none.dat")
    assert not places.towns_are_here()
    assert places.towns_typed("Paris") == []

    (tmp_path / "torn.dat").write_bytes(b"this is no list of towns")
    monkeypatch.setattr(places, "GEO_DB_PATH", tmp_path / "torn.dat")
    assert not places.towns_are_here()


def test_reading_the_list_never_writes_into_it(tmp_path):
    """It is one of the files an install is checked by: opened so that SQLite cannot change it or lay files beside it."""
    import hashlib

    from ciris_engine.logic.utils import places

    before = hashlib.sha256(places.GEO_DB_PATH.read_bytes()).hexdigest()
    beside = sorted(p.name for p in places.GEO_DB_PATH.parent.iterdir())

    assert places.towns_typed("Paris")
    assert places.find_towns("Köln")
    connection = places.open_towns()
    try:
        with pytest.raises(Exception):
            connection.execute("CREATE TABLE never (x)")
    finally:
        connection.close()

    assert hashlib.sha256(places.GEO_DB_PATH.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in places.GEO_DB_PATH.parent.iterdir()) == beside
