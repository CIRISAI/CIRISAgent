"""The weather for any place on earth, in the units the person uses, and never a guess where nobody could look."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx
import pytest

from ciris_adapters.weather import Adapter
from ciris_adapters.weather import service as weather
from ciris_adapters.weather.service import WeatherToolService
from ciris_adapters.weather.sources import Forecast, Span, sky_of_symbol
from ciris_adapters.weather.words import Units, by_the_hour, days, moment, sun
from ciris_engine.logic.utils.places import find_towns
from ciris_engine.schemas.adapters.tools import ToolExecutionResult
from tests.fixtures.open_services import OpenAnswers

MET = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
NWS = "https://api.weather.gov/alerts/active"
WMO = "https://severeweather.wmo.int"


def hour(at: datetime, celsius: float, sky: str = "cloudy", rain: float = 0.0, wind: float = 5.0) -> Dict[str, Any]:
    now = {"air_temperature": celsius, "wind_speed": wind, "wind_from_direction": 225.0, "relative_humidity": 81.4}
    ahead = {"summary": {"symbol_code": sky}, "details": {"precipitation_amount": rain}}
    return {"time": f"{at:%Y-%m-%dT%H:%M:%SZ}", "data": {"instant": {"details": now}, "next_1_hours": ahead}}


def six_hours(at: datetime, low: float, high: float, sky: str = "cloudy", rain: float = 0.0) -> Dict[str, Any]:
    entry = hour(at, low, sky, rain)
    ahead = entry["data"].pop("next_1_hours")
    ahead["details"].update(air_temperature_min=low, air_temperature_max=high)
    return {**entry, "data": {**entry["data"], "next_6_hours": ahead}}


def this_hour() -> datetime:
    return datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


def met(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """As MET Norway answers."""
    return {"properties": {"meta": {"updated_at": "2026-12-29T01:15:40Z"}, "timeseries": entries}}


def some_days(celsius: float = 6.0) -> Dict[str, Any]:
    start = this_hour()
    near = [hour(start + timedelta(hours=i), celsius) for i in range(48)]
    later = [six_hours(start + timedelta(hours=48 + 6 * i), celsius - 2, celsius + 2) for i in range(24)]
    return met(near + later)


async def tell(tool: str, service: Optional[WeatherToolService] = None, **parameters: Any) -> ToolExecutionResult:
    return await (service or WeatherToolService()).execute_tool(f"weather:{tool}", parameters)


async def test_the_weather_now_of_a_place_by_its_name(open_answers: OpenAnswers) -> None:
    open_answers.give(MET, some_days())
    result = await tell("current", place="Nairobi")
    assert result.success
    assert result.data is not None
    now = result.data["now"]
    assert result.data["place"].startswith("Nairobi")
    assert "Kenya" in result.data["place"]
    assert (now["temperature"], now["conditions"], now["wind"]) == ("6 °C", "cloudy", "18 km/h from the south-west")
    assert now["rain"] == "none"
    assert now["humidity"] == "81%"
    assert list(result.data["next_hours"].values()) == ["6 °C, cloudy, no rain, wind 18 km/h from the south-west"] * 4
    assert "MET Norway" in result.data["source"]
    # Two decimals are a kilometre: no more about the person than the weather needs
    assert open_answers.params(MET) == [{"lat": "-1.28", "lon": "36.82"}]


async def test_the_units_are_the_persons_own_wherever_they_ask_about(
    open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_answers.give(MET, some_days())
    there = await tell("current", place="Boston")
    assert there.data is not None
    assert there.data["now"]["temperature"] == "43 °F"
    monkeypatch.setenv("CIRIS_USER_CITY", "Boston")
    at_home = await tell("current", place="Nairobi")
    assert at_home.data is not None
    assert at_home.data["now"]["temperature"] == "43 °F"
    assert at_home.data["now"]["wind"] == "11 mph from the south-west"
    monkeypatch.setenv("CIRIS_WEATHER_UNITS", "metric")
    chosen = await tell("current", place="Nairobi")
    assert chosen.data is not None
    assert chosen.data["now"]["temperature"] == "6 °C"


async def test_somebody_else_is_asked_when_the_first_does_not_answer(open_answers: OpenAnswers) -> None:
    open_answers.give(MET, status=503)
    times = [f"{this_hour() + timedelta(hours=i):%Y-%m-%dT%H:%M}" for i in range(-3, 48)]
    values = {
        "temperature_2m": 21.4, "relative_humidity_2m": 40, "precipitation": 0.4, "precipitation_probability": 35,
        "weather_code": 80, "wind_speed_10m": 2.0, "wind_gusts_10m": 9.0, "wind_direction_10m": 90,
    }  # fmt: skip
    open_answers.give(OPEN_METEO, {"hourly": {"time": times, **{k: [v] * len(times) for k, v in values.items()}}})
    result = await tell("current", place="Nairobi")
    assert result.data is not None
    assert "Open-Meteo" in result.data["source"]
    assert result.data["now"] == {
        "temperature": "21 °C",
        "conditions": "light rain showers",
        "wind": "7 km/h from the east, gusts up to 32 km/h",
        "humidity": "40%",
        "rain": "0.4 mm",
        "chance_of_rain": "35%",
    }
    line = "21 °C, light rain showers, 0.4 mm (chance 35%), wind 7 km/h from the east, gusts up to 32 km/h"
    assert set(result.data["next_hours"].values()) == {line}


async def test_nobody_answers(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(weather, "ipfs_is_ready", lambda: False)
    result = await tell("current", place="Nairobi")
    assert not result.success
    assert result.data is None
    assert result.error == "MET Norway can't be reached"


async def test_the_person_chooses_whom_to_ask_first(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_WEATHER_SOURCE", "open_meteo")
    open_answers.give(MET, some_days())
    result = await tell("current", place="Nairobi")
    assert result.success
    assert [httpx.URL(url).host for url in open_answers.questions()] == [
        "api.open-meteo.com",
        "api.met.no",
    ]


async def test_the_next_days(open_answers: OpenAnswers) -> None:
    open_answers.give(MET, some_days())
    result = await tell("forecast", place="Nairobi", days=5)
    assert result.data is not None
    told = result.data["days"]
    assert len(told) == 5
    assert told[0]["day"].endswith("(today)")
    assert told[1]["day"].endswith("(tomorrow)")
    assert (told[4]["low"], told[4]["high"]) == ("4 °C", "8 °C")
    # On the equator the sun rises about half past six all year round
    assert told[1]["sunrise"].startswith("06:")
    assert told[1]["sunset"].startswith("18:")
    tomorrow = told[1]["day"].split()[1]
    hourly = await tell("forecast", place="Nairobi", by_hour=tomorrow)
    assert hourly.data is not None
    assert len(hourly.data["days"]) == 3
    assert list(hourly.data["hours"]) == [f"{hour:02}:00" for hour in range(24)]
    far_off = await tell("forecast", place="Nairobi", by_hour="2199-01-01")
    assert far_off.data is not None
    assert far_off.data["hours"] == "The forecast doesn't reach 2199-01-01"


@pytest.mark.parametrize("asked,told", [(0, 1), (99, 8), ("two", 3), ("2", 2), (None, 3)])
async def test_a_number_of_days_that_is_none(open_answers: OpenAnswers, asked: Any, told: int) -> None:
    open_answers.give(MET, some_days())
    result = await tell("forecast", place="Nairobi", days=asked)
    assert result.data is not None
    assert told <= len(result.data["days"]) <= told + 1


async def test_a_name_that_several_places_have(open_answers: OpenAnswers) -> None:
    open_answers.give(MET, some_days())
    result = await tell("current", place="Springfield")
    assert result.data is not None
    assert len(result.data["others_of_that_name"]) == 3


async def test_no_place_and_nobody_knows_where_the_person_lives(open_answers: OpenAnswers) -> None:
    result = await tell("current")
    assert not result.success
    assert "Which place is meant?" in str(result.error)
    assert "weather:my_location" not in await WeatherToolService().get_available_tools()


async def test_the_weather_at_home(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    open_answers.give(MET, some_days())
    service = WeatherToolService()
    monkeypatch.setenv("CIRIS_USER_CITY", "Nairobi")
    assert service.refresh_location()
    assert not service.refresh_location()
    info = await service.get_tool_info("weather:my_location")
    assert info is not None
    assert info.context_enrichment
    assert "Nairobi" in info.description
    assert info.context_enrichment_params is not None
    assert info.context_enrichment_params["_when_asked"] is True
    result = await tell("my_location", service)
    assert result.data is not None
    assert result.data["place"].startswith("Nairobi")
    left_out = await tell("current", service)
    assert left_out.data is not None
    assert left_out.data["place"].startswith("Nairobi")


async def test_nobody_waits_long_for_the_weather_at_home(
    open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app shows it, and the thoughts after that have it. A network that is gone, or that hangs, costs a line, in
    words for a person, and no error."""
    monkeypatch.setenv("CIRIS_USER_CITY", "Nairobi")
    monkeypatch.setattr(weather, "ipfs_is_ready", lambda: False)
    gone = await tell("my_location")
    assert gone.success
    assert gone.data is not None
    assert gone.data["place"].startswith("Nairobi")
    assert gone.data["weather"] == "Not known at the moment: MET Norway can't be reached. Asking again later may help."
    monkeypatch.setattr(weather, "_FOR_THE_CONTEXT", 0.05)

    async def never(place: Any) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setitem(weather._SOURCES, "met_norway", never)
    hanging = await tell("my_location")
    assert hanging.data is not None
    assert "nobody answered in time" in hanging.data["weather"]
    assert not (await tell("current", place="Xyzzyqqq")).success, "somebody who asks is told that it failed"


