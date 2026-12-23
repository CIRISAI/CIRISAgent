"""The full-store check must say no to the phone of 2026-12-23: a check that passes that proves nothing."""

import sqlite3
from pathlib import Path

import pytest

from tools.release import check_full_store as full
from tools.release.check_full_store import Reading, add_rows, judge, pack

SMALL = Reading(
    stage="small", rows=100, lists={"/v1/communities": 40.0, "/v1/contacts": 9.0}, six_at_once=16.0, write=30.0
)


def _big(communities: float = 45.0, contacts: float = 12.0, six: float = 20.0, write: float = 35.0, quiet=20.0) -> Reading:
    lists = {"/v1/communities": communities, "/v1/contacts": contacts}
    return Reading(
        stage="again", rows=14_000, lists=lists, six_at_once=six, write=write, long_room=96.0, quiet_after_s=quiet
    )


def test_a_store_that_costs_nothing_passes() -> None:
    assert judge(SMALL, _big(), 60.0) == []


@pytest.mark.parametrize(
    "big, said",
    [
        (_big(communities=341.0), "/v1/communities took 341 ms"),
        (_big(contacts=90.0), "/v1/contacts took 90 ms"),
        (_big(six=247.0), "six at once took 247 ms"),
        (_big(write=125.0), "a message sent took 125 ms"),
        (_big(quiet=180.0), "quiet after: 180 s"),
        (_big(quiet=None), "quiet after: never"),
    ],
)
def test_each_way_of_being_slow_fails(big: Reading, said: str) -> None:
    wrong = judge(SMALL, big, 60.0)
    assert len(wrong) == 1 and said in wrong[0]


def test_nothing_to_compare_is_a_failure() -> None:
    assert len(judge(Reading("small", 0), _big(), 60.0)) == 4


def test_it_refuses_a_machine_on_a_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(full, "on_a_network", lambda: ["eth0"])
    monkeypatch.setattr(full, "Agent", lambda *a: pytest.fail("the agent was started on a network"))
    with pytest.raises(full.CheckFailed, match="eth0"):
        full.check(tmp_path / "work", tmp_path / "rows.db")


def _store(path: Path, statements: int, more_columns: str = "") -> Path:
    with sqlite3.connect(path) as db:
        db.execute(f"create table ceg_statements (statement_id text primary key, bytes blob{more_columns})")
        db.execute("create table federation_keys (key_id text primary key)")
        db.execute("create table ceg_row_names (row_id text, named_row_id text)")
        db.execute("create table ceg_changes (seq integer primary key, row_id text)")
        db.execute("create table ceg_generation (seq integer)")
        db.execute("insert into ceg_generation values (0)")
        for event in ("insert", "update"):  # as CIRISPersist's store has them
            db.execute(
                f"create trigger ceg_generation_{event} after {event} on ceg_statements begin "
                "update ceg_generation set seq = seq + 1; "
                "insert into ceg_changes (seq, row_id) select seq, new.statement_id from ceg_generation; end"
            )
        for n in range(statements):
            db.execute("insert into ceg_statements (statement_id, bytes) values (?, ?)", (f"{path.stem}-{n}", b"x"))
    return path


def test_the_rows_go_in_beside_the_owners_and_a_newer_store_may_have_more_columns(tmp_path: Path) -> None:
    rows = tmp_path / "rows.db"
    assert pack(_store(tmp_path / "made.db", 5), rows) == 5
    store = _store(tmp_path / "home.db", 3, ", proven_at integer")
    assert add_rows(store, rows) == (3, 8)
    with sqlite3.connect(store) as db:
        counter, newest = db.execute("select (select seq from ceg_generation), max(seq) from ceg_changes").fetchone()
        assert counter == newest == 8, "a change number ahead of the store's counter stops a later update of the store"
        db.execute("update ceg_statements set proven_at = 1")  # what a migration does to every row
    assert add_rows(store, rows)[1] == 8, "the same rows a second time change nothing"
