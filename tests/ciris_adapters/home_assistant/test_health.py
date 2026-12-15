"""The Home Assistant adapter's two registered services answer the health check, with the connection.

A phone on 3.0.9 with Home Assistant set up logged, for both of them:

    PROVIDER CANNOT BE HEALTH-CHECKED AND NEVER WILL BE — HACommunicationService is registered for
    communication but exposes no is_healthy()

so each was counted NOT healthy on every poll, whatever Home Assistant was doing. Now both report
`started and HAIntegrationService.is_connected()`: the last reply from Home Assistant's own API, asked again in
the background and never waited for.

The Home Assistant here is a real HTTP server on loopback, so "connected" in these tests is a connection.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncIterator, Awaitable, Callable, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ciris_adapters.home_assistant import service as ha_module
from ciris_adapters.home_assistant.communication_service import HACommunicationService
from ciris_adapters.home_assistant.service import HAIntegrationService
from ciris_adapters.home_assistant.tool_service import HAToolService
from ciris_engine.logic.adapters.api.routes.system.helpers import check_provider_health

Handler = Callable[[web.Request], Awaitable[web.Response]]


class FakeHomeAssistant:
    """GET /api/ answers with `status`, after `delay` seconds. Counts what it was asked."""

    def __init__(self) -> None:
        self.status = 200
        self.delay = 0.0
        self.asked = 0
        self.tokens: List[str] = []

    async def api(self, request: web.Request) -> web.Response:
        self.asked += 1
        self.tokens.append(request.headers.get("Authorization", ""))
        if self.delay:
            await asyncio.sleep(self.delay)
        return web.json_response({"message": "API running."}, status=self.status)


@pytest.fixture
async def home_assistant() -> AsyncIterator[FakeHomeAssistant]:
    fake = FakeHomeAssistant()
    app = web.Application()
    app.router.add_get("/api/", fake.api)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    fake.url = f"http://127.0.0.1:{server.port}"  # type: ignore[attr-defined]
    fake.server = server  # type: ignore[attr-defined]
    try:
        yield fake
    finally:
        await server.close()


@pytest.fixture
def ha(monkeypatch: pytest.MonkeyPatch, home_assistant: FakeHomeAssistant) -> HAIntegrationService:
    for name in ("SUPERVISOR_TOKEN", "HOME_ASSISTANT_TOKEN", "HOME_ASSISTANT_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    service = HAIntegrationService()
    service.ha_url = home_assistant.url  # type: ignore[attr-defined]
    service.ha_token = "token-under-test"
    return service


async def _started(ha: HAIntegrationService) -> List[object]:
    tool, comm = HAToolService(ha), HACommunicationService(ha)
    tool._started = True  # start() also opens camera channels; the flag is what health reads
    comm._started = True
    return [tool, comm]


async def _settle(ha: HAIntegrationService) -> None:
    """Wait for the background question is_connected() scheduled, if any."""
    if ha._connection_check is not None:
        await ha._connection_check


# ── the defect ──────────────────────────────────────────────────────────────


async def test_the_health_check_gets_an_answer_from_both_services(ha: HAIntegrationService) -> None:
    """The production probe: None is "cannot be asked", which is what both returned before."""
    for service in await _started(ha):
        assert await check_provider_health(service) is not None, f"{type(service).__name__} cannot be asked"


# ── the answer is the connection ────────────────────────────────────────────


async def test_healthy_when_home_assistant_answers(ha: HAIntegrationService, home_assistant: FakeHomeAssistant) -> None:
    assert await ha.check_connection() is True
    assert home_assistant.tokens == ["Bearer token-under-test"]
    for service in await _started(ha):
        assert await check_provider_health(service) is True


async def test_unhealthy_when_home_assistant_is_gone(ha: HAIntegrationService, home_assistant: FakeHomeAssistant) -> None:
    """The negative: the same services, the same token, and nothing listening where Home Assistant was."""
    assert await ha.check_connection() is True
    await home_assistant.server.close()  # type: ignore[attr-defined]
    assert await ha.check_connection() is False
    for service in await _started(ha):
        assert await check_provider_health(service) is False


async def test_unhealthy_when_home_assistant_answers_an_error(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant
) -> None:
    home_assistant.status = 503
    assert await ha.check_connection() is False
    for service in await _started(ha):
        assert await check_provider_health(service) is False


async def test_unhealthy_until_started_and_after_stop(ha: HAIntegrationService) -> None:
    assert await ha.check_connection() is True
    tool = HAToolService(ha)
    assert await tool.is_healthy() is False, "connected, and never started"
    await tool.start()
    assert await tool.is_healthy() is True
    await tool.stop()
    assert await tool.is_healthy() is False


async def test_no_token_is_unhealthy_without_asking(ha: HAIntegrationService, home_assistant: FakeHomeAssistant) -> None:
    ha.ha_token = None
    for service in await _started(ha):
        assert await check_provider_health(service) is False
    assert await ha.check_connection() is False
    assert home_assistant.asked == 0 and ha._connection_check is None


# ── a rejected token ────────────────────────────────────────────────────────


async def test_an_expired_token_that_can_be_renewed_is_connected(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Access tokens are short-lived and renewed on the next use: a 401 with a refresh token is the idle state."""
    home_assistant.status = 401
    monkeypatch.setenv("HOME_ASSISTANT_REFRESH_TOKEN", "refresh-under-test")
    assert await ha.check_connection() is True


