"""Towns are looked up on this device, by the names people use for them."""

import pytest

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
)
from tests.fixtures.open_services import OpenAnswers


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
