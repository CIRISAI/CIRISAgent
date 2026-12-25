"""Where the person is, read from what setup wrote (location_utils.get_user_location)."""

import pytest

from ciris_engine.logic.utils.location_utils import get_user_location

KEYS = ("CITY", "REGION", "COUNTRY", "LOCATION", "LATITUDE", "LONGITUDE", "TIMEZONE")


@pytest.fixture(autouse=True)
def no_place(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in KEYS:
        monkeypatch.delenv(f"CIRIS_USER_{key}", raising=False)


def test_each_part_is_read_under_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's setup writes the text as "City, Region, Country": read by position, the city was the country."""
    monkeypatch.setenv("CIRIS_USER_CITY", "Lima")
    monkeypatch.setenv("CIRIS_USER_REGION", "Lima Province")
    monkeypatch.setenv("CIRIS_USER_COUNTRY", "Peru")
    monkeypatch.setenv("CIRIS_USER_LOCATION", "Lima, Lima Province, Peru")
    place = get_user_location()
    assert (place.city, place.region, place.country) == ("Lima", "Lima Province", "Peru")
    assert place.location_string == "Lima, Lima Province, Peru"


def test_a_home_set_up_on_the_command_line_before_3_1_3_is_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """That wizard wrote the text alone, country first."""
    monkeypatch.setenv("CIRIS_USER_LOCATION", "Ethiopia, Amhara, Bahir Dar")
    place = get_user_location()
    assert (place.country, place.region, place.city) == ("Ethiopia", "Amhara", "Bahir Dar")


def test_no_place_is_no_place() -> None:
    place = get_user_location()
    assert (place.country, place.region, place.city, place.location_string) == (None, None, None, None)