def test_an_hour_has_a_name_of_its_own() -> None:
    zone, units = ZoneInfo("Europe/Berlin"), Units()
    start = datetime(2026, 10, 24, 22, tzinfo=timezone.utc)
    spans = [Span(at=start + timedelta(hours=i), hours=1, temperature=5.0) for i in range(4)]
    spans.append(Span(at=start + timedelta(hours=23), hours=6, temperature=5.0))
    # Summer time ends in that night: 02:00 comes twice.
    names = ["00:00", "01:00", "02:00", "02:00 once more", "22:00 to 04:00"]
    assert list(by_the_hour(spans, zone, units, date(2026, 10, 25))) == names
    assert list(by_the_hour(spans[:1], zone, units, date(2026, 10, 24))) == ["Sunday 00:00"]
    assert by_the_hour(spans[:1], zone, units, date(2026, 10, 25)) == {"00:00": "5 °C, no rain"}


# --- Warnings ---------------------------------------------------------------------------------------------------------

SOURCES = {
    "sources": [
        {"source": {"sourceId": "sk-shmu-sk", "byLanguage": [{"name": "Slovakia: SHMU"}], "metLink": "shmu.sk"}},
        {
            "source": {
                "sourceId": "uk-metoffice-en",
                "byLanguage": [{"name": "Met Office"}],
                "metLink": "metoffice.gov.uk",
            }
        },
    ]
}


