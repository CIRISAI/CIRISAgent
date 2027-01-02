"""An agent up to 2.8 made its own tables in ciris_engine.db. Persist refuses such a file, and nothing started (#1447)."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ciris_engine.logic.persistence.db import core, store_before_persist
from ciris_engine.logic.persistence.db.store_before_persist import FOLDER, set_aside

OLD = ("tasks", "thoughts", "graph_nodes", "schema_migrations")


def _store(path: Path, tables: tuple[str, ...], word: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        for table in tables:
            db.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, content TEXT)")
        if word:
            db.execute(f"INSERT INTO {tables[0]} VALUES ('t1', ?)", (word,))
    return path


def _words(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute("SELECT content FROM tasks")]


def test_the_old_database_is_moved_and_whole(tmp_path):
    db = _store(tmp_path / "ciris_engine.db", OLD, "copperfinch")
    folder = set_aside(db)
    assert folder == tmp_path / FOLDER
    assert not db.exists() and _words(folder / db.name) == ["copperfinch"]


def test_what_was_written_last_goes_with_it(tmp_path):
    """The last rows of an app that was simply closed are still in the -wal file."""
    db = _store(tmp_path / "ciris_engine.db", OLD)
    still_open = sqlite3.connect(db)
    still_open.execute("PRAGMA journal_mode=WAL")
    still_open.execute("INSERT INTO tasks VALUES ('t2', 'written last')")
    still_open.commit()
    folder = set_aside(db)
    still_open.close()
    assert folder is not None and _words(folder / db.name) == ["written last"]
    assert [p.name for p in tmp_path.iterdir()] == [FOLDER]


def test_a_second_old_database_does_not_replace_the_first(tmp_path):
    set_aside(_store(tmp_path / "ciris_engine.db", OLD, "first"))
    second = set_aside(_store(tmp_path / "ciris_engine.db", OLD, "second"))
    assert _words(tmp_path / FOLDER / "ciris_engine.db") == ["first"]
    assert second is not None and _words(second / "ciris_engine.db") == ["second"]


def test_a_move_that_was_cut_off_is_finished_in_the_same_folder(tmp_path):
    db = _store(tmp_path / "ciris_engine.db", OLD, "whole")
    (tmp_path / FOLDER).mkdir()
    (tmp_path / FOLDER / "ciris_engine.db-wal").write_bytes(b"")
    assert set_aside(db) == tmp_path / FOLDER


def test_a_file_somebody_still_holds_is_asked_for_again(tmp_path, monkeypatch):
    """Windows: the engine that refused it lets go of it a moment later."""
    db, real, refused = _store(tmp_path / "ciris_engine.db", OLD, "held"), Path.replace, []

    def replace(self, target):
        if self.name == "ciris_engine.db" and len(refused) < 3:
            refused.append(self.name)
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(store_before_persist.time, "sleep", lambda _: None)
    folder = set_aside(db)
    assert len(refused) == 3 and folder is not None and _words(folder / db.name) == ["held"]


@pytest.mark.parametrize(
    "said, moved",
    [
        ("store: a file that persist did not create: an agent from before 2.9 made it", True),
        ("store: a file that persist did not create", False),  # somebody else's, named by CIRIS_DB_PATH
        ("database disk image is malformed", False),
    ],
)
def test_only_what_an_agent_made_is_moved(tmp_path, monkeypatch, said: str, moved: bool) -> None:
    db = _store(tmp_path / "data" / "ciris_engine.db", OLD, "copperfinch")
    tries: list[str] = []

    def opens(construct, dsn, bump_stack=False):
        tries.append(dsn)
        if db.exists():
            raise RuntimeError(said)
        raise LookupError("opened anew")  # the start goes on from here

    monkeypatch.setattr(core, "_construct_engine_bounded", opens)
    monkeypatch.setattr("ciris_engine.logic.persistence.models.graph._engine", None)
    with pytest.raises(LookupError if moved else RuntimeError):
        core._bootstrap_persist_engine(str(db))
    assert len(tries) == (2 if moved else 1)
    assert _words(tmp_path / "data" / FOLDER / db.name if moved else db) == ["copperfinch"]


class TestTheStart:
    """With the real engine: what a person has who updates from such a version."""

    @pytest.mark.xfail(strict=True, reason="Persist says who made the file from 64.0.0 on. Then this mark has to go.")
    def test_it_begins_anew_and_keeps_the_old_file(self, tmp_path):
        db = _store(tmp_path / "data" / "ciris_engine.db", OLD, "copperfinch")
        core.initialize_database(str(db))
        assert _words(tmp_path / "data" / FOLDER / db.name) == ["copperfinch"]

    def test_somebody_elses_database_is_still_refused(self, tmp_path):
        db = _store(tmp_path / "data" / "ciris_engine.db", ("tasks", "invoices"), "theirs")
        with pytest.raises(RuntimeError, match="persist did not create"):
            core.initialize_database(str(db))
        assert _words(db) == ["theirs"]
