"""No role reads a secret out of `GET /v1/config` that is not its to read, however deep it is stored."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_engine.logic.adapters.api.dependencies import auth as auth_deps
from ciris_engine.logic.adapters.api.routes import config as config_routes
from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.api.config_security import ConfigSecurity

SECRET = "s3cr3t-value"
DESTINATIONS = "telemetry_export:destinations"
ADAPTER = "adapter.home_assistant_1.config"
STORED = {
    DESTINATIONS: json.dumps([{"id": "d1", "name": "Grafana", "auth_type": "bearer", "auth_value": SECRET}]),
    ADAPTER: {"base_url": "http://ha.local", "max_tokens": 4096, "settings": [{"refresh_token": SECRET, "api_key": ""}]},
    "adapter.x.access_token": SECRET,
    "display.name": "Ally",
}


class _Config:
    async def list_configs(self, prefix=None):
        return {k: v for k, v in STORED.items() if not prefix or k.startswith(prefix)}

    async def get_config(self, key):
        value = SimpleNamespace(value=STORED[key])
        return SimpleNamespace(value=value, updated_at=datetime.now(timezone.utc), updated_by="t")

    async def set_config(self, **_kw):
        return None


@pytest.fixture
def read():
    def as_role(role):
        app = FastAPI()
        app.include_router(config_routes.router, prefix="/v1")
        app.state.config_service = _Config()
        who = SimpleNamespace(role=role, user_id="u")
        for name in ("get_auth_context", "require_observer", "require_admin"):
            if hasattr(auth_deps, name):
                app.dependency_overrides[getattr(auth_deps, name)] = lambda: who
        return TestClient(app)

    return as_role


@pytest.mark.parametrize("role", [r for r in UserRole if r != UserRole.SYSTEM_ADMIN])
def test_no_lesser_role_reads_any_of_them(read, role):
    client = read(role)
    whole = client.get("/v1/config")
    assert whole.status_code == 200 and "Ally" in whole.text and SECRET not in whole.text
    for key in STORED:
        one = client.get(f"/v1/config/{key}")
        assert one.status_code == 200 and SECRET not in one.text, key


def test_nobody_reads_an_export_credential_back(read):
    client = read(UserRole.SYSTEM_ADMIN)
    for path in (f"/v1/config/{DESTINATIONS}", "/v1/config?prefix=telemetry_export"):
        said = client.get(path).text
        assert SECRET not in said and "Grafana" in said
    put = client.put(f"/v1/config/{DESTINATIONS}", json={"value": STORED[DESTINATIONS]})
    assert put.status_code == 200 and SECRET not in put.text


def test_the_owner_still_reads_the_rest(read):
    assert SECRET in read(UserRole.SYSTEM_ADMIN).get(f"/v1/config/{ADAPTER}").text


def test_what_is_no_secret_stays():
    said = ConfigSecurity.filter_value(ADAPTER, STORED[ADAPTER], UserRole.OBSERVER)
    assert said == {
        "base_url": "http://ha.local",
        "max_tokens": 4096,
        "settings": [{"refresh_token": "[REDACTED]", "api_key": ""}],
    }
    assert ConfigSecurity.filter_value("a.b", "{not json", UserRole.OBSERVER) == "{not json"