def info(language: str, event: str, area: str) -> str:
    return (
        f"<info><language>{language}</language><event>{event}</event><severity>Moderate</severity>"
        f"<onset>2026-12-28T21:00:00-00:00</onset><expires>2026-12-29T09:00:00-00:00</expires>"
        f"<headline>{event}</headline><description>{event} is expected</description>{area}</info>"
    )


def alert(area: str, event: str = "Fog") -> str:
    """As a national service writes a warning: in its own language, and in English."""
    both = info("sk", "Hmla", area) + info("en-GB", event, area)
    return f'<?xml version="1.0"?><alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">{both}</alert>'


def item(file: str, area: str = "", event: str = "Fog", hours: int = 5) -> Dict[str, Any]:
    ends = datetime.now(timezone.utc) + timedelta(hours=hours)
    said = {"event": event, "areaDesc": area, "s": 2, "expires": f"{ends:%Y-%m-%d %H:%M:%S}"}
    return {**said, ("capURL" if area else "url"): file}


def named(area: str) -> str:
    return (
        f"<area><areaDesc>{area}</areaDesc><geocode><valueName>EMMA_ID</valueName><value>SK7</value></geocode></area>"
    )


SQUARE = "<area><areaDesc>x</areaDesc><polygon>{}</polygon></area>"


@pytest.fixture
def slovakia(open_answers: OpenAnswers) -> OpenAnswers:
    open_answers.give(f"{WMO}/json/sources.json", SOURCES)
    return open_answers


def in_force(answers: OpenAnswers, items: Dict[str, Any]) -> None:
    answers.give(f"{WMO}/json/wmo_all.json", {"items": [entry for entry, _ in items.values()]})
    for file, (_, text) in items.items():
        answers.give(f"{WMO}/v2/cap-alerts/{file}", text)


