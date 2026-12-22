"""The secret an install signs its sessions with lives in that install, so a wipe of it takes it along."""

from pathlib import Path

from ciris_engine.logic.utils.path_resolution import get_secrets_home


def test_two_homes_have_two_secret_folders(tmp_path, monkeypatch):
    found = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv("CIRIS_HOME", str(tmp_path / name))
        found.append(get_secrets_home())
    assert found == [tmp_path / "one" / "secrets", tmp_path / "two" / "secrets"]
    assert Path.home() / "ciris" / "secrets" not in found
