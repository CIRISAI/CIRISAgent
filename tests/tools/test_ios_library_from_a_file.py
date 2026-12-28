"""The iPhone's server library can come from its build run, hours before the release page is complete, if its sum agrees."""

from __future__ import annotations

import hashlib
import tarfile
from pathlib import Path
from typing import List

import pytest

from tools import update_substrate_libs as tool

SERVER = tool.LIBS["server"]


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    inside = tmp_path / "library.txt"
    inside.write_text("the library", encoding="utf-8")
    path = tmp_path / "ciris-server-v9.9.9-ios.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        tar.add(inside, arcname="library.txt")
    return path


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """What was unpacked for the bundle. The release page must not be asked."""
    seen: List[str] = []

    def bundle(lib: tool.SubstrateLib, unpacked: Path) -> bool:
        seen.extend(sorted(p.name for p in unpacked.iterdir()))
        return False  # far enough

    def asked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the release page was asked")

    monkeypatch.setattr(tool, "bundle_pyo3_module", bundle)
    monkeypatch.setattr(tool, "download_release_tarball", asked)
    monkeypatch.setattr(tool, "verify_tarball_checksum", asked)
    return seen


def test_the_archive_is_taken_when_its_sum_agrees(archive: Path, taken: List[str]) -> None:
    right = hashlib.sha256(archive.read_bytes()).hexdigest()
    tool.update_lib_ios(SERVER, "9.9.9", archive=archive, archive_sha256=right.upper())
    assert taken == ["library.txt"]


@pytest.mark.parametrize("wrong", ["", "0" * 64])
def test_another_sum_stops_it_before_anything_is_unpacked(archive: Path, taken: List[str], wrong: str) -> None:
    assert tool.update_lib_ios(SERVER, "9.9.9", archive=archive, archive_sha256=wrong) is tool.UpdateStatus.FAILED
    assert taken == []


@pytest.mark.parametrize(
    "without",
    ["--ios-archive-sha256", "--lib", "--platform", "version"],
)
def test_it_wants_the_sum_the_library_and_the_version(
    archive: Path, without: str, capsys: pytest.CaptureFixture[str]
) -> None:
    said = {"--ios-archive-sha256": "0" * 64, "--lib": "server", "--platform": "ios", "version": "9.9.9"}
    said.pop(without)
    argv = ["--ios-archive", str(archive)]
    for name, value in said.items():
        argv += [value] if name == "version" else [name, value]
    with pytest.raises(SystemExit) as stopped:
        tool.main(argv)
    assert stopped.value.code == 2
    assert "--ios-archive needs" in capsys.readouterr().err
