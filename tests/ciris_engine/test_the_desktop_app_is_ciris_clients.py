"""The desktop app that runs is the one in `ciris-client`; our own package has no copy of it any more."""

import sys
import types
from pathlib import Path
from typing import Callable, Optional

import pytest

from ciris_engine import desktop_launcher


class ArtifactUnavailable(RuntimeError):
    """As in ciris_client.artifacts."""


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """An installation with these apps in it: site-packages with our package and, beside it, ciris-client."""
    site = tmp_path / "site-packages"
    (site / "ciris_engine").mkdir(parents=True)
    monkeypatch.setattr(desktop_launcher, "__file__", str(site / "ciris_engine" / "desktop_launcher.py"))

    def install(own: Optional[str] = None, client: Optional[str] = None, says: str = "") -> Path:
        for folder, jar in (
            (site / "ciris_engine" / "desktop_app", own),
            (site / "ciris_client" / "_artifacts", client),
        ):
            if jar:
                folder.mkdir(parents=True)
                (folder / jar).write_bytes(b"jar")

        def artifact_path(kind: str) -> str:
            assert kind == "desktop-uber-jar"
            if says:
                raise ArtifactUnavailable(says)
            return str(site / "ciris_client" / "_artifacts" / str(client))

        package = types.ModuleType("ciris_client")
        package.artifact_path = artifact_path  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "ciris_client", package if client or says else None)
        return site

    return install


def test_it_is_the_one_ciris_client_brings(installed: Callable[..., Path]) -> None:
    site = installed(client="CIRIS-linux-x64-1.8.3.jar")
    assert desktop_launcher.find_desktop_jar() == site / "ciris_client/_artifacts/CIRIS-linux-x64-1.8.3.jar"


@pytest.mark.parametrize(
    "own,client,runs",
    [
        ("CIRIS-linux-x64-1.8.2.jar", "CIRIS-linux-x64-1.8.10.jar", "ciris_client"),  # left over from 3.1.5
        ("CIRIS-linux-x64-1.9.0.jar", "CIRIS-linux-x64-1.8.10.jar", "ciris_engine"),  # a test of a newer build
        ("CIRIS-linux-x64-1.8.2.jar", "CIRIS-linux-x64-1.8.2.jar", "ciris_engine"),  # put there on purpose
    ],
)
def test_a_copy_of_ours_runs_only_if_it_is_not_older(
    installed: Callable[..., Path], own: str, client: str, runs: str
) -> None:
    site = installed(own=own, client=client)
    found = desktop_launcher.find_desktop_jar()
    assert found is not None
    assert found.relative_to(site).parts[0] == runs


def test_where_there_is_no_app_the_person_reads_why(
    installed: Callable[..., Path], capsys: pytest.CaptureFixture[str]
) -> None:
    installed(says="this ciris-client has no desktop app for Linux on ARM")
    assert desktop_launcher.find_desktop_jar() is None
    assert desktop_launcher.launch_desktop_app() == 1
    said = capsys.readouterr().err
    assert "no desktop app for Linux on ARM" in said
    assert "ciris-agent --server" in said


def test_without_ciris_client_it_says_that(installed: Callable[..., Path]) -> None:
    installed()
    assert desktop_launcher.client_jar() == (None, "The package ciris-client is not installed.")
    assert desktop_launcher.find_desktop_jar() is None


def test_an_app_that_is_only_promised_is_not_run(installed: Callable[..., Path]) -> None:
    """ciris-client's list names a file that is gone from the disk: the copy runs, and without one there is none."""
    site = installed(own="CIRIS-linux-x64-1.8.2.jar", client="CIRIS-linux-x64-1.8.3.jar")
    (site / "ciris_client/_artifacts/CIRIS-linux-x64-1.8.3.jar").unlink()
    assert desktop_launcher.find_desktop_jar() == site / "ciris_engine/desktop_app/CIRIS-linux-x64-1.8.2.jar"
    (site / "ciris_engine/desktop_app/CIRIS-linux-x64-1.8.2.jar").unlink()
    assert desktop_launcher.find_desktop_jar() is None


def test_the_app_finds_the_libraries_for_calls_from_there(installed: Callable[..., Path]) -> None:
    """Its manifest names them as `../../ciris_holon/...`: both folders are two below site-packages."""
    site = installed(own="CIRIS-linux-x64-1.8.2.jar", client="CIRIS-linux-x64-1.8.3.jar")
    for folder in ("ciris_engine/desktop_app", "ciris_client/_artifacts"):
        assert (site / folder / "../../ciris_holon").resolve() == (site / "ciris_holon").resolve()
