"""A page open in a browser reaches 127.0.0.1 too. Unless somebody allows it, it may not talk to the agent there."""

from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ciris_engine.logic.adapters.api import app as app_module
from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.config import APIAdapterConfig
from ciris_engine.logic.utils import path_resolution

PAGE = "https://some-page.example"
HERE = "http://127.0.0.1:8080"
ASKS: Dict[str, Any] = {
    "Origin": PAGE,
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type",
}


def _config(monkeypatch: pytest.MonkeyPatch, managed: bool = False) -> APIAdapterConfig:
    with monkeypatch.context() as during:
        during.setenv("CIRIS_MANAGED", str(managed).lower())
        during.delenv("CIRIS_SERVICE_TOKEN", raising=False)
        config = APIAdapterConfig(rate_limit_enabled=False)
        config.load_env_vars()
    return config


def _agent(monkeypatch: pytest.MonkeyPatch, managed: bool = False, host: Optional[str] = None) -> TestClient:
    config = _config(monkeypatch, managed)
    if host:
        config.host = host
    return TestClient(create_app(adapter_config=config), base_url=HERE)


@pytest.mark.parametrize("managed", [False, True])
def test_only_behind_the_manager_may_a_page_from_elsewhere_ask(managed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_API_CORS_ORIGINS", raising=False)
    api = _agent(monkeypatch, managed)
    leave = api.options("/v1/setup/complete", headers=ASKS).headers.get("access-control-allow-origin")
    read = api.get("/v1/setup/status", headers={"Origin": PAGE}).headers.get("access-control-allow-origin")
    assert (leave, read) == (("*", "*") if managed else (None, None))


def test_docker_on_ones_own_computer_is_not_the_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its data and its logs are mounted folders there, too."""
    monkeypatch.delenv("CIRIS_API_CORS_ORIGINS", raising=False)
    monkeypatch.setattr(path_resolution.os.path, "ismount", lambda path: str(path) in ("/app/data", "/app/logs"))
    api = _agent(monkeypatch, host="0.0.0.0")
    assert path_resolution.is_managed()
    assert api.options("/v1/setup/complete", headers=ASKS).headers.get("access-control-allow-origin") is None
    assert not _gets_in(api, {"Origin": PAGE})


def test_the_managers_token_is_as_good_as_its_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_MANAGED", raising=False)
    monkeypatch.setenv("CIRIS_SERVICE_TOKEN", "made-up")
    assert APIAdapterConfig().cors_origins == ["*"]
    monkeypatch.delenv("CIRIS_SERVICE_TOKEN")
    assert APIAdapterConfig().cors_origins == []


def test_a_page_that_somebody_named_may(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_API_CORS_ORIGINS", f'["{PAGE}"]')
    api = _agent(monkeypatch)
    assert api.options("/v1/setup/complete", headers=ASKS).headers.get("access-control-allow-origin") == PAGE
    other = {**ASKS, "Origin": "https://another.example"}
    assert api.options("/v1/setup/complete", headers=other).headers.get("access-control-allow-origin") is None


#: A route that asks for no session, so an answer from it means that the request got in.
OPEN_POST = "/v1/verification/verify-signature"
BY_THE_NODE = {"X-CIRIS-Forwarded-By": "node"}


@pytest.fixture
def named_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_API_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("CIRIS_API_HOST", raising=False)
    monkeypatch.setattr(app_module, "is_first_run", lambda: False)


def _gets_in(api: TestClient, headers: Dict[str, str], method: str = "POST", path: str = OPEN_POST) -> bool:
    answer = api.request(method, path, headers=headers)
    refused = answer.status_code == 403 and answer.json()["detail"]["reason_id"] == "api.page_from_elsewhere"
    return not refused


@pytest.mark.usefixtures("named_nobody")
@pytest.mark.parametrize(
    "headers, gets_in",
    [
        ({}, True),  # the app, a script, the launcher: no browser
        ({"Origin": "http://127.0.0.1:8080"}, True),
        ({"Origin": "http://localhost:4243"}, True),  # the app in a browser, from the node on this device
        ({"Origin": PAGE}, False),
        ({"Origin": PAGE, "Content-Type": "application/json", "Authorization": "Bearer x"}, False),
        ({"Origin": "null"}, False),
        ({"Origin": "http://localhost.some-page.example"}, False),
        # a name of the page's own that points at this device: for the browser it is the page's own server
        ({"Host": "rebind.some-page.example:8080"}, False),
        ({"Host": "rebind.some-page.example:8080", "Origin": "http://rebind.some-page.example:8080"}, False),
        ({"Host": "rebind.some-page.example:8080", "Origin": "http://localhost", **BY_THE_NODE}, False),
        ({"Host": "localhost:18080"}, True),
        ({"Host": "[::1]:8080"}, True),
        ({"Host": "10.0.2.2:8080"}, True),  # an emulator's way to this device
        # by way of the node: what a form can send, and what a browser asks for first
        ({"Origin": PAGE, **BY_THE_NODE}, False),
        ({"Origin": PAGE, "Content-Type": "text/plain", **BY_THE_NODE}, False),
        ({"Origin": PAGE, "Content-Type": "application/json", **BY_THE_NODE}, True),
        ({"Origin": PAGE, "Authorization": "Bearer x", **BY_THE_NODE}, True),
        # the browser takes the node for the page's own server: true for a page from there, and for a name turned to it
        ({"Origin": PAGE, "Sec-Fetch-Site": "same-origin", **BY_THE_NODE}, False),
        ({"Origin": "http://192.168.1.20:4243", "Sec-Fetch-Site": "same-origin", **BY_THE_NODE}, True),
        ({"Origin": PAGE, "Sec-Fetch-Site": "same-origin"}, True),  # behind a proxy that has changed `Host`
        ({"Origin": PAGE, "Sec-Fetch-Site": "cross-site", **BY_THE_NODE}, False),
    ],
)
def test_who_gets_in_on_ones_own_machine(
    monkeypatch: pytest.MonkeyPatch, headers: Dict[str, str], gets_in: bool
) -> None:
    assert _gets_in(_agent(monkeypatch), headers) is gets_in


@pytest.mark.usefixtures("named_nobody")
def test_no_route_is_nearer_than_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the page would want: the first run's routes, the stop, and the way to the node, which trusts this machine."""
    api = _agent(monkeypatch)
    for path in (
        "/v1/setup/start-local-server",
        "/v1/system/local-shutdown",
        "/v1/self/identity",
        "/v1/auth/login",
        "/",
    ):
        assert not _gets_in(api, {"Origin": PAGE}, path=path), path
        assert not _gets_in(api, {"Host": "rebind.some-page.example:8080"}, "GET", path), path


@pytest.mark.usefixtures("named_nobody")
@pytest.mark.parametrize(
    "origin, gets_in",
    [
        ("http://rebind.some-page.example:4243", False),  # the page's own name, which points at this device now
        ("http://localhost:4243", True),
        ("http://10.0.2.2:4243", True),
        ("http://nas:4243", True),  # another computer at home, by its name
        ("http://raspberrypi.local:4243", True),
        ("http://nas.some-page.example:4243", False),
        (None, True),
    ],
)
def test_until_somebody_owns_it_no_page_speaks_by_way_of_the_node(
    monkeypatch: pytest.MonkeyPatch, origin: Optional[str], gets_in: bool
) -> None:
    """The first run asks for no session, and the node puts its own `Host` in: only the page's name is left to go by."""
    monkeypatch.setattr(app_module, "is_first_run", lambda: True)
    headers = {"Content-Type": "application/json", **BY_THE_NODE, **({"Origin": origin} if origin else {})}
    api = _agent(monkeypatch)
    assert _gets_in(api, headers) is gets_in
    # What a browser really sends: to it the page and the node are one address.
    assert _gets_in(api, {**headers, "Sec-Fetch-Site": "same-origin"}) is gets_in
    assert _gets_in(api, {**headers, "Sec-Fetch-Site": "same-origin"}, path="/v1/setup/location") is gets_in


@pytest.mark.usefixtures("named_nobody")
def test_until_somebody_owns_it_a_name_must_be_given_behind_a_proxy_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "is_first_run", lambda: True)
    page = {"Origin": "https://agent.example", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
    assert not _gets_in(_agent(monkeypatch), page)
    monkeypatch.setenv("CIRIS_API_CORS_ORIGINS", '["https://agent.example"]')
    assert _gets_in(_agent(monkeypatch), page)


@pytest.mark.usefixtures("named_nobody")
@pytest.mark.parametrize(
    "method, headers, gets_in",
    [
        ("POST", {}, True),
        ("POST", {"Content-Type": "application/json"}, True),  # a browser asks first, and is told no
        ("POST", {"Authorization": "Bearer x"}, True),
        ("POST", {"X-Ingress-Path": "/api/hassio_ingress/abc"}, True),  # Home Assistant hands it on
        ("GET", {"Origin": PAGE}, True),
        ("POST", {"Origin": PAGE}, False),
        ("POST", {"Origin": PAGE, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}, False),
        ("POST", {"Host": "agent.home.example", "Origin": "https://agent.home.example"}, True),
    ],
)
def test_an_agent_in_a_network_refuses_only_what_a_form_elsewhere_sends(
    monkeypatch: pytest.MonkeyPatch, method: str, headers: Dict[str, str], gets_in: bool
) -> None:
    origin = {"Origin": PAGE} if "Origin" not in headers and headers else {}
    assert _gets_in(_agent(monkeypatch, host="0.0.0.0"), {**origin, **headers}, method) is gets_in


@pytest.mark.usefixtures("named_nobody")
def test_a_sign_in_provider_may_come_back_with_a_form(monkeypatch: pytest.MonkeyPatch) -> None:
    form = {"Origin": "https://appleid.apple.com", "Content-Type": "application/x-www-form-urlencoded"}
    api = _agent(monkeypatch, host="0.0.0.0")
    assert _gets_in(api, form, path="/v1/auth/oauth/apple/callback")
    assert not _gets_in(api, form, path="/v1/auth/login")


def test_an_address_somebody_named_is_the_agents_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_API_CORS_ORIGINS", '["https://agent.example"]')
    api = _agent(monkeypatch)
    assert _gets_in(api, {"Host": "agent.example", "Origin": "https://agent.example"})
    assert _gets_in(api, {"Host": "agent.example"}, "GET", "/v1/setup/status")
    assert not _gets_in(api, {"Host": "other.example"})
    assert not _gets_in(api, {"Origin": "https://other.example"})


@pytest.mark.usefixtures("named_nobody")
def test_behind_the_manager_nothing_is_refused_here(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _agent(monkeypatch, managed=True)
    assert _gets_in(api, {"Origin": PAGE}) and _gets_in(api, {"Host": "agents.example", "Origin": PAGE})


@pytest.mark.usefixtures("named_nobody")
def test_a_stream_is_no_way_round(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _agent(monkeypatch)
    with pytest.raises(WebSocketDisconnect) as closed:
        with api.websocket_connect("/v1/agent/stream", headers={"Origin": PAGE}):
            pass
    assert closed.value.code == 1008
