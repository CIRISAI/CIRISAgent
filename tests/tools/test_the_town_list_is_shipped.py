"""The list of towns reaches every install: what is staged for the phones and for the file check must not leave it out.

Up to 3.1.5 it was named ``cities.db``; the staging leaves out every ``.db``, and so the Android app had no list at all.
"""

import subprocess
from pathlib import Path

import pytest

from ciris_engine.logic.utils.places import GEO_DB_PATH
from tools.dev.stage_runtime import CANONICAL_RULES

REPO = Path(__file__).resolve().parents[2]


def test_the_list_is_among_what_is_staged():
    assert GEO_DB_PATH.exists()
    assert not CANONICAL_RULES.is_exempt(GEO_DB_PATH.relative_to(REPO))


def test_its_folder_is_one_android_unpacks():
    """Chaquopy takes only folders with an ``__init__.py`` out of the app, and SQLite needs a real file."""
    marker = GEO_DB_PATH.parent / "__init__.py"
    assert marker.exists()
    assert not CANONICAL_RULES.is_exempt(marker.relative_to(REPO))


def test_the_android_build_refuses_to_go_on_without_it():
    gradle = (REPO / "apps/android/build.gradle").read_text(encoding="utf-8")
    assert f"python-src/{GEO_DB_PATH.relative_to(REPO).as_posix()}" in gradle
    assert "GradleException" in gradle


def test_nothing_else_that_is_shipped_has_an_ending_the_staging_drops():
    """A data file that is in git under a root that is staged, with an ending that is left out, never reaches a phone
    and nobody is told. Runtime databases are not in git, so there should be none."""
    listed = subprocess.run(
        ["git", "ls-files", "--", *CANONICAL_RULES.include_roots], cwd=REPO, capture_output=True, text=True
    )
    if listed.returncode != 0 or not listed.stdout.strip():
        pytest.skip("not a git checkout")
    silent = {"db", "sqlite", "sqlite3", "env", "log", "audit"}
    dropped = [name for name in listed.stdout.splitlines() if Path(name).suffix.lstrip(".") in silent]
    assert dropped == []
