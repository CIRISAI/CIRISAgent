# The towns CIRIS knows without asking anybody

`cities.dat` holds 34,400 towns of the world: where each one is, its region, country and time zone, how many people
live there, and the names people have for it in every language and script, about 290,000 in all. The setup finds your
town in it while you type, and the assistant finds "the weather in Köln" in it, on the device, without a network and
without anybody learning what was asked.

It is in git so that every install has it (`setup.py`, `ciris_engine.data`).

It is plain text, and its first line says how many bytes each of its parts has. So nothing may change its line ends:
`.gitattributes` says that it is no text, or a checkout on Windows would. It is not named `.db` on purpose. What is staged
for the phones and for the file check (`tools/dev/stage_runtime.py`) leaves out every `.db`, and under its old name,
`cities.db`, the list was therefore missing from the Android app up to 3.1.5, and the town search found nothing there.
The `__init__.py` beside it is what makes Android unpack the folder.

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

Five parts, one after the other, a line for each entry and a tab between its fields: the countries, their regions, the
names of every town as they are compared, the towns themselves, and where each lies from south to north. The fields are
written down in `ciris_engine/logic/utils/town_list.py`, which reads the file. `ciris_engine/logic/utils/places.py` asks
it, and nothing else does.

"As they are compared" is `ciris_engine/logic/utils/place_names.py`: no capitals and no accents, and the letters people
write for each other made one. Whoever changes it builds the file anew.
