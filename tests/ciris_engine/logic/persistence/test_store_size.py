"""The store is a folder from Persist 64 on, and its size is what the app and the metrics show."""

from pathlib import Path

from ciris_engine.logic.persistence.store_size import store_size
from ciris_engine.logic.utils.busy_probe import _sizes


def test_a_file_with_its_log_or_a_folder(tmp_path: Path) -> None:
    file = tmp_path / "ciris_engine.db"
    assert store_size(None) == store_size(file) == 0
    file.write_bytes(b"x" * 100)
    (tmp_path / "ciris_engine.db-wal").write_bytes(b"x" * 10)
    assert store_size(str(file)) == 110

    file.write_bytes(b"")
    (tmp_path / "ciris_engine.db-wal").unlink()
    parts = tmp_path / "ciris_engine.db.ceg" / "parts"
    parts.mkdir(parents=True)
    (parts / "one").write_bytes(b"x" * 300)
    (parts.parent / "lock").write_bytes(b"")
    (parts / "link").symlink_to("/dev/zero")
    assert 300 <= store_size(file) < 400, "a link counts as itself"
    assert dict(_sizes(file))["store"] == store_size(file)
