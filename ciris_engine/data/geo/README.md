# The towns CIRIS knows without asking anybody

`cities.dat` is a SQLite file with 34,400 towns of the world: where each one is, its region, country and time zone, how
many people live there, and the names people have for it in every language and script, about 290,000 in all. The setup
finds your town in it while you type, and the assistant finds "the weather in Köln" in it, on the device, without a
network and without anybody learning what was asked.

It is in git so that every install has it (`setup.py`, `ciris_engine.data`).

It is a SQLite file and is not named `.db` on purpose. What is staged for the phones and for the file check
(`tools/dev/stage_runtime.py`) leaves out every `.db`, because those are the databases a running agent writes. Under its
old name, `cities.db`, the list was therefore missing from the Android app up to 3.1.5, and the town search found
nothing there. The `__init__.py` beside it is what makes Android unpack the folder.

## Where it comes from

[GeoNames](https://www.geonames.org/), under [Creative Commons Attribution 4.0](https://creativecommons.org/licenses/by/4.0/).
The file is `cities15000.zip` from <https://download.geonames.org/export/dump/>: every place with more than 15,000
people, with its alternate names. This one is of 31 December 2026.

What we changed: names that a program made from another script are left out, and so are airport codes and names longer
than 40 letters; three places with numbers that can't be right are left out (`_NOT_SO` in `tools/build_geo_db.py`); and 92
towns that the file of 2026 no longer has, mostly because it counts fewer than 15,000 people there now, stay in.

## Building it anew

Download `cities15000.zip` into a folder of its own, then:

```bash
python -m tools.build_geo_db <that folder>
```

With `countryInfo.txt` and `admin1CodesASCII.txt` in the folder the countries and regions are new as well; without them
the ones in `cities.dat` stay. Read what it prints under "New and big, is that so?": everybody can write into GeoNames,
and a village is given a city's number now and then. Built again from the same file, `cities.dat` is the same, byte for byte.

## What is in it

```sql
CREATE TABLE countries (code TEXT PRIMARY KEY, name, currency_code, currency_name, languages);  -- ISO 3166-1, ISO 4217
CREATE TABLE admin1 (code TEXT PRIMARY KEY, name, country_code);                                -- "US.CA"
CREATE TABLE cities (
    id INTEGER PRIMARY KEY,   -- GeoNames' number
    name, ascii_name,         -- the town's own name, and that without accents
    country_code, admin1_code, latitude, longitude, population, timezone
);
CREATE TABLE names (
    city INTEGER PRIMARY KEY, -- cities.id
    own,                      -- its own names as they are compared: a line each, a space before every word
    others,                   -- the same for its names in other languages
    said                      -- those as people write them, line for line, a tab between two spellings of one
);
CREATE VIRTUAL TABLE begins USING fts5(words, ...);  -- how every word of every name begins, to find the towns fast
```

"As they are compared" is `ciris_engine/logic/utils/place_names.py`: no capitals and no accents, and the letters people
write for each other made one. `own`, `others` and `begins` are made with it, so whoever changes it builds the file anew.
`ciris_engine/logic/utils/places.py` reads the file; nothing else does.
