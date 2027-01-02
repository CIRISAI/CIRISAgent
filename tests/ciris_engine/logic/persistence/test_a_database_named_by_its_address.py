"""CIRIS_DB_URL once named a PostgreSQL database. Who still sets it is told so, and never reads the password in a log.

Passing it over would be worse: the agent would begin anew in an empty store and look as if it had forgotten everything.
"""

from __future__ import annotations

import ast
import pathlib
from unittest.mock import MagicMock

import pytest

from ciris_engine.logic.config.bootstrap import ConfigBootstrap
from ciris_engine.logic.config.db_paths import NO_DATABASE_BY_ADDRESS, get_sqlite_db_full_path
from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime
from ciris_engine.schemas.config.essential import EssentialConfig

ENGINE = pathlib.Path(__file__).resolve().parents[4] / "ciris_engine"
SECRET = "s3cr3t-scout-pw"
ADDRESS = f"postgresql://ciris_user:{SECRET}@db.example:5432/ciris_db?sslmode=require"

#: What holds an address with a password in it.
ADDRESSES = {"database_url", "db_url", "connection_string"}


def _by_environment(monkeypatch: pytest.MonkeyPatch, address: str) -> EssentialConfig:
    monkeypatch.setenv("CIRIS_DB_URL", address)
    config = EssentialConfig()
    config.load_env_vars()
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [ADDRESS, "sqlite:////somewhere/else.db"])
async def test_the_start_fails_and_says_why(monkeypatch: pytest.MonkeyPatch, caplog, address: str) -> None:
    opened = MagicMock()
    monkeypatch.setattr("ciris_engine.logic.persistence.initialize_database", opened)
    runtime = MagicMock(essential_config=_by_environment(monkeypatch, address))

    with pytest.raises(RuntimeError) as told:
        await CIRISRuntime._init_database(runtime)

    assert str(told.value) == NO_DATABASE_BY_ADDRESS
    assert SECRET not in str(told.value) + caplog.text and "example" not in str(told.value) + caplog.text
    opened.assert_not_called()


def test_the_other_reader_of_the_environment_takes_it_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_DB_URL", ADDRESS)
    read = EssentialConfig(**ConfigBootstrap._apply_env_overrides({}))
    with pytest.raises(RuntimeError, match="doesn't read one any more"):
        get_sqlite_db_full_path(read)


def test_without_one_it_is_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.delenv("CIRIS_DB_URL", raising=False)
    config = EssentialConfig()
    config.database.main_db = tmp_path / "ciris_engine.db"
    assert get_sqlite_db_full_path(config) == str(tmp_path / "ciris_engine.db")


def _names_an_address(node: ast.AST) -> bool:
    """Is an address the VALUE being written? `"set" if database_url else "not set"` writes a word, not the address."""
    if isinstance(node, ast.IfExp):
        return _names_an_address(node.body) or _names_an_address(node.orelse)
    if isinstance(node, (ast.Compare, ast.BoolOp, ast.UnaryOp)):
        return False
    if isinstance(node, ast.Name):
        return node.id in ADDRESSES
    if isinstance(node, ast.Attribute):
        return node.attr in ADDRESSES or _names_an_address(node.value)
    return any(_names_an_address(child) for child in ast.iter_child_nodes(node))


def _is_written(node: ast.AST) -> ast.Call | None:
    """The call, if it is one that writes: a log line, a print, or an exception, which is a log line one step later."""
    if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
        return node.exc
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
        return node
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        levels = {"info", "debug", "warning", "error", "critical", "exception"}
        if node.func.attr in levels and getattr(node.func.value, "id", "") in {"logger", "log", "logging"}:
            return node
    return None


def _written_addresses(source: str) -> list[int]:
    calls = (_is_written(node) for node in ast.walk(ast.parse(source)))
    return [
        c.lineno for c in calls if c and any(_names_an_address(a) for a in [*c.args, *(k.value for k in c.keywords)])
    ]


def test_no_line_of_the_engine_writes_such_an_address() -> None:
    """GHSA-jghc-9g86-xg7c: one of them was in the log of every start, and with it the password."""
    found = {str(py): _written_addresses(py.read_text(encoding="utf-8")) for py in ENGINE.rglob("*.py")}
    assert {py: lines for py, lines in found.items() if lines} == {}


@pytest.mark.parametrize(
    "line, lines",
    [
        ('logger.info(f"Using {config.database.database_url}")', [1]),
        ('raise ValueError(f"not an address: {db_url}")', [1]),
        ('print("connecting", connection_string)', [1]),
        ('logger.info("set" if database_url else "not set")', []),
    ],
)
def test_and_one_that_did_would_be_found(line: str, lines: list[int]) -> None:
    assert _written_addresses(line) == lines
