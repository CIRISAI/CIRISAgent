"""The long upgrade's check: it fails when something is lost, and when there is nothing to lose."""

import sqlite3
import sys

import pytest

from tools.release import check_longjump_state as check


def _home(folder, accounts, nodes, table="cirislens_wa_cert"):
    folder.mkdir()
    with sqlite3.connect(folder / "ciris_engine.db") as db:
        db.execute(f"CREATE TABLE {table} (name TEXT, active INTEGER)")
        db.executemany(f"INSERT INTO {table} VALUES (?, ?)", accounts)
        db.execute("CREATE TABLE cirisgraph_nodes (id INTEGER)")
        db.executemany("INSERT INTO cirisgraph_nodes VALUES (?)", [(n,) for n in range(nodes)])
    return folder


def _run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["check", *map(str, args)])
    return check.main()


OWNER, OBSERVER = ("somebody", 1), ("apiplatform_observer", 1)


@pytest.mark.parametrize("table", check.ACCOUNTS)
@pytest.mark.parametrize(
    "accounts, nodes, code",
    [
        ([OWNER, OBSERVER], 5, 0),  # the same
        ([OWNER, OBSERVER, ("another", 1)], 9, 0),  # more
        ([OBSERVER], 5, 1),  # the owner's account is gone
        ([("somebody", 0), OBSERVER], 5, 1),  # or switched off
        ([OWNER, OBSERVER], 4, 1),  # one thing it remembered is gone
    ],
)
def test_what_was_there_must_still_be_there(monkeypatch, tmp_path, table, accounts, nodes, code):
    old, new, kept = (
        _home(tmp_path / "old", [OWNER, OBSERVER], 5, table),
        _home(tmp_path / "new", accounts, nodes, table),
        tmp_path / "before",
    )
    assert _run(monkeypatch, "--home", old, "--emit-baseline", kept) == 0
    assert _run(monkeypatch, "--home", new, "--baseline", kept) == code


def test_a_new_store_beside_the_old_one_is_found(monkeypatch, tmp_path):
    old, kept = _home(tmp_path / "old", [OWNER, OBSERVER], 5), tmp_path / "before"
    (tmp_path / "new").mkdir()
    with sqlite3.connect(tmp_path / "new" / "ciris_engine.db") as db:
        db.execute("CREATE TABLE something_else (id INTEGER)")
    assert _run(monkeypatch, "--home", old, "--emit-baseline", kept) == 0
    assert _run(monkeypatch, "--home", tmp_path / "new", "--baseline", kept) == 1


@pytest.mark.parametrize("accounts, nodes", [([OBSERVER], 5), ([OWNER], 0)])
def test_an_old_database_with_nothing_to_lose_tests_nothing(monkeypatch, tmp_path, accounts, nodes):
    assert (
        _run(monkeypatch, "--home", _home(tmp_path / "old", accounts, nodes), "--emit-baseline", tmp_path / "before")
        == 1
    )


def test_no_database_is_an_error(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        _run(monkeypatch, "--home", tmp_path, "--baseline", tmp_path / "before")
