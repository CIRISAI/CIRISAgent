"""Somebody goes back to an older CIRIS after the store has gone on: it says so, in words, and leaves the data alone."""

import pytest

from ciris_engine.logic.persistence.db import core

#: What Persist says, word for word (3.1.4 on a store that server 0.7.11 has opened, 2026-12-28).
FROM_THE_STORE = (
    "migrations: migration: sqlite migrations: migration V318__ceg_room_rows is missing from the filesystem"
)


#: The words of the store of Persist 64.0.0, named by Persist on 2027-01-01 and held there by a test. What stands
#: around them is made up.
FROM_THE_NEW_STORE = "store: a newer version wrote this store (format 3, this version reads up to 2)"


@pytest.mark.parametrize(
    "said, newer",
    [
        (FROM_THE_STORE, True),
        (FROM_THE_NEW_STORE, True),
        ("migrations: migration: database is locked", False),
        ("disk I/O error", False),
    ],
)
def test_the_start_says_that_the_data_is_newer_than_this_version(monkeypatch, tmp_path, said: str, newer: bool) -> None:
    def refuses(_db_path: str) -> None:
        raise RuntimeError(said)

    monkeypatch.setattr(core, "_bootstrap_persist_engine", refuses)
    with pytest.raises(RuntimeError) as told:
        core.initialize_database(str(tmp_path / "ciris_engine.db"))
    if newer:
        assert "newer version of CIRIS" in str(told.value) and "Nothing was changed" in str(told.value)
        assert str(told.value.__cause__) == said  # what the store said stays in the log
    else:
        assert str(told.value) == said