async def test_a_warning_for_the_place_itself(slovakia: OpenAnswers) -> None:
    in_force(slovakia, {
        "sk-1.xml": (item("sk-1.xml", "Bratislava"), alert(named("Bratislava"))),
        "sk-2.xml": (item("sk-2.xml", "Pezinok"), alert(named("Pezinok"))),
        "sk-3.xml": (item("sk-3.xml", "Košice", "Wind"), alert(named("Košice"))),
        "cz-1.xml": (item("cz-1.xml", "Bratislava"), alert(named("Bratislava"))),
    })  # fmt: skip
    result = await tell("alerts", place="Bratislava")
    assert result.data is not None
    assert result.data["result"].startswith("1 official warning in force here. 1 for the region or a district close by")
    assert [w["event"] for w in result.data["warnings"]] == ["Fog"]  # in English, not "Hmla"
    assert [w["area"] for w in result.data["maybe_here"]] == ["Pezinok"]
    assert result.data["elsewhere_in_the_country"] == {"count": 1, "some_of_them": ["Wind: Košice"]}
    assert result.data["has_the_last_word"] == "shmu.sk"


async def test_a_warning_in_the_persons_language(slovakia: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_adapters.weather import alerts

    monkeypatch.setattr(alerts, "get_preferred_language", lambda: "sk")
    in_force(slovakia, {"sk-1.xml": (item("sk-1.xml", "Bratislava"), alert(named("Bratislava")))})
    result = await tell("alerts", place="Bratislava")
    assert result.data is not None
    assert result.data["warnings"][0]["event"] == "Hmla"


async def test_an_area_that_is_drawn(slovakia: OpenAnswers) -> None:
    around = SQUARE.format("48.0,17.0 48.0,17.3 48.3,17.3 48.3,17.0 48.0,17.0")
    away = SQUARE.format("48.6,21.0 48.6,21.5 48.9,21.5 48.9,21.0 48.6,21.0")
    circle = "<area><areaDesc>x</areaDesc><circle>48.15,17.1 20</circle></area>"
    in_force(slovakia, {
        "sk-1.xml": (item("sk-1.xml", event="Storm"), alert(around, "Storm")),
        "sk-2.xml": (item("sk-2.xml", event="Hail"), alert(away, "Hail")),
        "sk-3.xml": (item("sk-3.xml", event="Ice"), alert(circle, "Ice")),
        "sk-4.xml": (item("sk-4.xml", event="Smog"), alert("", "Smog")),
    })  # fmt: skip
    result = await tell("alerts", place="Bratislava")
    assert result.data is not None
    assert [w["event"] for w in result.data["warnings"]] == ["Storm", "Ice"]
    assert result.data["elsewhere_in_the_country"] == {"count": 1, "some_of_them": ["Hail: 1 area"]}
    assert result.data["not_known_whether_here"].startswith("1 more in Slovakia")


async def test_none_in_force(slovakia: OpenAnswers) -> None:
    in_force(slovakia, {"sk-1.xml": (item("sk-1.xml", "Bratislava", hours=-1), alert(named("Bratislava")))})
    result = await tell("alerts", place="Bratislava")
    assert result.data is not None
    assert result.data["result"].startswith("No warning for this place in the World Met")
    assert "SHMU" in result.data["result"]
    assert "warnings" not in result.data
    britain = await tell("alerts", place="London")
    assert britain.data is not None
    assert "Met Office" in britain.data["result"]


@pytest.mark.parametrize("place", ["Pyongyang", "Bratislava"])
async def test_nobody_could_look_is_never_told_as_no_warning(open_answers: OpenAnswers, place: str) -> None:
    """North Korea isn't in the list, and for Slovakia the list itself can't be had."""
    open_answers.give(f"{WMO}/json/sources.json", SOURCES)
    result = await tell("alerts", place=place)
    assert result.data is not None
    assert set(result.data) == {"place", "result"}
    assert result.data["result"].startswith("It could not be looked up whether a warning is in force")
    assert "No warning" not in json.dumps(result.data)


async def test_in_the_united_states_their_own_service_is_asked(open_answers: OpenAnswers) -> None:
    told = {"event": "Flood Watch", "severity": "Severe", "areaDesc": "Suffolk", "onset": "2026-12-28T22:28:00-05:00"}
    open_answers.give(NWS, {"features": [{"properties": {**told, "description": "Rain", "instruction": None}}]})
    result = await tell("alerts", place="Boston")
    assert result.data is not None
    assert result.data["result"] == "1 official warning in force here."
    assert result.data["warnings"][0]["event"] == "Flood Watch"
    assert open_answers.params(NWS) == [{"point": "42.36,-71.06"}]


async def test_a_warning_with_a_document_type_is_not_opened(slovakia: OpenAnswers) -> None:
    """Entities that blow up while they are read are declared in one."""
    bomb = '<!DOCTYPE alert [<!ENTITY a "aaaa">]>' + alert(named("Bratislava")).split("?>")[1]
    in_force(slovakia, {"sk-1.xml": (item("sk-1.xml", "Bratislava"), bomb)})
    result = await tell("alerts", place="Bratislava")
    assert result.data is not None
    assert result.data["warnings"][0]["event"] == "Fog"  # from the list, not the file


# --- Words ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "symbol,sky",
    [
        ("clearsky_day", "clear"),
        ("partlycloudy_night", "partly cloudy"),
        ("lightrainshowersandthunder_day", "light rain showers and thunder"),
        ("lightssleetshowersandthunder_day", "light sleet showers and thunder"),  # their spelling
        ("heavysnow", "heavy snow"),
        ("rain", "rain"),
    ],
)
def test_the_sky_in_words(symbol: str, sky: str) -> None:
    assert sky_of_symbol(symbol) == sky


