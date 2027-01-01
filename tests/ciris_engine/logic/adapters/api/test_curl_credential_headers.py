"""curl must not present model-authored credentials (#941 item 3).

`safe_fetch` decides WHERE a request may go. It says nothing about WHAT is
presented on arrival — and `curl`'s headers are model-authored. A model that can
write `Authorization: Bearer <anything it has seen>` to an *allowed* host has a
credential-egress channel no URL check closes: the destination is legitimate,
which is exactly what makes it useful for exfiltration.

Deny by default. Nothing in the tool's purpose — fetch a URL, post a body —
requires authenticating as anyone.
"""

import pytest

from ciris_engine.logic.adapters.api.api_tools import APIToolService
from tests.fixtures.site import Site, site  # noqa: F401


@pytest.fixture
def tools():
    return APIToolService()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header",
    ["Authorization", "authorization", "AUTHORIZATION", "Proxy-Authorization", "Cookie", "X-Api-Key", "x-auth-token"],
)
async def test_credential_headers_are_refused(tools, header):
    result = await tools._curl({"url": "https://example.com", "headers": {header: "Bearer sk-secret"}})
    assert "error" in result, f"{header} was allowed through"
    assert header.lower() in result["error"].lower()
    # The refusal must not echo the credential it just refused to send.
    assert "sk-secret" not in result["error"]


@pytest.mark.asyncio
async def test_ordinary_headers_are_untouched(tools, site: Site) -> None:  # noqa: F811
    # Refusing everything would be safe and useless; the tool still has a job.
    result = await tools._curl(
        {"url": site.at("/echo"), "headers": {"Content-Type": "text/x-try", "User-Agent": "mine"}}
    )
    assert (result["body"]["kind"], result["body"]["agent"]) == ("text/x-try", ["mine"])
