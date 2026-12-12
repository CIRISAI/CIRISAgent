"""Mobile setup records <home>/data as the data dir, the directory the node keeps its keyring in.

iPhone, 3.0.3, set up without AI: setup wrote CIRIS_DATA_DIR=<home>, the next launch loaded it, persist opened
<home>/keyring (empty) while the sealed seed sat in <home>/data/keyring, and refused to re-mint: Engine Failed to Start.
"""

from __future__ import annotations

import pytest
from dotenv import dotenv_values

from ciris_engine.logic.setup.wizard import create_env_file
from ciris_engine.logic.utils import path_resolution


@pytest.mark.parametrize("platform_flag", ["is_android", "is_ios"])
def test_mobile_env_data_dir_is_home_data(tmp_path, mocker, monkeypatch, platform_flag):
    home = tmp_path / "Documents" / "ciris"
    env_file = home / ".env"
    home.mkdir(parents=True)
    monkeypatch.setattr(path_resolution, "is_android", lambda: platform_flag == "is_android")
    monkeypatch.setattr(path_resolution, "is_ios", lambda: platform_flag == "is_ios")
    monkeypatch.setattr(path_resolution, "get_ciris_home", lambda: home)
    mocker.patch("ciris_engine.logic.setup.first_run.get_default_config_path", return_value=env_file)

    create_env_file(llm_provider="openai", llm_api_key="k", llm_base_url="", llm_model="m")
    env = dotenv_values(env_file)

    assert env["CIRIS_DATA_DIR"] == str(home / "data")
    assert env["CIRIS_DB_PATH"] == str(home / "data" / "ciris_engine.db")
