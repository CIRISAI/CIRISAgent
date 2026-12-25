"""A page open in a browser reaches 127.0.0.1 too. Unless somebody allows it, it may not talk to the agent there."""

from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.app import create_app
from ciris_engine.logic.adapters.api.config import APIAdapterConfig
from ciris_engine.logic.utils import path_resolution

PAGE = "https://some-page.example"
ASKS: Dict[str, Any] = {
    "Origin": PAGE,
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type",
}


def _config(monkeypatch: pytest.MonkeyPatch, managed: bool = False) -> APIAdapterConfig:
    with monkeypatch.context() as during:
        during.setattr(path_resolution, "is_managed", lambda: managed)
        config = APIAdapterConfig(rate_limit_enabled=False)
        config.load_env_vars()
    return config


@pytest.mark.parametrize("managed", [False, True])
def test_only_behind_the_manager_may_a_page_from_elsewhere_ask(managed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIRIS_API_CORS_ORIGINS", raising=False)
    api = TestClient(create_app(adapter_config=_config(monkeypatch, managed)))
    leave = api.options("/v1/setup/complete", headers=ASKS).headers.get("access-control-allow-origin")
    read = api.get("/v1/setup/status", headers={"Origin": PAGE}).headers.get("access-control-allow-origin")
    assert (leave, read) == (("*", "*") if managed else (None, None))


def test_a_page_that_somebody_named_may(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_API_CORS_ORIGINS", f'["{PAGE}"]')
    api = TestClient(create_app(adapter_config=_config(monkeypatch)))
    assert api.options("/v1/setup/complete", headers=ASKS).headers.get("access-control-allow-origin") == PAGE
    other = {**ASKS, "Origin": "https://another.example"}
    assert api.options("/v1/setup/complete", headers=other).headers.get("access-control-allow-origin") is None
