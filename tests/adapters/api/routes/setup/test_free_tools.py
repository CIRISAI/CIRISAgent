"""What the app needs for the switches of the free tools: which there are, whom they ask, and what they tell them."""

import json
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.routes.setup import router
from ciris_engine.logic.adapters.api.routes.setup.helpers import _get_available_adapters
from tests.fixtures.open_services import OpenAnswers


def _free_tools() -> List[Dict[str, Any]]:
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    answer = TestClient(app).get("/v1/setup/free-tools")  # nobody has signed in
    assert answer.status_code == 200
    return list(answer.json()["data"]["free_tools"])


def test_what_the_app_was_promised(open_answers: OpenAnswers) -> None:
    """CIRISClient builds its screen on exactly this."""
    assert _free_tools() == [
        {"id": "weather", "default_on": True, "asks": ["MET Norway", "WMO"], "sends": "place_rough"},
        {"id": "navigation", "default_on": True, "asks": ["Photon", "FOSSGIS", "Transitous"], "sends": "place_exact"},
        {"id": "web_search", "default_on": True, "asks": ["Mwmbl", "Wikipedia"], "sends": "question"},
    ]
    assert not open_answers.asked, "saying whom they would ask asks nobody"


def test_it_follows_the_persons_own_settings(open_answers: OpenAnswers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_WEATHER_SOURCE", "open_meteo")
    monkeypatch.setenv("CIRIS_OPEN_SERVICES", json.dumps({"searxng": "http://127.0.0.1:8888", "transitous": ""}))
    told = {tool["id"]: tool["asks"] for tool in _free_tools()}
    assert told["weather"] == ["Open-Meteo", "WMO"]
    assert told["web_search"] == ["SearXNG", "Wikipedia"]
    assert told["navigation"] == ["Photon", "FOSSGIS"]


def test_they_stand_on_no_other_list_of_the_setup() -> None:
    assert not {"weather", "navigation", "web_search"} & {adapter.id for adapter in _get_available_adapters()}


def test_the_names_fit_on_the_screen(open_answers: OpenAnswers) -> None:
    for tool in _free_tools():
        assert len(tool["asks"]) <= 6
        assert all(len(name) <= 40 for name in tool["asks"])
