"""A site on this device that counts as one on the internet, and a neighbour beside it that doesn't and must never be
asked for anything."""

import asyncio
from typing import AsyncIterator, Dict, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_engine.logic.utils import safe_fetch

#: Where a link must never lead: this device, the network beside it, what a rented server asks about itself, a file.
#: Nobody is at any of them on the machine of whoever runs the tests, so that a test that fails disturbs nothing.
INSIDE = (
    "http://127.0.0.1:1/",
    "http://localhost:1/",
    "http://[::1]:1/",
    "http://192.168.255.254:1/",
    "http://10.255.255.254:1/",
    "http://169.254.169.254:1/latest/meta-data/",
    "http://100.100.100.200:1/latest/meta-data/",
    "file:///etc/hostname",
    "gopher://127.0.0.1:1/_",
)


class Site(TestServer):
    asked: List[Dict[str, str]]
    #: The neighbour's address, and every visit it had
    neighbour: str
    visits: List[str]

    def at(self, path: str) -> str:
        return str(self.make_url(path))

    def leading_to(self, url: str, status: int = 302) -> str:
        return f"{self.at('/to')}?status={status}&url={url}"


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Site]:
    asked: List[Dict[str, str]] = []

    async def page(request: web.Request) -> web.Response:
        asked.append(dict(request.headers))
        return web.Response(text="<p>Hello</p>", content_type="text/html")

    async def to(request: web.Request) -> web.Response:
        return web.Response(status=int(request.query.get("status", 302)), headers={"Location": request.query["url"]})

    async def round_and_round(request: web.Request) -> web.Response:
        raise web.HTTPFound("/round")

    async def endless(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/plain"})
        await response.prepare(request)
        while True:
            await response.write(b"x" * 65536)

    async def slow(request: web.Request) -> web.Response:
        await asyncio.sleep(30)
        return web.Response()

    async def status(request: web.Request) -> web.Response:
        return web.Response(status=int(request.match_info["code"]), text="in the site's own words")

    async def file(request: web.Request) -> web.Response:
        return web.Response(body=b"x" * int(request.match_info["size"]), content_type="application/octet-stream")

    async def echo(request: web.Request) -> web.Response:
        """What arrived here, said back."""
        said = {"method": request.method, "sent": await request.text(), "agent": request.headers.getall("User-Agent")}
        return web.json_response({**said, "kind": request.content_type})

    app = web.Application()
    app.add_routes([web.get("/page", page), web.route("*", "/to", to), web.get("/round", round_and_round)])
    app.add_routes([web.get("/endless", endless), web.get("/slow", slow), web.get("/status/{code}", status)])
    app.add_routes([web.get("/file/{size}", file), web.route("*", "/echo", echo)])
    server = Site(app, host="127.0.0.1")
    await server.start_server()
    server.asked, server.visits = asked, []

    async def visited(request: web.Request) -> web.Response:
        server.visits.append(f"{request.method} {request.path}")
        return web.Response(text="what nobody outside should read")

    beside = web.Application()
    beside.add_routes([web.route("*", "/{any:.*}", visited)])
    neighbour = TestServer(beside, host="127.0.0.1")
    await neighbour.start_server()
    server.neighbour = str(neighbour.make_url("/inside"))
    # Only the site itself, by its port: the rest of this device is refused here as everywhere.
    checked, here = safe_fetch._checked, f"http://127.0.0.1:{server.port}/"
    monkeypatch.setattr(safe_fetch, "_checked", lambda url: url if url.startswith(here) else checked(url))
    yield server
    await server.close()
    await neighbour.close()
