"""iOS: .env paths recorded under a previous app container are re-rooted onto the current one.

iPhone 14, agent 3.0.3: in-app reset, setup, a reinstall over existing data (new container UUID), launch, then
"Engine Failed to Start": the keyring opened .../Application/<OLD>/Documents/ciris/keyring ("Operation not
permitted") because setup writes absolute paths into .env and ios_main loads .env over its own.
"""

import importlib.util
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "apps/ios/Resources/app/ciris_ios/ios_main.py"
_spec = importlib.util.spec_from_file_location("ios_main_under_test", _SRC)
ios_main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ios_main)  # stdlib-only at module level

OLD = "/private/var/mobile/Containers/Data/Application/4C0BFF58-AAAA/Documents/ciris"
NEW = Path("/private/var/mobile/Containers/Data/Application/D75B2FB8-BBBB/Documents/ciris")


def test_paths_from_the_previous_container_are_re_rooted():
    env = {
        "CIRIS_HOME": OLD,
        "CIRIS_DATA_DIR": OLD,
        "CIRIS_DB_PATH": OLD + "/ciris_engine.db",
        "SECRETS_DB_PATH": OLD + "/secrets.db",
        "AUDIT_LOG_PATH": OLD + "/audit_logs.jsonl",
        "OPENAI_API_BASE": "https://example.invalid/v1",
    }
    moved = ios_main.rebase_container_paths(NEW, env)
    assert set(moved) == {"CIRIS_HOME", "CIRIS_DATA_DIR", "CIRIS_DB_PATH", "SECRETS_DB_PATH", "AUDIT_LOG_PATH"}
    assert env["CIRIS_DATA_DIR"] == str(NEW)
    assert env["CIRIS_DB_PATH"] == f"{NEW}/ciris_engine.db"
    assert env["OPENAI_API_BASE"] == "https://example.invalid/v1"


def test_current_container_and_unrelated_paths_are_left_alone():
    env = {
        "CIRIS_DATA_DIR": str(NEW),
        "CIRIS_DB_PATH": f"{NEW}/ciris_engine.db",
        "SECRETS_DB_PATH": "/somewhere/else/secrets.db",
        "AUDIT_LOG_PATH": OLD.replace("/ciris", "/cirisx") + "/audit.jsonl",
    }
    before = dict(env)
    assert ios_main.rebase_container_paths(NEW, env) == []
    assert env == before


def test_setup_ios_environment_data_dir_is_home_data_whatever_env_says(tmp_path, monkeypatch):
    """A pre-3.0.4 .env records CIRIS_DATA_DIR=<home>; the launch must still use <home>/data (where the seed is)."""
    home = tmp_path / "Documents" / "ciris"
    home.mkdir(parents=True)
    (home / ".env").write_text(f'CIRIS_DATA_DIR="{home}"\nCIRIS_DB_PATH="{home}/ciris_engine.db"\n')
    monkeypatch.setattr(ios_main.Path, "home", classmethod(lambda cls: tmp_path))
    for k in ("CIRIS_HOME", "CIRIS_DATA_DIR", "CIRIS_DB_PATH", "CIRIS_LOG_DIR"):
        monkeypatch.delenv(k, raising=False)
    import os

    ios_main.setup_ios_environment()
    assert os.environ["CIRIS_DATA_DIR"] == str(home / "data")
