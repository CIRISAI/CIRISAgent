# The free tools

An assistant that has just been set up can tell the weather, warn of storms, find places and ways, search the web, read
pages, tell the news and remind you, without a key, an account or a bill. This page says who answers, what they are told,
and how to use services of your own.

## Who is asked, and what they are told

| Tool | Who answers | What they are told |
|---|---|---|
| Weather, forecast | [MET Norway](https://api.met.no/doc/TermsOfService), then [Open-Meteo](https://open-meteo.com/en/terms), then IPFS (below) | the place, to a kilometre |
| Official warnings | in the US the [National Weather Service](https://www.weather.gov/documentation/services-web-api); elsewhere the list of the [World Meteorological Organization](https://severeweather.wmo.int/note.html) | US: the place, to a kilometre. Elsewhere nothing: the whole list is fetched and searched on your device |
| Towns, under the names people have for them in any language | a list on your device ([GeoNames](https://www.geonames.org/), CC BY 4.0) | nothing |
| Addresses, shops, what is near | [Photon](https://photon.komoot.io), then [Nominatim](https://operations.osmfoundation.org/policies/nominatim/) | the words of the search, and roughly where you are (10 km); for "what is near" the place |
| Ways by car, bicycle, on foot | [Valhalla and OSRM of FOSSGIS](https://www.fossgis.de/arbeitsgruppen/osm-server/nutzungsbedingungen/) | start and end |
| Trains and buses | [Transitous](https://transitous.org) | start, end and time |
| Web search | [Mwmbl](https://mwmbl.org), and Wikipedia in your language | the words of the search |
| Reading a page | the site itself | the address of the page |
| News | BBC News, Deutsche Welle, tagesschau, ANSA | that somebody reads their feed |
| Reminders, timers | nobody: your device | nothing |

**None of them is asked just because CIRIS runs:** not at a start, and not to keep the assistant informed while it thinks.
They are asked when the assistant uses the tool for something you want, or when you press Refresh on "Around you".

**At setup, weather and directions start switched on.** Web search does so only if your assistant runs on the CIRIS
services; with an AI provider of your own you switch it on yourself. Setup says for each whom it asks and what is sent.

Each request says that a CIRIS program asks, never who you are. There is no cookie, no account and no e-mail address in it.
Like every connection it shows the address of your network.

**The assistant itself is told where you live,** if you gave a place at setup: the town, where it lies and its time
zone. It needs that to answer "what is the weather" without asking where. So the AI provider you chose sees the place
with your questions, like everything else the assistant is told. The services in the table get it only when a tool is
used. Without a place, the assistant asks where when it matters.

Most of these services are run by volunteers or public institutions for everybody. The assistant asks them one question
after the other where they want that, keeps their answers as long as they allow, and leaves them alone for a while when
they refuse. **Open-Meteo and Transitous don't allow commercial use, and FOSSGIS only where its servers are no substantial
part of the offer**: whoever runs CIRIS for a business names servers of their own or switches these off.

An error on the map can be reported, or put right, at [openstreetmap.org/fixthemap](https://www.openstreetmap.org/fixthemap).
Transitous names the timetables it is made of at [transitous.org/sources](https://transitous.org/sources/).

## Services of your own

Write their addresses into `open_services.json` in the CIRIS home (or into the variable `CIRIS_OPEN_SERVICES`, as the same
JSON). An empty address switches a service off.

```json
{
  "searxng": "http://192.168.1.10:8888",
  "photon": "https://photon.example.org",
  "osrm": ""
}
```

Names: `met_norway`, `open_meteo`, `wmo_warnings`, `nws`, `photon`, `nominatim`, `valhalla`, `osrm`, `transitous`, `mwmbl`,
`wikipedia`, `searxng`, `yacy`, `bbc_news`, `dw`, `tagesschau`, `ansa`, `ipfs`. An address has to be encrypted (`https`), or
lie on this device or in its own network.

- **SearXNG** asks many search engines at once. Its own settings have to allow JSON (`search: formats: [html, json]`).
- **YaCy** is a search engine without a middle: the index is shared by everybody who runs a peer. Name your own peer,
  usually `http://127.0.0.1:8090`.

Either is asked first once it is named.

## The weather from IPFS

The European weather centre's forecast is also kept on IPFS, by [dClimate](https://www.dclimate.net). A block there is named
by the hash of what is in it, and the assistant checks that, so it doesn't matter who hands it out: any gateway will do, or
a node of your own (`"ipfs": "http://127.0.0.1:8080"`). Only the name of the newest forecast comes from dClimate's list.

It needs two libraries that CIRIS doesn't bring along: `pip install "ciris-agent[ipfs]"`. It is asked when nobody else
answers; `CIRIS_WEATHER_SOURCE=ipfs` asks it first.

## Units

°F and miles for people in the United States, °C and kilometres nearly everywhere else, after where you live. The settings
of the weather tool, or `CIRIS_WEATHER_UNITS=metric` / `imperial`, change it.

## Testing them

`python -m tools.qa_runner free_tools` uses every tool in a chat, with the services stood in for on this machine.
