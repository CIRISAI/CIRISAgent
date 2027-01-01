"""A picture or a document that comes with a message is an address somebody else chose, and it is read before anybody has
thought about the message. A tool's address is the model's. Each reader takes it from the open internet and from nowhere
else, also when a redirect leads on (#941)."""

from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional

import pytest

from ciris_engine.logic.adapters.api.api_document import APIDocumentHelper
from ciris_engine.logic.adapters.api.api_tools import APIToolService
from ciris_engine.logic.adapters.api.api_vision import APIVisionHelper
from ciris_engine.logic.adapters.document_parser import DocumentParser
from tests.fixtures.site import INSIDE, Site, site  # noqa: F401

Reader = Callable[[str], Awaitable[Optional[int]]]


async def _document(url: str) -> Optional[int]:
    found = await DocumentParser()._download_file(url)
    return None if found is None else len(found)


async def _document_of_the_api(url: str) -> Optional[int]:
    found = await APIDocumentHelper()._download_document(url)
    return None if found is None else len(found)


async def _picture(url: str) -> Optional[int]:
    found = await APIVisionHelper(max_image_size=1024 * 1024).url_to_image_content(url)
    return None if found is None else found.size_bytes


async def _picture_of_a_message(url: str) -> Optional[int]:
    attachment = SimpleNamespace(url=url, filename="cat.png", size=1000, content_type="image/png")
    found = await APIVisionHelper(max_image_size=1024 * 1024).attachment_to_image_content(attachment)
    return None if found is None else found.size_bytes


@pytest.fixture(params=[_document, _document_of_the_api, _picture, _picture_of_a_message], ids=lambda f: f.__name__)
def read(request: pytest.FixtureRequest) -> Reader:
    reader: Reader = request.param
    return reader


async def test_it_is_read_also_after_a_redirect(read: Reader, site: Site) -> None:
    assert await read(site.at("/file/5000")) == 5000
    assert await read(site.leading_to("/file/5000")) == 5000


async def test_it_is_never_read_from_this_device_or_beside_it(read: Reader, site: Site) -> None:
    for inside in (site.neighbour, *INSIDE):
        assert await read(inside) is None
        assert await read(site.leading_to(inside)) is None
    assert site.visits == []


async def test_it_is_not_read_when_it_is_too_large_or_not_there(read: Reader, site: Site) -> None:
    assert await read(site.at("/file/1048576")) == 1048576
    assert await read(site.at("/file/1048577")) is None, "whatever its sender said about its size"
    assert await read(site.at("/status/404")) is None


@pytest.mark.parametrize("tool", ["curl", "http_get", "http_post"])
async def test_a_tool_asks_nobody_on_this_device_or_beside_it(tool: str, site: Site) -> None:
    ask = APIToolService()._tools[tool]
    for inside in (site.neighbour, *INSIDE):
        for url in (inside, site.leading_to(inside), site.leading_to(inside, 307)):
            answer = await ask({"url": url, "data": {"a": 1}})
            assert list(answer) == ["error"]
    assert site.visits == []


async def test_a_tool_gets_what_the_site_answered(site: Site) -> None:
    curl: Any = APIToolService()._curl
    answer = await curl({"url": site.at("/echo"), "method": "POST", "data": {"a": 1}, "headers": {"X-Try": 1}})
    assert answer["status_code"] == 200
    assert answer["url"] == site.at("/echo")
    assert answer["body"]["sent"] == '{"a": 1}'
    assert (await curl({"url": site.at("/echo"), "method": "POST", "data": "as it is"}))["body"]["sent"] == "as it is"
    assert (await curl({"url": site.at("/status/404")}))["status_code"] == 404
    assert (await curl({"url": site.at("/status/404")}))["body"] == "in the site's own words"
    too_much = await curl({"url": site.at("/endless"), "timeout": 30})
    assert too_much["cut"] is True
    assert "in time" in (await curl({"url": site.at("/slow"), "timeout": 0.2}))["error"]