async def test_the_health_check_never_renews_a_token(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_assistant.status = 401
    monkeypatch.setenv("HOME_ASSISTANT_REFRESH_TOKEN", "refresh-under-test")

    async def refused(force: bool = False) -> bool:
        raise AssertionError("a health poll must not rotate credentials")

    monkeypatch.setattr(ha, "_try_refresh_token", refused)
    await ha.check_connection()
    assert ha.ha_token == "token-under-test"


async def test_a_rejected_token_that_cannot_be_renewed_is_not_connected(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_assistant.status = 401
    assert await ha.check_connection() is False, "no refresh token"
    monkeypatch.setenv("HOME_ASSISTANT_REFRESH_TOKEN", "refresh-under-test")
    ha._needs_reauth = True  # the refresh was refused: re-authentication is needed
    assert await ha.check_connection() is False


# ── never waited for, asked again in the background ─────────────────────────


async def test_health_never_waits_for_home_assistant(ha: HAIntegrationService, home_assistant: FakeHomeAssistant) -> None:
    """Health is read on every poll, every context build, and by the registry before it hands a provider out."""
    home_assistant.delay = 2.0
    services = await _started(ha)
    began = time.monotonic()
    for _ in range(20):
        for service in services:
            assert await check_provider_health(service) is False, "no answer yet is not healthy"
    assert time.monotonic() - began < 0.5
    await asyncio.sleep(0.2)
    assert home_assistant.asked == 1, "one question in flight, however many polls"
    await _settle(ha)
    for service in services:
        assert await check_provider_health(service) is True, "the answer arrived in the background"


async def test_an_old_answer_is_asked_again(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await ha.check_connection() is True
    home_assistant.status = 503

    assert ha.is_connected() is True and ha._connection_check is None, "a fresh answer is not asked again"
    assert home_assistant.asked == 1

    monkeypatch.setattr(ha_module, "CONNECTION_CHECK_INTERVAL_S", 0.0)
    assert ha.is_connected() is True, "the old answer stands while the new one is fetched"
    await _settle(ha)
    assert home_assistant.asked == 2
    monkeypatch.setattr(ha_module, "CONNECTION_CHECK_INTERVAL_S", 30.0)
    assert ha.is_connected() is False


async def test_a_verified_startup_connection_counts_at_once(ha: HAIntegrationService) -> None:
    assert await ha.initialize() is True
    assert ha._connection_check is None
    for service in await _started(ha):
        assert await check_provider_health(service) is True


# ── said once, not on every poll ────────────────────────────────────────────


async def test_a_lost_connection_is_logged_once(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    assert await ha.check_connection() is True
    await home_assistant.server.close()  # type: ignore[attr-defined]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ha_module.logger.name):
        for _ in range(5):
            assert await ha.check_connection() is False
    lost = [r for r in caplog.records if "[HA HEALTH]" in r.getMessage()]
    assert len(lost) == 1 and lost[0].levelno == logging.WARNING, [r.getMessage() for r in lost]
    assert "unreachable" in lost[0].getMessage()


async def test_never_having_been_connected_is_not_an_incident(
    ha: HAIntegrationService, home_assistant: FakeHomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A phone away from the home network, or an adapter not set up yet, is not a WARNING on every poll."""
    await home_assistant.server.close()  # type: ignore[attr-defined]
    with caplog.at_level(logging.INFO, logger=ha_module.logger.name):
        for _ in range(5):
            assert await ha.check_connection() is False
    said = [r for r in caplog.records if "[HA HEALTH]" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.INFO]
