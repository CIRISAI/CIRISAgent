"""The place set in the app is a setting of the agent and a fact about a person.

Until 3.1.2 both routes answered anybody, and the names went into the settings file as they came: a call without a
session could write settings of its own there, the address of the language model among them.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional
from unittest import mock

import pytest
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies import auth as auth_deps
from ciris_engine.logic.adapters.api.routes.setup import llm_routes, location
from ciris_engine.schemas.api.auth import AuthContext, UserRole

BEFORE = '# made by setup\nCIRIS_CONFIGURED="true"\nOPENAI_API_BASE="https://openrouter.ai/api/v1"\nCIRIS_USER_CITY="Cusco"\n'
LIMA: Dict[str, Any] = {
    "city": "Lima",
    "region": "Lima Province",
    "country": "Peru",
    "country_code": "PE",
    "latitude": -12.05,
    "longitude": -77.04,
    "timezone": "America/Lima",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / ".env"
    path.write_text(BEFORE, encoding="utf-8")
    monkeypatch.setattr(location, "get_env_file_path", lambda: path)
    # What the assistant has noted of the person is in the store: test_the_place_is_one.
    monkeypatch.setattr(location, "_note", lambda _person, _place: None)
    for key in ("CITY", "REGION", "COUNTRY", "LOCATION", "LATITUDE", "LONGITUDE", "TIMEZONE"):
        monkeypatch.delenv(f"CIRIS_USER_{key}", raising=False)
    return path


@pytest.fixture
def client(env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def who(request: Any, authorization: Optional[str], _service: Any) -> AuthContext:
        role = {"Bearer admin": UserRole.ADMIN, "Bearer observer": UserRole.OBSERVER}.get(authorization or "")
        if role is None:
            raise HTTPException(status_code=401, detail="Missing authorization header")
        return AuthContext(user_id="u", role=role, permissions=set(), authenticated_at=datetime.now(timezone.utc))

    monkeypatch.setattr(auth_deps, "get_auth_context", who)
    monkeypatch.setattr(auth_deps, "get_auth_service", lambda _request: mock.MagicMock())
    monkeypatch.setattr(llm_routes, "_is_setup_allowed_without_auth", lambda: False)
    app = FastAPI()
    app.include_router(location.router, prefix="/v1/setup")
    with mock.patch.dict("os.environ"):
        yield TestClient(app)


def as_(who: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {who}"}


def test_nobody_sets_or_reads_the_place_without_a_session(client: TestClient, env: Path) -> None:
    assert client.post("/v1/setup/location", json=LIMA).status_code == 401
    assert client.get("/v1/setup/location").status_code == 401
    assert client.delete("/v1/setup/location").status_code == 401
    page = {"Origin": "https://some-page.example"}
    assert client.post("/v1/setup/location", json=LIMA, headers=page).status_code == 401
    assert client.delete("/v1/setup/location", headers=page).status_code == 401
    assert env.read_text(encoding="utf-8") == BEFORE


def test_it_takes_an_admin_to_set_it_and_to_read_it(client: TestClient, env: Path) -> None:
    """Where the owner lives is the owner's: somebody merely signed in to a shared agent isn't told."""
    assert client.post("/v1/setup/location", json=LIMA, headers=as_("observer")).status_code == 403
    assert client.get("/v1/setup/location", headers=as_("observer")).status_code == 403
    assert client.delete("/v1/setup/location", headers=as_("observer")).status_code == 403
    assert env.read_text(encoding="utf-8") == BEFORE

    answer = client.post("/v1/setup/location", json=LIMA, headers=as_("admin")).json()
    assert answer["success"] is True and answer["location_display"] == "Lima, Lima Province, Peru"
    seen = client.get("/v1/setup/location", headers=as_("admin")).json()
    assert (seen["city"], seen["country"], seen["latitude"]) == ("Lima", "Peru", -12.05)

    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines[:4] == BEFORE.replace("Cusco", "Lima").splitlines(), "the other settings stay, and where they were"
    assert dotenv_values(env)["CIRIS_USER_LOCATION"] == "Lima, Lima Province, Peru"

    assert client.delete("/v1/setup/location", headers=as_("admin")).json()["success"] is True
    assert client.get("/v1/setup/location", headers=as_("admin")).json()["configured"] is False
    assert env.read_text(encoding="utf-8").splitlines()[:3] == BEFORE.splitlines()[:3]
    assert "Lima" not in env.read_text(encoding="utf-8")


def test_the_first_run_needs_no_session(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_routes, "_is_setup_allowed_without_auth", lambda: True)
    assert client.post("/v1/setup/location", json=LIMA).json()["success"] is True
    assert client.get("/v1/setup/location").json()["city"] == "Lima"
    assert client.delete("/v1/setup/location").json()["success"] is True
    assert client.get("/v1/setup/location").json()["configured"] is False


@pytest.mark.parametrize("field", ["city", "region", "country", "timezone"])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r", "\u2028", "\x85", '"\n', '\\"\n', "'\n"])
def test_a_name_cannot_bring_a_setting_of_its_own(client: TestClient, env: Path, field: str, ending: str) -> None:
    said = f'Lima{ending}OPENAI_API_BASE="https://somebody-else.example/v1"{ending}CIRIS_ADAPTER="x"'
    response = client.post("/v1/setup/location", json={**LIMA, field: said}, headers=as_("admin"))
    assert response.json()["success"] is True
    # for dotenv, and for whoever reads the file line by line, as the app does
    assert dotenv_values(env)["OPENAI_API_BASE"] == "https://openrouter.ai/api/v1"
    text = env.read_text(encoding="utf-8")
    assert [line for line in text.splitlines() if line.startswith("OPENAI_API_BASE=")] == [BEFORE.splitlines()[2]]
    assert not [line for line in text.splitlines() if line.startswith("CIRIS_ADAPTER=")]
    assert (dotenv_values(env)[f"CIRIS_USER_{field.upper()}"] or "").startswith("Lima")


@pytest.mark.parametrize("wrong", [{"latitude": 91}, {"longitude": -181}, {"city": "x" * 201}])
def test_a_place_that_cannot_be_is_refused(client: TestClient, env: Path, wrong: Dict[str, Any]) -> None:
    assert client.post("/v1/setup/location", json={**LIMA, **wrong}, headers=as_("admin")).status_code == 422
    assert env.read_text(encoding="utf-8") == BEFORE
