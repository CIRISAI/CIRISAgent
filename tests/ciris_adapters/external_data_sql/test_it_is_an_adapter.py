"""The connector to other people's databases is an adapter: nothing of it is in the agent until somebody turns it on."""

import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ciris_adapters.external_data_sql import Adapter
from ciris_engine.logic.adapters.api.app import create_app

PATHS = {"/v1/connectors", "/v1/connectors/sql", "/v1/dsar/multi-source"}


def _served(api: TestClient) -> set:
    return PATHS & set(api.app.openapi()["paths"])


@pytest.mark.asyncio
async def test_its_routes_are_there_while_it_runs_and_only_then() -> None:
    app = create_app()
    api = TestClient(app)
    before = list(app.router.routes)
    assert _served(api) == set()
    assert api.get("/v1/connectors").status_code == 404

    adapter = Adapter(SimpleNamespace(adapters=[SimpleNamespace(app=app)]))
    await adapter.start()
    assert _served(api) == PATHS
    assert api.get("/v1/connectors").status_code == 401, "it is served, and asks who is calling"
    assert api.post("/v1/dsar/multi-source", json={}).status_code == 401

    await adapter.stop()
    await adapter.stop()
    assert app.router.routes == before
    assert _served(api) == set()
    assert api.get("/v1/connectors").status_code == 404


@pytest.mark.asyncio
async def test_two_databases_and_one_is_turned_off() -> None:
    app = create_app()
    runtime = SimpleNamespace(adapters=[SimpleNamespace(app=app)])
    one, other = Adapter(runtime), Adapter(runtime)
    await one.start()
    await other.start()
    await one.stop()
    assert TestClient(app).get("/v1/connectors").status_code == 401


@pytest.mark.asyncio
async def test_without_an_api_it_still_starts() -> None:
    adapter = Adapter(SimpleNamespace(adapters=[]))
    await adapter.start()
    await adapter.stop()


def test_the_api_loads_no_sql_toolkit() -> None:
    seen = "import sys, ciris_engine.logic.adapters.api.app; print([m for m in ('sqlalchemy', 'pyodbc') if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", seen], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip().splitlines()[-1:] == ["[]"], done.stdout[-500:] + done.stderr[-1500:]
