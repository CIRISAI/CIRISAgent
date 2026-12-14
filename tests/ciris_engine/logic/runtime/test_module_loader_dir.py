"""ModuleLoader finds the adapters package wherever the agent is started from (not only a checkout's root).

The harness's linux leg runs the installed wheel from its own work directory. With the old relative default
(`Path("ciris_adapters")`) the mock LLM module's manifest was not found there, so setup's resume built the real LLM
client under --mock-llm and the runtime shut down.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import ciris_adapters
from ciris_engine.logic.runtime.module_loader import ModuleLoader, default_modules_dir


def test_the_default_is_the_imported_package_not_the_working_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    d = ModuleLoader().modules_dir
    assert d.is_absolute()
    assert d == Path(ciris_adapters.__file__).resolve().parent
    assert (d / "mock_llm" / "manifest.json").is_file()


def test_the_mock_llm_module_loads_from_another_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    loader = ModuleLoader()
    assert loader.load_module("mock_llm")
    assert "mock_llm" in loader.mock_modules


def test_an_explicit_directory_still_wins(tmp_path: Path) -> None:
    assert ModuleLoader(tmp_path).modules_dir == tmp_path
    assert default_modules_dir() != tmp_path


@pytest.mark.parametrize("name", ["mock_llm"])
def test_a_missing_module_is_reported_not_raised(tmp_path: Path, name: str) -> None:
    assert ModuleLoader(tmp_path).load_module(name) is False
