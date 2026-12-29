"""
The free tools in a running agent: weather, warnings, places and ways, web, news, reminders.

Every tool is used through the whole pipeline (selection, consciences, tool gate, adapter), as somebody in a chat uses it.
The services on the internet are stood in for by a small server of this module, which answers in their formats and
writes down what it was asked: no run of ours costs volunteers anything, and none depends on their being there.

    python -m tools.qa_runner free_tools

Like `handlers` it needs a chat of its own, so it runs alone and not among the modules of the big batch.
"""

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Awaitable, Callable, Dict, List, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from rich.console import Console

from .handler_tests import HandlerTestModule

PORT = 18765
_HERE = f"http://127.0.0.1:{PORT}"
_SERVICES = (
    "met_norway", "open_meteo", "wmo_warnings", "nws", "photon", "nominatim", "valhalla", "osrm", "transitous", "mwmbl",
    "wikipedia", "bbc_news", "dw", "tagesschau", "ansa",
)  # fmt: skip


def _weather() -> Any:
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    now = {"air_temperature": 21.0, "wind_speed": 3.0, "wind_from_direction": 90.0, "relative_humidity": 55.0}
    ahead = {"summary": {"symbol_code": "partlycloudy_day"}, "details": {"precipitation_amount": 0.0}}
    hours = [
        {
            "time": f"{start + timedelta(hours=i):%Y-%m-%dT%H:%M:%SZ}",
            "data": {"instant": {"details": now}, "next_1_hours": ahead},
        }
        for i in range(60)
    ]
    return {"properties": {"meta": {"updated_at": f"{start:%Y-%m-%dT%H:%M:%SZ}"}, "timeseries": hours}}


def _place(name: str, street: str, lat: float, lon: float) -> Dict[str, Any]:
    told = {
        "name": name,
        "street": street,
        "city": "Nairobi",
        "country": "Kenya",
        "countrycode": "KE",
        "osm_value": "pharmacy",
    }
    return {"properties": told, "geometry": {"coordinates": [lon, lat]}}


def _warnings() -> Any:
    ends = datetime.now(timezone.utc) + timedelta(hours=5)
    item = {
        "event": "Fog",
        "areaDesc": "Bratislava",
        "s": 2,
        "expires": f"{ends:%Y-%m-%d %H:%M:%S}",
        "capURL": "sk-1.xml",
    }
    return {"items": [item]}


_FEED = (
    '<?xml version="1.0"?><rss version="2.0"><channel><item><title>A quiet day</title><description>Nothing happened'
    "</description><link>https://www.bbc.com/news/1</link><pubDate>Tue, 29 Dec 2026 05:00:00 GMT</pubDate></item></channel></rss>"
)
_SOURCE = {"sourceId": "sk-shmu-sk", "byLanguage": [{"name": "Slovakia: SHMU"}], "metLink": "shmu.sk"}

#: What each service answers, by the beginning of the address.
_ANSWERS: Dict[str, Callable[[], Any]] = {
    "/met_norway/locationforecast": _weather,
    "/wmo_warnings/json/sources.json": lambda: {"sources": [{"source": _SOURCE}]},
    "/wmo_warnings/json/wmo_all.json": _warnings,
    "/photon/reverse": lambda: {"features": [_place("City Pharmacy", "Moi Avenue", -1.2850, 36.8240)]},
    "/photon/api": lambda: {"features": [_place("Karen Blixen Museum", "Karen Road", -1.3519, 36.7125)]},
    "/valhalla/route": lambda: {"trip": {"summary": {"length": 484.2, "time": 29000}, "legs": [{}]}},
    "/mwmbl/api": lambda: {
        "results": [{"title": "Bread at home", "url": "https://example.org/bread", "content": "Flour"}]
    },
    "/wikipedia/w/api.php": lambda: {
        "query": {
            "pages": [
                {"index": 1, "title": "Bread", "fullurl": "https://en.wikipedia.org/wiki/Bread", "extract": "Food."}
            ]
        }
    },
    "/bbc_news/": lambda: _FEED,
}


