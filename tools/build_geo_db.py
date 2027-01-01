#!/usr/bin/env python3
"""Builds ``ciris_engine/data/geo/cities.dat``, the towns CIRIS knows without asking anybody, from GeoNames' files.

    python -m tools.build_geo_db <folder>

The folder holds what was downloaded from https://download.geonames.org/export/dump/: ``cities15000.zip``, and
``countryInfo.txt`` and ``admin1CodesASCII.txt`` if the countries and regions are to be new as well. Without those two the
ones we have stay.

Everybody can write into GeoNames, and it changes every day. So a town we had stays when the new list doesn't have it any
more, and what a new list says of big towns is printed to be looked at.
"""

import argparse
import re
import sqlite3
import unicodedata
import zipfile
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from ciris_engine.logic.utils.place_names import as_compared, beginning
from ciris_engine.logic.utils.places import GEO_DB_PATH, Place, distance_km

#: In the list of 31 December 2026, and not so.
_NOT_SO = {
    506182: "Port-Vladimir, 339,094 people: a village on an island, given up long ago",
    1431383: "Hanjishart, 1,431,383 people: that is its number in GeoNames; it has 486",
    13734198: "Hanjishart, 1,431,395 people: once more",
}
#: A town of this size isn't gone from one list to the next: what the new list left out was a district, or twice in it.
_TOO_BIG_TO_GO = 100_000
#: The letters of the longest name of another language that is kept.
_LONGEST = 40


class Town(NamedTuple):
    id: int
    name: str
    ascii_name: str
    country: str
    region: Optional[str]
    latitude: float
    longitude: float
    population: int
    timezone: str
    names: Dict[str, List[str]]
    changed: str = ""


def names_of(own: str, ascii_name: str, others: Iterable[str]) -> Dict[str, List[str]]:
    """Every name somebody could write, as it is compared, with the ways it is spelled: the town's own two first.

    What a machine made of a name in another script is left out ("luo ma", "mwnkh": such a name has no capital letter),
    and so are the letters of airports ("ROM"); people's own letters stay ("NYC"). So is what nobody types to find a
    town, like the 168 letters of Bangkok's name at court."""
    short = {_initials(own), _initials(re.sub(r" City$", "", own))}
    names: Dict[str, List[str]] = {}
    for at, entry in enumerate([own, ascii_name, *others]):
        for part in re.split(r" {2,}|\t", entry):  # "Erivan  Erevan  Ereun": several in one
            name = re.sub(r"\[[^\]]*\]?|\([^)]*\)?", "", part).strip()
            latin = [c for c in name if c.isalpha() and "LATIN" in unicodedata.name(c, "")]
            if at > 1 and (len(name) > _LONGEST or latin and not any(c.isupper() for c in latin)):
                continue
            if at > 1 and re.fullmatch(r"[A-Z]{2,4}", name) and name not in short:
                continue
            compared = as_compared(name)
            if compared and name not in names.setdefault(compared, []):
                names[compared].append(name)
    return names


def _initials(name: str) -> str:
    return "".join(word[0] for word in re.findall(r"[^\W\d_]+", name)).upper()


def read_towns(source: Path) -> List[Town]:
    if source.suffix == ".zip":
        with zipfile.ZipFile(source) as archive:
            text = archive.read(f"{source.stem}.txt").decode("utf-8")
    else:
        text = source.read_text(encoding="utf-8")
    towns = []
    for line in filter(None, text.split("\n")):
        f = line.split("\t")
        towns.append(
            Town(
                id=int(f[0]),
                name=f[1],
                ascii_name=f[2] or f[1],
                country=f[8],
                region=f"{f[8]}.{f[10]}" if f[10] else None,
                latitude=float(f[4]),
                longitude=float(f[5]),
                population=int(f[14] or 0),
                timezone=f[17],
                names=names_of(f[1], f[2] or f[1], f[3].split(",")),
                changed=f[18],
            )
        )
    return [town for town in towns if town.id not in _NOT_SO]


