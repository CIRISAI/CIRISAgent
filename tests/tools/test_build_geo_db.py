"""The list of towns is built from GeoNames' file: which names are kept, and that no town is lost by a newer file."""

import zipfile
from pathlib import Path
from typing import List

import pytest

from ciris_engine.logic.utils import places
from ciris_engine.logic.utils.town_list import TownList
from tools import build_geo_db
from tools.build_geo_db import Town, build, names_of, read_towns, write


def a_line(
    geoname: int, name: str, others: str, country: str, region: str, north: float, east: float, people: int, at: str
) -> str:
    """As cities15000.txt has it: nineteen fields with tabs between them."""
    fields = [str(geoname), name, name, others, str(north), str(east), "P", "PPL", country, "", region]
    return "\t".join(fields + ["", "", "", str(people), "", "0", "Europe/Vienna", at])


def downloaded(folder: Path, lines: List[str]) -> Path:
    folder.mkdir()
    with zipfile.ZipFile(folder / "cities15000.zip", "w") as archive:
        archive.writestr("cities15000.txt", "\n".join(lines) + "\n")
    return folder


def as_we_had_it(path: Path) -> Path:
    """A list with no names but a town's own."""
    towns = [
        Town(1, "Vienna", "Vienna", "AT", "AT.09", 48.2, 16.4, 1600000, "Europe/Vienna", {}),
        Town(2, "Traun", "Traun", "AT", "AT.04", 48.2, 14.2, 24000, "Europe/Vienna", {}),
        Town(3, "Wien Zwei", "Wien Zwei", "AT", "AT.09", 48.21, 16.41, 900000, "Europe/Vienna", {}),
        Town(4, "Linz", "Linz", "AT", "AT.04", 48.3, 14.3, 200000, "Europe/Vienna", {}),
    ]
    regions = {"AT.09": "Vienna", "AT.04": "Upper Austria"}
    write(path, [["AT", "Austria", "EUR", "Euro", "de-AT"]], regions, towns)
    return path


def test_the_names_that_are_kept() -> None:
    names = names_of(
        "München",
        "Munchen",
        "MUC,Munich,Múnich,mwnkh,myunhen,Мюнхен,ミュンヘン,Monaco di Baviera,Monachium  Monacum,Hammaburg [a. 832],"
        "Munich (Bavaria),Krung Thep Maha Nakhon Amon Rattanakosin Mahintarayutthaya,MUENCHEN".split(","),
    )
    assert names["munchen"] == ["München", "Munchen"]
    assert names["munich"] == ["Munich", "Múnich"]  # every spelling
    assert "muc" not in names
    assert "mwnkh" not in names
    assert "myunhen" not in names  # an airport, and two a machine made
    assert names["мюнхен"] == ["Мюнхен"]
    assert names["ミュンヘン"] == ["ミュンヘン"]
    assert "monachium" in names
    assert "monacum" in names
    assert names["hammaburg"] == ["Hammaburg"]
    assert not any(name.startswith("krung") for name in names)
    assert "muenchen" in names
    assert names_of("New York City", "New York City", ["NYC", "NY", "JFK"]).keys() == {"new york city", "nyc", "ny"}


def test_no_town_is_lost_and_a_wrong_one_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    towns = as_we_had_it(tmp_path / "cities.dat")
    monkeypatch.setitem(build_geo_db._NOT_SO, 9, "a village with a city's number")
    new = [
        a_line(1, "Vienna", "Wien,Vienne,Viena,Відень,维也纳,VIE", "AT", "09", 48.2, 16.4, 1700000, "2026-01-01"),
        a_line(5, "Linz an der Donau", "Linz", "AT", "04", 48.31, 14.29, 210000, "2026-12-01"),
        a_line(6, "Wels", "", "AT", "04", 48.16, 14.03, 150000, "2026-12-20"),
        a_line(9, "Hintertupfing", "", "AT", "04", 48.0, 14.0, 9000000, "2026-12-24"),
    ]
    build(downloaded(tmp_path / "files", new), towns)

    with TownList(towns) as built:
        people = {town.name: town.population for town in built.towns()}
        vienna = next(built.named("| vienna|"))
        said = built.town(vienna.where).said
    # Traun isn't in the newer file and stays. Linz is in it under another number and name, so the old one goes.
    # A town of 900,000 that the newer file doesn't know was a mistake: it keeps its place and not its number.
    assert people == {"Vienna": 1700000, "Traun": 24000, "Wien Zwei": 0, "Linz an der Donau": 210000, "Wels": 150000}
    assert vienna.own == "| vienna|"
    assert vienna.others == "| wien| vienne| viena| відень| 维也纳|"
    assert said == "Wien|Vienne|Viena|Відень|维也纳"
    assert "150,000  Wels" in capsys.readouterr().out  # big, new and written in this month: to be looked at

    monkeypatch.setattr(places, "TOWNS_PATH", towns)
    assert [town.name for town in places.find_towns("Wien")] == ["Vienna"]
    assert [(found.town.name, found.under) for found in places.towns_typed("Від")] == [("Vienna", "Відень")]
    assert places.find_towns("Linz")[0].population == 210000
    assert places.find_towns("Traun")[0].region == "Upper Austria"


def test_built_again_from_the_same_file_it_is_the_same(tmp_path: Path) -> None:
    towns = as_we_had_it(tmp_path / "cities.dat")
    wieden = a_line(7, "Vienna (4th) / Wieden", "Wien [4.]  / Wieden", "AT", "09", 48.19, 16.37, 33000, "2026-01-01")
    vienna = a_line(1, "Vienna", "Wien,Vienne", "AT", "09", 48.2, 16.4, 1700000, "2026-01-01")
    files = downloaded(tmp_path / "files", [vienna, wieden])
    build(files, towns)
    first = towns.read_bytes()
    build(files, towns)
    assert towns.read_bytes() == first
    assert len(read_towns(files / "cities15000.zip")) == 2