def test_a_day_is_the_day_there_and_remembered_for_its_worst_hour() -> None:
    tokyo = find_towns("Tokyo")[0]
    start = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)  # midnight in Tokyo, and still the 28th in London
    skies = {7: "rain", 9: "heavy rain showers"}
    spans = [
        Span(at=start + timedelta(hours=i), temperature=i, rain=i == 7, sky=skies.get(i, "clear")) for i in range(24)
    ]
    forecast = Forecast(spans=spans, source="x", credit="x", made_at=start)
    told = days(forecast, tokyo, Units(), 3, now=start)
    assert len(told) == 1
    assert told[0].day == "Tuesday 2026-12-29 (today)"
    assert (told[0].low, told[0].high, told[0].rain) == ("0 °C", "23 °C", "1.0 mm")
    assert told[0].conditions == {
        "night": "clear", "morning": "heavy rain showers", "afternoon": "clear", "evening": "clear"
    }  # fmt: skip


def test_no_minus_zero_and_rain_in_inches() -> None:
    span = Span(at=this_hour(), temperature=-0.3, rain=12.7, wind=0.2, wind_from=10)
    assert moment(span, timezone.utc, Units()).temperature == "0 °C"
    american = moment(span, timezone.utc, Units(fahrenheit=True, miles=True))
    assert (american.temperature, american.rain, american.wind) == ("31 °F", "0.50 inches", "0 mph")


def test_sunrise_and_sunset() -> None:
    from datetime import date

    rise, set_ = sun(date(2026, 12, 29), 52.52, 13.41)  # Berlin: 08:17 and 15:59
    assert rise is not None
    assert set_ is not None
    assert abs((rise - datetime(2026, 12, 29, 7, 17, tzinfo=timezone.utc)).total_seconds()) < 180
    assert abs((set_ - datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)).total_seconds()) < 180
    assert sun(date(2026, 12, 29), 69.65, 18.96) == (None, None)  # Tromsø has no sun then


async def test_the_adapter_and_what_can_be_set(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_adapters.weather.configurable import WeatherConfigurableAdapter

    adapter = Adapter(runtime=None)
    assert [r.provider for r in adapter.get_services_to_register()] == [adapter.weather_service]
    assert not await adapter.weather_service.is_healthy()
    await adapter.start()
    assert await adapter.weather_service.is_healthy()
    await adapter.stop()
    assert not await adapter.weather_service.is_healthy()
    assert "user_agent" not in adapter.get_config().model_dump_json()
    choice = WeatherConfigurableAdapter()
    assert (await choice.validate_config({}))[0]
    assert not (await choice.validate_config({"units": "kelvin"}))[0]
    monkeypatch.setenv("CIRIS_WEATHER_UNITS", "metric")
    assert await choice.apply_config({"units": "imperial"})
    assert adapter.get_config().settings["units"] == "imperial"
