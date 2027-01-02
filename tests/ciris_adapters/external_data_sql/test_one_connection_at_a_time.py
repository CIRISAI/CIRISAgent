"""The SQL service holds one connection. It gives it up only for one that answers, and when it is told to forget it.

A connector that could not be reached used to take the place of a working one, whose connection then stayed open, and
nothing could make the service let go of a connector before the next start (CIRISAgent#1222).
"""

import pytest
from sqlalchemy import create_engine, text

from ciris_adapters.external_data_sql.service import SQLToolService


def _a_database(path) -> str:
    address = f"sqlite:///{path}"
    engine = create_engine(address)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
    engine.dispose()
    return address


async def _take(service: SQLToolService, connector_id: str, address: str):
    return await service.execute_tool(
        "initialize_sql_connector", {"connector_id": connector_id, "connection_string": address, "dialect": "sqlite"}
    )


@pytest.mark.asyncio
async def test_a_connector_that_cannot_be_reached_does_not_take_the_place_of_a_working_one(tmp_path) -> None:
    service = SQLToolService(config=None)
    assert (await _take(service, "first", _a_database(tmp_path / "a.db"))).success
    held, config = service._engine, service._config

    refused = await _take(service, "second", f"sqlite:///{tmp_path}/no/such/folder/b.db")

    assert not refused.success
    assert service._connector_id == "first" and service._engine is held and service._config is config
    with held.connect() as conn:  # and the working connection still answers
        assert conn.execute(text("SELECT 1")).scalar() == 1


@pytest.mark.asyncio
async def test_a_second_connector_that_answers_takes_the_place_and_the_first_is_closed(tmp_path) -> None:
    service = SQLToolService(config=None)
    await _take(service, "first", _a_database(tmp_path / "a.db"))
    first = service._engine
    closed = []
    first.dispose = lambda *a, **k: closed.append("first")  # type: ignore[method-assign]

    assert (await _take(service, "second", _a_database(tmp_path / "b.db"))).success

    assert service._connector_id == "second" and service._engine is not first
    assert closed == ["first"]


@pytest.mark.asyncio
async def test_a_forgotten_connector_is_closed_and_its_tools_refuse(tmp_path) -> None:
    service = SQLToolService(config=None)
    await _take(service, "first", _a_database(tmp_path / "a.db"))

    assert service.forget_connector("another") is False  # not the one it holds: nothing is closed
    assert service._engine is not None

    assert service.forget_connector("first") is True
    assert service._engine is None and service._config is None and service._dialect is None
    after = await service.execute_tool("sql_query", {"connector_id": "first", "sql": "SELECT 1"})
    assert not after.success
    assert service.forget_connector("first") is False  # there is nothing left to forget
