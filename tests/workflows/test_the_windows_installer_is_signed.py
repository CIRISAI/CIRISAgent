"""A release tag builds a signed Windows installer (owner, 2026-12-30), and nothing but a release tag can have one signed.

Nobody is asked any more (owner, 2027-01-01), so what is signed has to be held here: the one job that may, on a tag that
is on main and names the version in the code. The signing itself is in CIRISServer's desktop-installers.yml; here it is
asked for, and a tag whose pinned server can't be signed is refused before anything is out.
"""

import re
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
INSTALLERS = "CIRISAI/CIRISServer/.github/workflows/desktop-installers.yml@main"


def _jobs(name: str) -> Dict[str, Any]:
    jobs: Dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
    return jobs


def test_the_tag_asks_for_signed_installers_once_the_gate_is_passed() -> None:
    call = _jobs("build.yml")["desktop-installers"]
    assert call["uses"] == INSTALLERS
    assert call["with"]["sign"] is True
    assert call["needs"] == "release-gate"
    assert call["permissions"] == {"contents": "read", "id-token": "write"}


def test_the_trial_builds_the_same_installers_and_signs_none() -> None:
    """It takes any commit, so nothing of it may carry the company's name."""
    call = _jobs("try-installers.yml")["installers"]
    assert call["uses"] == INSTALLERS
    assert "sign" not in call["with"]


def test_only_these_jobs_can_sign() -> None:
    """Azure trusts the `windows-signing` environment and nothing else. A job more that enters it is a door more."""
    signers = {
        (path.name, job)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job, body in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
        if "windows-signing" in str(body.get("environment", "")) or (body.get("with") or {}).get("sign")
    }
    assert signers == {("build.yml", "desktop-installers")}


def test_the_public_policy_says_what_is_done() -> None:
    readme = (WORKFLOWS.parents[1] / "README.md").read_text(encoding="utf-8")
    policy = " ".join(readme[readme.index("## Code signing policy") :].split("\n---\n")[0].split())
    assert "approved by hand" not in policy
    assert "signed only in the run of a release tag, and only if the tagged commit is on the main branch" in policy


@pytest.mark.parametrize(
    "script,passes",
    [
        ("#ifdef Sign\nSignTool=cirissign\nSignedUninstaller=yes\n#endif\n", True),
        (";   SignTool=cirissign\n;   SignedUninstaller=yes\n", False),  # ciris-server up to 0.7.11: only a remark
    ],
)
def test_a_tag_whose_server_cannot_be_signed_is_refused(tmp_path: Path, script: str, passes: bool) -> None:
    gate = {step.get("name"): step for step in _jobs("build.yml")["release-gate"]["steps"]}
    run = gate["Can the Windows installer be signed with the pinned server's files"]["run"]
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "build.yml").write_text("    with:\n      server_ref: v0.7.12\n")
    (tmp_path / "file.iss").write_text(script)
    asked = tmp_path / "asked"
    curl = f'curl() {{ echo "$*" > {asked}; cp {tmp_path}/file.iss "${{@: -1}}"; }}\n'
    env = {"RUNNER_TEMP": str(tmp_path), "PATH": "/usr/bin:/bin"}
    done = subprocess.run(["bash", "-c", curl + run], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
    assert re.search(r"/CIRISServer/v0\.7\.12/installers/desktop/windows/ciris\.iss", asked.read_text())
