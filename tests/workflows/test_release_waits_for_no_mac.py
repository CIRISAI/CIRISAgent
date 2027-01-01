"""A release gets onto PyPI, into the registry of images and onto GitHub without a Mac.

GitHub can be without a free Apple-silicon machine for hours and drops the job then (2026-12-24). The Mac's wheel was
packed on one and held back every file of a release; it is packed on Linux now. The installers for the Mac do need one,
and nothing else waits for them.
"""

from pathlib import Path
from typing import Any, Dict, List

import pytest

yaml = pytest.importorskip("yaml")

BUILD = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "build.yml"


def macs_before(jobs: Dict[str, Any], name: str) -> List[str]:
    """The jobs that must be through before `name`, itself included, and run on a Mac in any of their legs."""
    todo, seen = [name], set()
    while todo:
        job = todo.pop()
        if job not in seen:
            seen.add(job)
            needs = jobs[job].get("needs") or []
            todo += [needs] if isinstance(needs, str) else needs
    legs = {
        job: [
            str(jobs[job].get("runs-on")),
            *(str(v) for v in ((jobs[job].get("strategy") or {}).get("matrix") or {}).values()),
        ]
        for job in seen
    }
    return sorted(job for job, machines in legs.items() if any("macos-" in m for m in machines))


@pytest.mark.parametrize("name", ["publish-wheels", "deploy", "android-release"])
def test_what_is_published_waits_for_no_mac(name: str) -> None:
    assert macs_before(yaml.safe_load(BUILD.read_text(encoding="utf-8"))["jobs"], name) == []


def test_a_mac_on_the_way_is_found() -> None:
    jobs = yaml.safe_load(
        """
        wheel: {runs-on: "${{ matrix.os }}", strategy: {matrix: {include: [{os: ubuntu-latest}, {os: macos-15}]}}}
        test: {runs-on: ubuntu-latest}
        gate: {runs-on: macos-latest, needs: test}
        publish: {runs-on: ubuntu-latest, needs: [wheel, gate]}
        """
    )
    assert macs_before(jobs, "publish") == ["gate", "wheel"]
    assert macs_before(jobs, "test") == []


def test_the_release_uploads_the_one_wheel_that_was_checked() -> None:
    """One for every system: a second one for a single system would be taken instead of it there, whatever is in it."""
    jobs = yaml.safe_load(BUILD.read_text(encoding="utf-8"))["jobs"]
    made = {step.get("name"): step for step in jobs["build-wheel"]["steps"]}
    used = {step.get("name"): step for step in jobs["publish-wheels"]["steps"]}
    assert "strategy" not in jobs["build-wheel"]
    assert "build-wheel" in jobs["publish-wheels"]["needs"]
    assert "py3-none-any.whl" in made["It is for every system, without a copy of the desktop app"]["run"]
    kept = made["Upload wheel artifact"]["with"]["name"]
    assert used["Download the wheel"]["with"] == {"name": kept, "path": "dist/"}
    others = [
        job for job, body in jobs.items() for step in body.get("steps", []) if step.get("with", {}).get("name") == kept
    ]
    assert sorted(others) == ["build-wheel", "publish-wheels"]