def towns_we_have(database: Path) -> List[Town]:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as old:
        tables = {name for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        said = dict(old.execute("SELECT city, said FROM names")) if "names" in tables else {}
        rows = old.execute(
            "SELECT id, name, ascii_name, country_code, admin1_code, latitude, longitude, population, timezone"
            " FROM cities ORDER BY id"
        ).fetchall()
    return [
        Town(
            i,
            name,
            plain,
            country,
            region,
            north,
            east,
            people,
            zone,
            names_of(name, plain, said.get(i, "").split("\n")),
        )
        for i, name, plain, country, region, north, east, people, zone in rows
    ]


def _apart(a: Town, b: Town) -> float:
    return distance_km(*(Place(name=t.name, latitude=t.latitude, longitude=t.longitude) for t in (a, b)))


def left_out(ours: List[Town], new: List[Town]) -> List[Town]:
    """The towns of ours that the new list has under no name nearby. Mostly it counts fewer than 15,000 people there now,
    and they go on living in them. A big one keeps its place and not its number, which was the mistake."""
    known = {town.id for town in new}
    near: Dict[Tuple[str, int, int], List[Town]] = {}
    for town in new:
        near.setdefault((town.country, round(town.latitude), round(town.longitude)), []).append(town)
    missing = []
    for town in ours:
        if town.id in known or town.id in _NOT_SO:
            continue
        called = {as_compared(town.name), as_compared(town.ascii_name)}
        around = [
            other
            for north in (-1, 0, 1)
            for east in (-1, 0, 1)
            for other in near.get((town.country, round(town.latitude) + north, round(town.longitude) + east), [])
        ]
        if not any(called & other.names.keys() and _apart(town, other) < 25 for other in around):
            missing.append(town._replace(population=town.population if town.population < _TOO_BIG_TO_GO else 0))
    return missing


def to_be_looked_at(ours: List[Town], new: List[Town]) -> List[str]:
    """Big towns nobody had heard of that somebody wrote into GeoNames in the last weeks."""
    known = {town.id for town in ours}
    since = str(date.fromisoformat(max(town.changed for town in new)) - timedelta(days=30))
    fresh = [t for t in new if t.id not in known and t.changed >= since and t.population >= _TOO_BIG_TO_GO]
    return [f"{t.population:>10,}  {t.name}, {t.region or t.country}  ({t.id}, {t.changed})" for t in fresh]


def _lines(source: Path) -> List[List[str]]:
    text = source.read_text(encoding="utf-8")
    return [line.split("\t") for line in text.split("\n") if line.strip() and not line.startswith("#")]


def build(folder: Path, database: Path) -> None:
    ours = towns_we_have(database)
    new = read_towns(folder / "cities15000.zip")
    kept = left_out(ours, new)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as old:
        countries = old.execute("SELECT code, name, currency_code, currency_name, languages FROM countries").fetchall()
        regions = old.execute("SELECT code, name, country_code FROM admin1").fetchall()
    if (folder / "countryInfo.txt").exists():
        countries = [(f[0], f[4], f[10], f[11], f[15]) for f in _lines(folder / "countryInfo.txt")]
    if (folder / "admin1CodesASCII.txt").exists():
        regions = [(f[0], f[1], f[0].split(".")[0]) for f in _lines(folder / "admin1CodesASCII.txt")]

    built = database.with_suffix(".new")
    built.unlink(missing_ok=True)
    with closing(sqlite3.connect(built)) as db:
        db.executescript(_TABLES)
        db.executemany("INSERT INTO countries VALUES (?, ?, ?, ?, ?)", sorted(countries))
        db.executemany("INSERT INTO admin1 VALUES (?, ?, ?)", sorted(regions))
        for t in sorted(new + kept):
            own = {as_compared(name) for name in (t.name, t.ascii_name)}
            others = {name: spelled for name, spelled in t.names.items() if name not in own}
            words = {beginning(word) for name in t.names for word in name.split()}
            said = "\n".join("\t".join(spelled) for spelled in others.values())
            db.execute("INSERT INTO cities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", t[:9])
            db.execute("INSERT INTO names VALUES (?, ?, ?, ?)", (t.id, _lined(sorted(own)), _lined(others), said))
            db.execute("INSERT INTO begins (rowid, words) VALUES (?, ?)", (t.id, " ".join(sorted(words))))
        db.execute("INSERT INTO begins (begins) VALUES ('optimize')")
        db.commit()
        db.execute("VACUUM")
    built.replace(database)

    print(f"{len(new):,} towns of the new list, {len(kept)} of ours that it doesn't have")
    spelled = sum(len(s) for t in new + kept for s in t.names.values())
    print(f"{spelled:,} names, {database.stat().st_size / 1e6:.1f} MB")
    print("New and big, is that so?", *to_be_looked_at(ours, new), sep="\n")


def _lined(compared: Iterable[str]) -> str:
    """A name a line, and a space before each word: so a word begins after a space, and a name after a line's end."""
    return "".join(f"\n {name}" for name in compared) + "\n"


#: ``names``: ``own`` and ``others`` are the names as they are compared (place_names.as_compared), ``said`` the others as
#: people write them, line for line, with a tab between two spellings of one. ``begins``: the first letters of every word
#: of every name (place_names.beginning).
_TABLES = """
    CREATE TABLE countries (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        currency_code TEXT,
        currency_name TEXT,
        languages TEXT
    );
    CREATE TABLE admin1 (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        country_code TEXT NOT NULL
    );
    CREATE TABLE cities (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        ascii_name TEXT NOT NULL,
        country_code TEXT NOT NULL REFERENCES countries(code),
        admin1_code TEXT,
        latitude REAL NOT NULL,
        longitude REAL NOT NULL,
        population INTEGER NOT NULL,
        timezone TEXT
    );
    CREATE TABLE names (
        city INTEGER PRIMARY KEY REFERENCES cities(id),
        own TEXT NOT NULL,
        others TEXT NOT NULL,
        said TEXT NOT NULL
    );
    CREATE VIRTUAL TABLE begins USING fts5(words, content='', detail=none, columnsize=0, tokenize='ascii');
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="where the downloaded files are")
    build(parser.parse_args().folder, GEO_DB_PATH)
