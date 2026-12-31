"""A release tag builds a signed Windows installer (owner, 2026-12-30), and nothing but the owner's yes lets it be signed.

3.1.5's was signed by hand after the release. The signing itself is in CIRISServer's desktop-installers.yml; here it is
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


@pytest.mark.parametrize("workflow,job", [("build.yml", "desktop-installers"), ("try-installers.yml", "installers")])
def test_the_tag_and_the_trial_ask_for_the_same_signed_installers(workflow: str, job: str) -> None:
    call = _jobs(workflow)[job]
    assert call["uses"] == INSTALLERS and call["with"]["sign"] is True
    assert call["permissions"] == {"contents": "read", "id-token": "write"}


def test_the_trial_is_started_by_hand_and_runs_from_main() -> None:
    trial = yaml.safe_load((WORKFLOWS / "try-installers.yml").read_text(encoding="utf-8"))
    assert list(trial[True]) == ["workflow_dispatch"]  # PyYAML reads `on` as true
    assert "github.ref == 'refs/heads/main'" in trial["jobs"]["installers"]["if"]


def test_only_these_jobs_can_sign() -> None:
    """Azure trusts the `windows-signing` environment and nothing else. A job more that enters it is a door more."""
    signers = {
        (path.name, job)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job, body in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
        if "windows-signing" in str(body.get("environment", "")) or (body.get("with") or {}).get("sign")
    }
    assert signers == {
        ("build.yml", "desktop-installers"),
        ("sign-release-installer.yml", "sign"),
        ("try-installers.yml", "installers"),
    }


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
