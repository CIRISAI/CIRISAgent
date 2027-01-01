"""A page is read from the open internet, and from nowhere else, wherever a link or a redirect leads."""

import asyncio
import json
import socket
import ssl
from pathlib import Path
from typing import Any, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_engine.logic.utils import safe_fetch
from ciris_engine.logic.utils.safe_fetch import NotFetched, PublicOnly, ask, fetch, fetch_file, is_public
from tests.fixtures.certificates import self_signed
from tests.fixtures.site import INSIDE, Site, site  # noqa: F401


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


async def test_a_page_is_read_and_nobody_is_told_who_reads_it(site: Site) -> None:
    found = await fetch(str(site.make_url("/page")), language="sw")
    assert (found.body, found.kind, found.charset, found.cut) == (b"<p>Hello</p>", "text/html", "utf-8", False)
    sent = site.asked[0]
    assert sent["User-Agent"].endswith("(+https://ciris.ai)")
    assert sent["Accept-Language"].startswith("sw")
    assert not {"Cookie", "Authorization", "Referer"} & set(sent)


async def test_a_redirect_is_followed_and_looked_at_like_the_first_address(site: Site) -> None:
    found = await fetch(site.leading_to("/page"))
    assert found.url == site.at("/page")
    for inside in (site.neighbour, *INSIDE):
        leads_inside = site.leading_to(inside)
        with pytest.raises(NotFetched, match="in its own network|isn't an address"):
            await fetch(leads_inside)
    assert site.visits == []
    round_and_round = site.at("/round")
    with pytest.raises(NotFetched, match="never arrives"):
        await fetch(round_and_round)


@pytest.mark.parametrize("url", [*(i for i in INSIDE if i.startswith("http")), "http://0x7f.1:1/"])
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


async def test_no_more_is_read_than_was_asked_for(site: Site) -> None:
    found = await fetch(str(site.make_url("/endless")), most_bytes=100_000)
    assert len(found.body) == 100_000
    assert found.cut


async def test_a_site_that_never_answers(site: Site) -> None:
    slow = str(site.make_url("/slow"))
    with pytest.raises(NotFetched, match="in time"):
        await fetch(slow, timeout=0.2)


@pytest.mark.parametrize("code,said", [(404, "no such page"), (403, "to programs"), (401, "signed in"), (500, "fault")])
async def test_what_the_site_answered_is_said(site: Site, code: int, said: str) -> None:
    answers_with_the_code = site.at(f"/status/{code}")
    with pytest.raises(NotFetched, match=said):
        await fetch(answers_with_the_code)
    answer = await ask("GET", answers_with_the_code)
    assert (answer.status, answer.text) == (code, "in the site's own words"), "who asks for it gets it as it is"


async def test_a_whole_file_or_none(site: Site) -> None:
    assert await fetch_file(site.at("/file/1000"), most_bytes=1000) == b"x" * 1000
    too_large = site.at("/file/1001")
    with pytest.raises(NotFetched, match="larger than 1000 bytes"):
        await fetch_file(too_large, most_bytes=1000)


@pytest.mark.parametrize(
    "method,status,then",
    [
        ("POST", 302, ("GET", "")),
        ("POST", 303, ("GET", "")),
        ("PUT", 303, ("GET", "")),
        ("PUT", 302, ("PUT", '{"a": 1}')),
        ("POST", 307, ("POST", '{"a": 1}')),
        ("POST", 308, ("POST", '{"a": 1}')),
    ],
)
async def test_what_is_sent_on_after_a_redirect(site: Site, method: str, status: int, then: Any) -> None:
    answer = await ask(method, site.leading_to("/echo", status), json={"a": 1})
    said = json.loads(answer.text)
    assert (said["method"], said["sent"]) == then


async def test_one_name_for_the_program_that_asks(site: Site) -> None:
    assert json.loads((await ask("GET", site.at("/echo"))).text)["agent"][0].startswith("CIRIS/")
    assert json.loads((await ask("GET", site.at("/echo"), headers={"user-agent": "mine"})).text)["agent"] == ["mine"]


async def test_a_certificate_that_nobody_has_signed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """aiohttp's error for it names itself a connection error and has none of its parts."""
    monkeypatch.setattr(safe_fetch, "_checked", lambda url: url)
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
