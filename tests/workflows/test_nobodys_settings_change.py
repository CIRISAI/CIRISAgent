"""A test that writes into the settings of the checkout, or of the developer's own agent, fails by name.

Two test files started the QA runner's server for show, and left a `.env` with the mock LLM in the project folder. About
thirty later tests then failed or not, depending on the order; GitHub's eight fresh checkouts hid it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

from tests.fixtures import settings_file

ROOT = Path(__file__).resolve().parents[2]


def _write_text(path: Path, aside: Path) -> None:
    path.write_text("A=1\n", encoding="utf-8")


def _append(path: Path, aside: Path) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write("A=1\n")


def _low_level(path: Path, aside: Path) -> None:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))


def _put_in_its_place(path: Path, aside: Path) -> None:
    aside.write_text("A=1\n", encoding="utf-8")
    os.replace(aside, path)


@pytest.mark.parametrize("settings", settings_file.SOMEBODYS_SETTINGS, ids=["the checkout", "the own agent"])
@pytest.mark.parametrize("write", [_write_text, _append, _low_level, _put_in_its_place])
def test_every_way_of_writing_is_refused(settings: str, write: Callable[[Path, Path], None], tmp_path: Path) -> None:
    path = Path(settings)
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(PermissionError, match="a test may not write into"):
        write(path, tmp_path / "aside")
    settings_file._refused.clear()  # it was meant to happen here
    assert (path.read_bytes() if path.exists() else None) == before


def test_a_home_of_ones_own_takes_them(own_home: Path) -> None:
    from ciris_engine.logic.utils.path_resolution import get_env_file_path, sync_env_var

    (own_home / ".env").write_text('CIRIS_CONFIGURED="true"\n', encoding="utf-8")
    assert get_env_file_path() == own_home / ".env"
    try:
        assert sync_env_var("CIRIS_TEST_OF_THE_SETTINGS", "kept")
    finally:
        os.environ.pop("CIRIS_TEST_OF_THE_SETTINGS", None)
    assert "CIRIS_TEST_OF_THE_SETTINGS" in (own_home / ".env").read_text(encoding="utf-8")


def test_who_swallows_the_error_fails_by_name(tmp_path: Path) -> None:
    (tmp_path / "ciris").mkdir()
    (tmp_path / "conftest.py").write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('settings_file', {str(ROOT / 'tests/fixtures/settings_file.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "nobodys_settings_change = module.nobodys_settings_change\n",
        encoding="utf-8",
    )
    (tmp_path / "test_two.py").write_text(
        "from pathlib import Path\n"
        "def test_the_quiet_one():\n"
        "    try:\n"
        "        (Path.home() / 'ciris' / '.env').write_text('A=1')\n"
        "    except Exception:\n"
        "        pass\n"
        "def test_the_next_one():\n"
        "    pass\n",
        encoding="utf-8",
    )
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-rA", str(tmp_path)],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "ERROR test_two.py::test_the_quiet_one" in ran.stdout, ran.stdout + ran.stderr
    assert "PASSED test_two.py::test_the_next_one" in ran.stdout, ran.stdout
    assert "1 error" in ran.stdout
    assert not (tmp_path / "ciris" / ".env").exists()
