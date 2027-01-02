"""The file that holds the towns of the world, ``data/geo/cities.dat``, and how it is read.

It is plain text in five parts. The first line names them and says how many bytes each has, so that nothing is read that
nobody asked for. An entry is a line, with a tab between its fields:

``countries``   its two letters, name, currency, the currency's name, languages
``regions``     its code ("US.CA"), name
``names``       a town's own names and its others, as names are compared (``place_names.as_compared``); how many people
                live there; its region, or its country; where its line is in ``towns``. The biggest town comes first.
                Names stand between bars, each of their words after a space: ``| new york| new york city|``. So a word
                that begins with "york" is where " york" is, and a name that does where "| york" is.
``towns``       GeoNames' number, name, name without accents, country, region, latitude, longitude, people, time zone,
                and the other names as people write them: a bar between two names, a unit separator between two
                spellings of one
``latitudes``   from south to north, every line as long as the others: latitude + 90, longitude + 180, where the town's
                line is in ``towns``
"""

from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, List, NamedTuple, Tuple

#: What the file begins with. Another number is another order of the fields.
FORMAT = "CIRIS-TOWNS-2"
BETWEEN_SPELLINGS = "\x1f"
#: A line of ``latitudes``: "138.13743 191.57549 01234567"
_LATITUDE, _LONGITUDE, _WHERE, _LINE = slice(0, 9), slice(10, 19), slice(20, 28), 29


class Country(NamedTuple):
    code: str
    name: str
    currency: str
    currency_name: str
    languages: str


class Names(NamedTuple):
    """A town's line in ``names``."""

    own: str
    others: str
    population: int
    region: str
    where: int


class Town(NamedTuple):
    """A town's line in ``towns``."""

    number: int
    name: str
    ascii_name: str
    country: str
    region: str
    latitude: float
    longitude: float
    population: int
    timezone: str
    said: str


class TownList:
    """The open file. A ``ValueError`` or an ``OSError`` from it means that this install has no list to be used."""

    def __init__(self, path: Path) -> None:
        self._file: BinaryIO = path.open("rb")
        try:
            kind, *parts = self._file.readline(1000).decode("ascii").split()
            if kind != FORMAT or not parts:
                raise ValueError(f"{path.name} is not a list of towns")
            at = self._file.tell()
            self._parts: Dict[str, Tuple[int, int]] = {}
            for name, size in zip(parts[::2], parts[1::2], strict=True):
                self._parts[name] = (at, int(size))
                at += int(size)
            if at != path.stat().st_size:
                raise ValueError(f"{path.name} is not whole")
            self._regions: Dict[str, str] = {}
            self._countries: Dict[str, Country] = {}
        except BaseException:
            self._file.close()
            raise

    def __enter__(self) -> "TownList":
        return self

    def __exit__(self, *_: object) -> None:
        self._file.close()

    def _read(self, part: str) -> bytes:
        at, size = self._parts[part]
        self._file.seek(at)
        return self._file.read(size)

    def _fields(self, part: str) -> Iterator[List[str]]:
        return (line.split("\t") for line in self._read(part).decode("utf-8").split("\n")[:-1])

    def countries(self) -> Dict[str, Country]:
        if not self._countries:
            self._countries = {fields[0]: Country(*fields) for fields in self._fields("countries")}
        return self._countries

    def regions(self) -> Dict[str, str]:
        if not self._regions:
            self._regions = {code: name for code, name in self._fields("regions")}
        return self._regions

    def named(self, letters: str, in_one: bool = False) -> Iterator[Names]:
        """The towns with these letters in one of their compared names, the biggest first. ``in_one``: as if no name had
        a space in it, for خرم آباد that somebody writes خرم‌آباد, and ድሬዳዋ written ድሬ ዳዋ."""
        names, wanted = self._read("names"), letters.encode("utf-8")
        if in_one:
            names = names.replace(b" ", b"")
        at = names.find(wanted)
        while at >= 0:
            end = names.index(b"\n", at)
            yield _names(names[names.rfind(b"\n", 0, at) + 1 : end].decode("utf-8").split("\t"))
            at = names.find(wanted, end)

    def town(self, where: int) -> Town:
        self._file.seek(self._parts["towns"][0] + where)
        number, name, plain, country, region, north, east, people, zone, said = (
            self._file.readline().decode("utf-8")[:-1].split("\t")
        )
        return Town(int(number), name, plain, country, region, float(north), float(east), int(people), zone, said)

    def towns(self) -> Iterator[Town]:
        at, lines = 0, self._read("towns").split(b"\n")[:-1]
        for line in lines:
            yield self.town(at)
            at += len(line) + 1

    def within(self, south: float, north: float, west: float, east: float) -> List[Tuple[float, float, int]]:
        """Latitude, longitude and place in ``towns`` of every town between these lines."""
        lines = self._read("latitudes")
        rows = range(len(lines) // _LINE)

        def field(row: int, which: slice) -> bytes:
            return lines[row * _LINE + which.start : row * _LINE + which.stop]

        def latitude(row: int) -> float:
            return round(float(field(row, _LATITUDE)) - 90, 5)

        between = rows[bisect_left(rows, south, key=latitude) : bisect_right(rows, north, key=latitude)]
        found = ((latitude(r), round(float(field(r, _LONGITUDE)) - 180, 5), int(field(r, _WHERE))) for r in between)
        return [town for town in found if west <= town[1] <= east]


def _names(fields: List[str]) -> Names:
    own, others, population, region, where = fields
    return Names(own, others, int(population), region, int(where))


__all__ = ["BETWEEN_SPELLINGS", "Country", "FORMAT", "Names", "Town", "TownList"]
