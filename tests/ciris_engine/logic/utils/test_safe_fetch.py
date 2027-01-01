"""A page is read from the open internet, and from nowhere else, wherever a link or a redirect leads."""

import asyncio
import socket
import ssl
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_engine.logic.utils import safe_fetch
from ciris_engine.logic.utils.safe_fetch import NotFetched, PublicOnly, fetch, is_public
from tests.fixtures.certificates import self_signed


@pytest.mark.parametrize(
    "address,public",
    [
        ("8.8.8.8", True),
        ("2001:4860:4860::8888", True),
        ("64:ff9b::808:808", True),  # 8.8.8.8, as a phone network without IPv4 says it
        ("64:ff9b::7f00:1", False),
        ("::ffff:127.0.0.1", False),
        ("2002:7f00:1::", False),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("192.168.1.1", False),
        ("100.64.0.1", False),  # a provider's, and Tailscale's
        ("169.254.169.254", False),
        ("fe80::1%eth0", False),
        ("fd00::1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
    ],
)
def test_which_addresses_are_the_open_internet(address: str, public: bool) -> None:
    assert is_public(address) is public


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TestServer]:
    """A site on this device that counts as one on the internet, and beside it "localhost", which doesn't."""
    asked: List[Dict[str, str]] = []

    async def page(request: web.Request) -> web.Response:
        asked.append(dict(request.headers))
        return web.Response(text="<p>Hello</p>", content_type="text/html")

    async def to(request: web.Request) -> web.Response:
        raise web.HTTPFound(request.query["url"])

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
        return web.Response(status=int(request.match_info["code"]))

    app = web.Application()
    app.add_routes([web.get("/page", page), web.get("/to", to), web.get("/round", round_and_round)])
    app.add_routes([web.get("/endless", endless), web.get("/slow", slow), web.get("/status/{code}", status)])
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    server.asked = asked  # type: ignore[attr-defined]
    really = safe_fetch.is_public
    monkeypatch.setattr(safe_fetch, "is_public", lambda address: address == "127.0.0.1" or really(address))
    yield server
    await server.close()


async def test_a_page_is_read_and_nobody_is_told_who_reads_it(site: TestServer) -> None:
    found = await fetch(str(site.make_url("/page")), language="sw")
    assert (found.body, found.kind, found.charset, found.cut) == (b"<p>Hello</p>", "text/html", "utf-8", False)
    sent: Dict[str, str] = site.asked[0]  # type: ignore[attr-defined]
    assert sent["User-Agent"].endswith("(+https://ciris.ai)")
    assert sent["Accept-Language"].startswith("sw")
    assert not {"Cookie", "Authorization", "Referer"} & set(sent)


async def test_a_redirect_is_followed_and_looked_at_like_the_first_address(site: TestServer) -> None:
    here = str(site.make_url("/to"))
    found = await fetch(f"{here}?url=/page")
    assert found.url == str(site.make_url("/page"))
    for inside in (
        "http://192.168.1.1/",
        "http://[::1]:4243/v1/",
        "http://169.254.169.254/latest/",
        "file:///etc/passwd",
    ):
        with pytest.raises(NotFetched):
            await fetch(f"{here}?url={inside}")
    round_and_round = str(site.make_url("/round"))
    with pytest.raises(NotFetched, match="never arrives"):
        await fetch(round_and_round)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:4243/", "http://localhost:4243/", "http://[::1]/", "http://0x7f.1/", "http://10.0.0.1/x"],
)
async def test_nothing_on_this_device_or_beside_it_is_read(url: str) -> None:
    with pytest.raises(NotFetched, match="on this device or in its own network"):
        await fetch(url)


@pytest.mark.parametrize("url", ["", "ftp://example.org/x", "javascript:alert(1)", "https://", "http://[::1", "/page"])
async def test_what_is_no_address_of_a_page(url: str) -> None:
    with pytest.raises(NotFetched, match="isn't an address of a web page"):
        await fetch(url)


async def test_a_name_that_leads_inside_is_refused_when_it_is_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    """One public address among them doesn't help: whoever answers for the name chooses which one is used."""
    said: List[Any] = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80)),
    ]

    async def resolved(*_: Any, **__: Any) -> List[Any]:
        return said

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolved)
    public_only = PublicOnly()
    with pytest.raises(OSError):
        await public_only.resolve("rebinding.example", 80)
    del said[1]
    assert [entry["host"] for entry in await PublicOnly().resolve("fine.example", 80)] == ["93.184.216.34"]


async def test_no_more_is_read_than_was_asked_for(site: TestServer) -> None:
    found = await fetch(str(site.make_url("/endless")), most_bytes=100_000)
    assert len(found.body) == 100_000
    assert found.cut


async def test_a_site_that_never_answers(site: TestServer) -> None:
    slow = str(site.make_url("/slow"))
    with pytest.raises(NotFetched, match="in time"):
        await fetch(slow, timeout=0.2)


@pytest.mark.parametrize("code,said", [(404, "no such page"), (403, "to programs"), (401, "signed in"), (500, "fault")])
async def test_what_the_site_answered_is_said(site: TestServer, code: int, said: str) -> None:
    answers_with_the_code = str(site.make_url(f"/status/{code}"))
    with pytest.raises(NotFetched, match=said):
        await fetch(answers_with_the_code)


async def test_a_certificate_that_nobody_has_signed(site: TestServer, tmp_path: Path) -> None:
    """aiohttp's error for it names itself a connection error and has none of its parts."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*self_signed(tmp_path))
    app = web.Application()
    server = TestServer(app, host="127.0.0.1", scheme="https")
    await server.start_server(ssl=context)
    try:
        unsigned = str(server.make_url("/"))
        with pytest.raises(NotFetched, match="can't be reached"):
            await fetch(unsigned)
    finally:
        await server.close()


async def test_nobody_there() -> None:
    with pytest.raises(NotFetched):
        await fetch("https://nobody.invalid/")