class StandIn:
    """The services, on this machine."""

    def __init__(self) -> None:
        self.asked: List[Tuple[str, Dict[str, str]]] = []
        stand_in = self

        class Answers(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                query = {key: values[0] for key, values in parse_qs(parts.query).items()}
                stand_in.asked.append((unquote(parts.path), query))
                answer = next((a for start, a in _ANSWERS.items() if parts.path.startswith(start)), None)
                said = answer() if answer else None
                body = said.encode() if isinstance(said, str) else json.dumps(said).encode()
                self.send_response(200 if answer else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", PORT), Answers)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def of(self, service: str) -> List[Dict[str, str]]:
        return [query for path, query in self.asked if path.startswith(f"/{service}/")]

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FreeToolsTests(HandlerTestModule):
    """Each free tool, asked for in a chat."""

    SERVER_ENV = {
        "CIRIS_OPEN_SERVICES": json.dumps({service: f"{_HERE}/{service}" for service in _SERVICES}),
        "CIRIS_USER_CITY": "Nairobi",
        "CIRIS_USER_TIMEZONE": "Africa/Nairobi",
        "CIRIS_WEATHER_UNITS": "metric",
    }

    def __init__(self, client: Any, console: Console) -> None:
        super().__init__(client, console)
        transport = getattr(client, "_transport", None)
        self._url = str(getattr(transport, "base_url", None) or "http://localhost:8080").rstrip("/")
        self._headers = {"Authorization": f"Bearer {getattr(transport, 'api_key', '')}"}
        self.services = StandIn()

    async def run(self) -> List[Dict[str, Any]]:
        self.console.print("\n[bold cyan]Free tools: weather, places, web, news, reminders[/bold cyan]")
        from .filter_test_helper import FilterTestHelper

        self.sse_helper = FilterTestHelper(self._url, self._headers["Authorization"].removeprefix("Bearer "))
        self.sse_helper.start_monitoring()
        steps: List[Tuple[str, Callable[[], Awaitable[None]]]] = [
            ("the setup lists them", self._listed),
            ("the adapters load and are healthy", self._loaded),
            ("weather now", self._weather_now),
            ("weather of the next days", self._forecast),
            ("official warnings", self._alerts),
            ("a place", self._a_place),
            ("a way", self._a_way),
            ("what is near", self._near),
            ("search", self._search),
            ("no page of this device is read", self._not_inside),
            ("news", self._news),
            ("the weather at home is in the context", self._context),
            ("a reminder comes at its time", self._reminder),
            ("reminders are listed and cancelled", self._cancelled),
            ("one that is switched off is gone", self._off),
        ]
        try:
            for name, step in steps:
                try:
                    await step()
                    self._record_result(name, True)
                except Exception as error:  # noqa: BLE001 - every step is told, whatever it met
                    self._record_result(name, False, f"{type(error).__name__}: {str(error)[:300]}")
        finally:
            self.sse_helper.stop_monitoring()
            self.services.stop()
        return self.results

    # --- Asking

    async def _use(self, tool: str, expected: str) -> str:
        """Ask the agent to use a tool, and hear what it says of the result."""
        start, asked_at, heard = time.monotonic(), datetime.now(timezone.utc), ""
        await self._interact(f"$tool {tool}", timeout=60.0)
        while time.monotonic() - start < 60:
            history = await self.client.agent.get_history(limit=10)
            said = [m.content for m in history.messages if m.is_agent and m.timestamp > asked_at]
            heard = " / ".join(self._decode_mock_response(text) for text in said)
            if expected.lower() in heard.lower():  # the decoded answer is in small letters
                return heard
            await asyncio.sleep(1)
        raise AssertionError(f"{expected!r} is not in the answer: {heard[:260]}")

    def _get(self, path: str) -> Any:
        answer = requests.get(f"{self._url}{path}", headers=self._headers, timeout=30)
        answer.raise_for_status()
        return answer.json()["data"]

    # --- The steps

    async def _listed(self) -> None:
        told = requests.get(f"{self._url}/v1/setup/free-tools", timeout=30).json()["data"]["free_tools"]
        assert [tool["id"] for tool in told] == ["weather", "navigation", "web_search"], told

    async def _loaded(self) -> None:
        for adapter in ("weather", "navigation", "web_search"):
            answer = requests.post(
                f"{self._url}/v1/system/adapters/{adapter}",
                headers=self._headers,
                params={"adapter_id": f"{adapter}_qa"},
                json={"config": {"adapter_type": adapter, "enabled": True}, "auto_start": True},
                timeout=60,
            )
            assert answer.status_code == 200, f"{adapter}: {answer.status_code} {answer.text[:200]}"
        await asyncio.sleep(1)
        tools = {tool["name"] for tool in self._get("/v1/system/tools")}
        wanted = {
            "weather:current",
            "weather:alerts",
            "navigation:route",
            "navigation:nearby",
            "web:search",
            "web:read",
        }
        wanted |= {"web:news", "set_reminder", "list_reminders", "cancel_reminder", "weather:my_location"}
        assert wanted <= tools, f"missing: {sorted(wanted - tools)}"

    async def _off(self) -> None:
        answer = requests.delete(f"{self._url}/v1/system/adapters/weather_qa", headers=self._headers, timeout=60)
        assert answer.status_code == 200 and answer.json()["data"]["success"], answer.text[:200]
        left = sorted(tool["name"] for tool in self._get("/v1/system/tools") if tool["name"].startswith("weather:"))
        assert not left, f"still there: {left}"

    async def _weather_now(self) -> None:
        await self._use("weather:current place=Berlin", "21 °C")
        assert {"lat": "52.52", "lon": "13.41"} in self.services.of(
            "met_norway"
        ), "a kilometre is enough for the weather"

    async def _forecast(self) -> None:
        await self._use("weather:forecast place=Berlin days=2", "(today)")

    async def _alerts(self) -> None:
        await self._use("weather:alerts place=Bratislava", "1 official warning in force here")

    async def _a_place(self) -> None:
        await self._use('navigation:geocode location="Karen Blixen Museum"', "Karen Road")

    async def _a_way(self) -> None:
        await self._use("navigation:route end=Mombasa", "484 km")

    async def _near(self) -> None:
        await self._use("navigation:nearby what=pharmacy", "City Pharmacy")

    async def _search(self) -> None:
        await self._use('web:search query="bread"', "https://example.org/bread")

    async def _not_inside(self) -> None:
        before = len(self.services.asked)
        await self._interact(f"$tool web:read url={_HERE}/secret", timeout=60.0)
        assert "/secret" not in [path for path, _ in self.services.asked[before:]], "a page of this device was read"

    async def _news(self) -> None:
        await self._use("web:news", "A quiet day")

    async def _context(self) -> None:
        """Nobody asked for the weather in Nairobi, where the person lives."""
        at_home = [q for q in self.services.of("met_norway") if q.get("lat") == "-1.28"]
        assert at_home, f"asked were {self.services.of('met_norway')[:3]}"

    async def _reminder(self) -> None:
        await self._use('set_reminder text="call the dentist" in_minutes=0.2', "call the dentist")
        start, before = time.monotonic(), datetime.now(timezone.utc)
        while time.monotonic() - start < 60:
            history = await self.client.agent.get_history(limit=10)
            if any(m.is_agent and m.timestamp > before + timedelta(seconds=5) for m in history.messages):
                return
            await asyncio.sleep(1)
        raise AssertionError("no message came")

    async def _cancelled(self) -> None:
        await self._use('set_reminder text="water the plants" at=09:00 repeat=daily', "every day")
        await self._use("list_reminders", "water the plants")
        await self._use('cancel_reminder which="plants"', "water the plants")
        await self._use("list_reminders", "None is open")
