"""The Mac installers are signed by hand after the release run, so the run must not put the unsigned ones on the page.

The publishing step is run here as it stands in build.yml, with a `gh` that only writes down what it was given.
"""

import hashlib
import os
import subprocess
from pathlib import Path
from typing import List, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WINDOWS, LINUX = "CIRIS-Setup-3.1.6-x64.exe", "CIRIS-3.1.6-linux-x86_64.tar.gz"
ARM, INTEL = "CIRIS-3.1.6-macos-arm64.dmg", "CIRIS-3.1.6-macos-x86_64.dmg"


def publishing_step() -> str:
    jobs = yaml.safe_load((ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8"))["jobs"]
    (step,) = [s for s in jobs["publish-desktop-payload"]["steps"] if s.get("name") == "Upload to the release"]
    return str(step["run"])


def publish(place: Path, *installers: str) -> Tuple[List[str], str]:
    """What the step hands to `gh release upload`, and what it writes into the run's summary."""
    (place / "bin").mkdir()
    gh = place / "bin" / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > asked.txt\n')
    gh.chmod(0o755)
    (place / "dist-payload").mkdir()
    (place / "dist-payload" / "payload-linux.tar.zst").write_text("payload")
    if installers:
        (place / "dist-installers").mkdir()
        for name in installers:
            (place / "dist-installers" / name).write_text(f"the installer {name}")
    (place / "summary.md").touch()
    env = {
        "PATH": f"{place / 'bin'}:{os.environ['PATH']}",
        "GITHUB_REF_NAME": "v3.1.6-stable",
        "GITHUB_REPOSITORY": "CIRISAI/CIRISAgent",
        "GITHUB_STEP_SUMMARY": str(place / "summary.md"),
        "GH_TOKEN": "none",
    }
    ran = subprocess.run(["bash", "-e", "-c", publishing_step()], cwd=place, env=env, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    return (place / "asked.txt").read_text().splitlines(), (place / "summary.md").read_text()


def test_the_unsigned_ones_are_not_uploaded_and_everything_else_is(tmp_path: Path) -> None:
    asked, _ = publish(tmp_path, WINDOWS, LINUX, ARM, INTEL)
    assert asked[:3] == ["release", "upload", "v3.1.6-stable"]
    assert not [name for name in asked if name.endswith(".dmg")]
    for name in (f"dist-installers/{WINDOWS}", f"dist-installers/{LINUX}", "dist-payload/payload-linux.tar.zst"):
        assert name in asked


def test_the_public_checksums_name_only_what_is_public(tmp_path: Path) -> None:
    publish(tmp_path, WINDOWS, LINUX, ARM, INTEL)
    listed = (tmp_path / "CIRIS-3.1.6-installers.SHA256SUMS").read_text()
    assert WINDOWS in listed
    assert LINUX in listed
    assert ".dmg" not in listed


def test_whoever_signs_them_finds_their_checksums_in_the_run(tmp_path: Path) -> None:
    _, summary = publish(tmp_path, WINDOWS, ARM, INTEL)
    for name in (ARM, INTEL):
        assert f"{hashlib.sha256(f'the installer {name}'.encode()).hexdigest()}  {name}" in summary


@pytest.mark.parametrize("installers", [(WINDOWS, LINUX), (ARM,), ()])
def test_a_release_with_fewer_installers_still_goes_out(tmp_path: Path, installers: Tuple[str, ...]) -> None:
    asked, summary = publish(tmp_path, *installers)
    assert "dist-payload/payload-linux.tar.zst" in asked
    assert ("to be signed by hand" in summary) is (ARM in installers)


def test_the_release_run_waits_for_no_mac_signing_secret() -> None:
    """The environment `mac-signing` is empty and stays so (Eric, 2026-12-31)."""
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert "mac-signing" not in workflow.read_text(encoding="utf-8"), workflow.name
