"""A test run never reaches the home of the person at this machine, nor the machine's TPM (tests/conftest.py)."""

import os
from pathlib import Path

from ciris_engine.logic.utils.path_resolution import ensure_ciris_home_env, get_ciris_home, get_secrets_home


def _the_persons_own() -> list[Path]:
    home = Path.home()
    return [home / "ciris", home / ".ciris", home / ".local" / "share" / "ciris-verify"]


def _is_under(path: Path, folder: Path) -> bool:
    return path.resolve() == folder.resolve() or folder.resolve() in path.resolve().parents


def test_the_home_is_named_before_any_test_runs():
    home = Path(os.environ["CIRIS_HOME"])
    assert home.is_absolute()
    assert not any(_is_under(home, own) for own in _the_persons_own())
    assert get_ciris_home().resolve() == home.resolve()
    assert get_secrets_home().resolve() == (home / "secrets").resolve()


def test_the_keys_go_into_that_home():
    home = Path(os.environ["CIRIS_HOME"])
    assert Path(os.environ["CIRIS_DATA_DIR"]) == home / "data"
    assert _is_under(Path(os.environ["XDG_DATA_HOME"]), home)
    assert "CIRIS_KEY_PATH" not in os.environ


def test_the_tpm_plugin_is_one_that_cannot_be_loaded():
    plugin = os.environ["CIRIS_TPM_PLUGIN"]
    assert plugin, "an empty value counts as unset"
    assert os.path.isabs(plugin), "a bare name is searched for"
    assert not os.path.exists(plugin)


def test_a_test_that_stands_elsewhere_still_has_this_home(monkeypatch, tmp_path):
    """The hole itself: from a folder that is no checkout the home used to resolve to ~/ciris, and stay so."""
    home = Path(os.environ["CIRIS_HOME"])
    for name in ("CIRIS_HOME", "CIRIS_DATA_DIR"):
        monkeypatch.setenv(name, os.environ[name])  # ensure_ciris_home_env writes both; put them back afterwards
    monkeypatch.chdir(tmp_path)

    resolved = ensure_ciris_home_env()

    assert resolved.resolve() == home.resolve()
    assert Path(os.environ["CIRIS_DATA_DIR"]).resolve() == (home / "data").resolve()
    assert not any(_is_under(Path(os.environ["CIRIS_DATA_DIR"]), own) for own in _the_persons_own())
