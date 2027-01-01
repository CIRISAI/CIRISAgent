"""The agent opens no database itself: what it keeps is in Persist's store (Eric, 2027-01-01: "no SQL, zero").

`external_data_sql` is the exception by what it is for: an adapter to databases that belong to somebody else, off until
somebody turns it on.
"""

import ast
from pathlib import Path
from typing import Iterator, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = "ciris_adapters/external_data_sql/"
LIBRARIES = {"sqlite3", "aiosqlite", "sqlalchemy", "psycopg", "psycopg2", "asyncpg", "pymysql", "pyodbc"}


def _imports(text: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            yield from (name.name for name in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module


def _who_imports_sql() -> Set[Tuple[str, str]]:
    files = [path for top in ("ciris_engine", "ciris_adapters") for path in (ROOT / top).rglob("*.py")]
    assert len(files) > 500, "the walk no longer sees the agent"
    return {
        (path.relative_to(ROOT).as_posix(), name.split(".")[0])
        for path in [*files, ROOT / "main.py"]
        for name in _imports(path.read_text(encoding="utf-8"))
        if name.split(".")[0] in LIBRARIES
    }


def test_nothing_but_the_adapter_to_other_peoples_databases_imports_sql() -> None:
    found = _who_imports_sql()
    assert {file for file, _ in found if not file.startswith(ADAPTER)} == set()
    assert any(file.startswith(ADAPTER) for file, _ in found), "the walk no longer sees an import"


def test_no_sql_file_is_in_the_package() -> None:
    assert [str(p) for top in ("ciris_engine", "ciris_adapters") for p in (ROOT / top).rglob("*.sql")] == []
    for recipe in ("setup.py", "installers/windows/ciris-agent.spec"):
        assert "*.sql" not in (ROOT / recipe).read_text(encoding="utf-8"), recipe
