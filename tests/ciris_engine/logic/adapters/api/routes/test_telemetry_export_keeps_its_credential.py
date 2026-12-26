"""A destination's credential goes to that destination and nowhere else, and a redirect is not a delivery.

Two real servers on this machine: the first sends every request on to the second. Until 3.1.2 the test of a destination
followed it, and a credential in a header of its own (an API key) went along. The export itself did not follow, but
counted the redirect as delivered, so the data was lost and the statistics said "successful". And a credential with a
line break at its end, as a paste leaves it, was quoted whole in the error, in the log and in the app.
"""

import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Iterator, List
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies.auth import require_admin
from ciris_engine.logic.adapters.api.routes import telemetry_export
from ciris_engine.logic.adapters.api.routes.telemetry_export import credential_header, refusal_of, router
from ciris_engine.logic.adapters.api.routes.telemetry_export_scheduler import TelemetryExportScheduler

MADE_UP = "made-up-credential"


class _Site:
    """A small web server on this machine that notes what it was handed."""

    def __init__(self, answer: int, location: str = "") -> None:
        self.asked: List[Dict[str, str]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                site.asked.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(answer)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_HEAD = do_POST = _answer

            def log_message(self, *_: Any) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def elsewhere() -> Iterator[_Site]:
    site = _Site(200)
    yield site
    site.close()


@pytest.fixture
def sends_on(elsewhere: _Site) -> Iterator[_Site]:
    # "localhost" is another host than "127.0.0.1" to the network library, as it is to everybody
    site = _Site(302, elsewhere.address.replace("127.0.0.1", "localhost") + "/somewhere")
    yield site
    site.close()


def _app_with(destination: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(telemetry_export, "_get_destinations", AsyncMock(return_value=[destination]))
    app = FastAPI()
    app.dependency_overrides[require_admin] = lambda: MagicMock(user_id="admin", role="ADMIN")
    app.include_router(router)
    app.state.config_service = MagicMock()
    return TestClient(app)


def _destination(address: str, **more: Any) -> Dict[str, Any]:
    return {"id": "d1", "name": "Collector", "endpoint": address, "format": "otlp", "signals": ["metrics"], **more}


def _exporter() -> TelemetryExportScheduler:
    telemetry = MagicMock()
    telemetry.get_aggregated_telemetry = AsyncMock(return_value={"services_online": 1})
    exporter = TelemetryExportScheduler(telemetry_service=telemetry, config_service=MagicMock())
    return exporter


@pytest.mark.parametrize("kind, header", [("header", "x-api-key"), ("bearer", "authorization")])
def test_the_test_of_a_destination_takes_the_credential_to_no_other_host(
    sends_on: _Site, elsewhere: _Site, monkeypatch: pytest.MonkeyPatch, kind: str, header: str
) -> None:
    client = _app_with(_destination(sends_on.address, auth_type=kind, auth_value=MADE_UP), monkeypatch)

    result = client.post("/telemetry/export/destinations/d1/test").json()["data"]

    assert MADE_UP in sends_on.asked[0][header], "the destination itself is asked with its credential"
    assert elsewhere.asked == [], "where it points to is not asked at all"
    assert result["success"] is False and result["status_code"] == 302
    assert "localhost" in result["message"], "the person is told where it points, to enter the right address"


@pytest.mark.asyncio
async def test_a_redirected_export_is_not_counted_as_delivered(sends_on: _Site, elsewhere: _Site, caplog: Any) -> None:
    exporter = _exporter()
    destination = _destination(sends_on.address, auth_type="header", auth_value=MADE_UP)
    async with httpx.AsyncClient() as client:
        exporter._client = client
        with caplog.at_level(logging.INFO):
            await exporter._push_to_destination(destination, MagicMock())

    assert len(sends_on.asked) == 1 and elsewhere.asked == []
    assert (exporter._pushes_success, exporter._pushes_failed) == (0, 1)
    assert "sends us on to localhost" in caplog.text


@pytest.mark.asyncio
async def test_an_export_that_arrives_is_counted(elsewhere: _Site) -> None:
    exporter = _exporter()
    async with httpx.AsyncClient() as client:
        exporter._client = client
        await exporter._push_to_destination(
            _destination(elsewhere.address, auth_type="bearer", auth_value=MADE_UP), MagicMock()
        )

    assert elsewhere.asked[0]["authorization"] == f"Bearer {MADE_UP}"
    assert (exporter._pushes_success, exporter._pushes_failed) == (1, 0)


@pytest.mark.parametrize("broken", [MADE_UP + "\n", " " + MADE_UP, MADE_UP + "\x07x", MADE_UP + "’"])
@pytest.mark.parametrize("kind", ["bearer", "header"])
@pytest.mark.asyncio
async def test_a_credential_that_cannot_be_sent_is_named_and_not_quoted(
    elsewhere: _Site, monkeypatch: pytest.MonkeyPatch, caplog: Any, kind: str, broken: str
) -> None:
    destination = _destination(elsewhere.address, auth_type=kind, auth_value=broken)

    with caplog.at_level(logging.DEBUG):
        answer = _app_with(destination, monkeypatch).post("/telemetry/export/destinations/d1/test")
        exporter = _exporter()
        async with httpx.AsyncClient() as client:
            exporter._client = client
            await exporter._push_to_destination(destination, MagicMock())

    assert answer.json()["data"]["success"] is False
    assert "Enter it again" in answer.json()["data"]["message"]
    assert (exporter._pushes_success, exporter._pushes_failed) == (0, 1)
    assert elsewhere.asked == []
    assert MADE_UP not in answer.text and MADE_UP not in caplog.text


def test_a_basic_credential_may_hold_anything() -> None:
    assert credential_header({"auth_type": "basic", "auth_value": "user:pässword\n"}) == {
        "Authorization": "Basic dXNlcjpww6Rzc3dvcmQK"
    }


@pytest.mark.parametrize("status, taken", [(200, True), (204, True), (302, False), (401, False), (500, False)])
def test_only_an_answer_of_2xx_means_that_it_was_taken(status: int, taken: bool) -> None:
    assert (refusal_of(httpx.Response(status)) is None) is taken
