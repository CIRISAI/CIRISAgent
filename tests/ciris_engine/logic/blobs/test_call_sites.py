"""Every stranger-bytes call site goes through the blob gate, and a refusal is said, not dropped.

Drives the REAL Discord observer, vision helper and document parser; only the network fetch is faked.
"""

from types import SimpleNamespace
from typing import Dict
from unittest.mock import AsyncMock, patch

import pytest

from ciris_engine.logic.adapters.discord.discord_observer import DiscordObserver
from ciris_engine.schemas.runtime.messages import DiscordMessage
from tests.fixtures import blob_bytes as bb

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class _FakeResponse:
    def __init__(self, data: bytes, content_type: str) -> None:
        self.status = 200
        self.headers = {"Content-Type": content_type}
        self._data = data

    async def read(self) -> bytes:
        return self._data

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    """aiohttp.ClientSession stand-in serving fixed bytes per URL."""

    def __init__(self, served: Dict[str, bytes]) -> None:
        self._served = served

    def get(self, url: str, **_: object) -> _FakeResponse:
        return _FakeResponse(self._served[url], "application/octet-stream")

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _attachment(name: str, data: bytes, content_type: str) -> SimpleNamespace:
    return SimpleNamespace(
        filename=name, size=len(data), content_type=content_type, url=f"https://cdn.example.com/{name}"
    )


def _message(*attachments: SimpleNamespace) -> DiscordMessage:
    raw = SimpleNamespace(attachments=list(attachments), reference=None, embeds=[])
    return DiscordMessage(
        message_id="m1",
        content="look at this",
        author_id="u1",
        author_name="User",
        channel_id="c1",
        is_bot=False,
        is_dm=False,
        raw_message=raw,
    )


@pytest.fixture
def observer():
    return DiscordObserver(agent_id="test_agent", monitored_channel_ids=["c1"])


async def _enhance(observer: DiscordObserver, served: Dict[str, bytes], msg: DiscordMessage) -> DiscordMessage:
    session = _FakeSession(served)
    with (
        patch("ciris_engine.logic.adapters.base_vision.aiohttp.ClientSession", return_value=session),
        patch("ciris_engine.logic.utils.url_guard.validate_url_for_ssrf", return_value=(True, "93.184.216.34")),
        patch("ciris_engine.logic.adapters.discord.discord_observer.aload_media_policy", new=AsyncMock()),
        patch.object(observer._document_parser, "_download_file", new=AsyncMock(side_effect=lambda u: served[u])),
    ):
        return await observer._enhance_message(msg)


class TestDiscordImages:
    @pytest.mark.asyncio
    async def test_clean_png_reaches_the_model(self, observer):
        att = _attachment("cat.png", bb.png(), "image/png")
        out = await _enhance(observer, {att.url: bb.png()}, _message(att))
        assert len(out.images) == 1 and out.images[0].media_type == "image/png"

    @pytest.mark.asyncio
    async def test_polyglot_png_refused_and_said(self, observer):
        data = bb.png(trailing=bb.plain_zip())
        att = _attachment("cat.png", data, "image/png")
        out = await _enhance(observer, {att.url: data}, _message(att))
        assert out.images == []
        assert "cat.png" in out.content and "blob.polyglot" in out.content

    @pytest.mark.asyncio
    async def test_svg_labelled_image_refused(self, observer):
        data = b"<svg xmlns='http://www.w3.org/2000/svg'><script>x</script></svg>"
        att = _attachment("logo.svg", data, "image/svg+xml")
        out = await _enhance(observer, {att.url: data}, _message(att))
        assert out.images == [] and "blob.tier_c" in out.content


class TestDiscordDocuments:
    @pytest.mark.asyncio
    async def test_real_docx_extracted(self, observer):
        data = bb.docx("quarterly numbers")
        att = _attachment("q.docx", data, DOCX_TYPE)
        out = await _enhance(observer, {att.url: data}, _message(att))
        assert "quarterly numbers" in out.content

    @pytest.mark.asyncio
    async def test_zip_named_pdf_refused_and_said(self, observer):
        data = bb.plain_zip()
        att = _attachment("invoice.pdf", data, "application/pdf")
        with patch.object(observer._document_parser, "_extract_pdf_text") as pdf_parse:
            out = await _enhance(observer, {att.url: data}, _message(att))
        pdf_parse.assert_not_called()
        assert "invoice.pdf" in out.content and "blob.type_mismatch" in out.content
