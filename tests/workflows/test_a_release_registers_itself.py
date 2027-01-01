"""A release tag's run registers the build by itself: no trial before it, no approval (owner, 2027-01-01).

What a person looked at before the key was used is held here instead. The key is in one job of one workflow, that job runs
nothing the tag brought along, and it gets a tree only when that is, file by file, what PyPI hands out.
"""

import base64
import os
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
JOBS: Dict[str, Any] = yaml.safe_load((WORKFLOWS / "build.yml").read_text(encoding="utf-8"))["jobs"]


def _text(job: str) -> str:
    said: str = yaml.safe_dump(JOBS[job])
    return said


def _script(job: str, step: str) -> str:
    return next(str(s["run"]) for s in JOBS[job]["steps"] if s.get("name", "").startswith(step))


def test_the_pipeline_key_is_in_one_job_of_all_workflows() -> None:
    with_the_key = {
        (path.name, job)
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        for job, body in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items()
        if "CIRIS_PIPELINE_" in yaml.safe_dump(body) or body.get("environment") == "build-registry"
    }
    assert with_the_key == {("build.yml", "register")}


def test_that_job_takes_the_tree_as_data_and_its_script_from_main() -> None:
    said = _text("register")
    assert "stage_runtime" not in said
    assert "filter=" in said
    checkout = next(s for s in JOBS["register"]["steps"] if "checkout" in s.get("uses", ""))
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}


def test_it_sends_once_pypi_has_the_package_and_without_a_trial() -> None:
    assert JOBS["register-tree"]["needs"] == ["release-gate", "publish-wheels"]
    assert JOBS["register"]["needs"] == ["release-gate", "register-tree"]
    assert JOBS["registered-install"]["needs"] == ["release-gate", "register"]
    assert _script("register", "Sign it").count("--send") == 1
    by_hand = [p.name for p in WORKFLOWS.glob("*.y*ml") if "register_builds.py" in p.read_text(encoding="utf-8")]
    assert by_hand == ["build.yml"]


def test_nothing_of_the_release_waits_for_it() -> None:
    chain = {"register-tree", "register", "registered-install"}
    waiting = {name for name, job in JOBS.items() if chain & set(_needs(job))}
    assert waiting == {"register", "registered-install"}


def _needs(job: Dict[str, Any]) -> List[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _bash(script: str, stands_in: str, folder: Path, **env: str) -> Tuple[int, str]:
    """The workflow's own lines, with what goes outside replaced. ``asked`` is what was called, one call a line."""
    said = {"RUNNER_TEMP": str(folder), "GITHUB_REF_NAME": "v9.9.9-stable", "PATH": "/usr/bin:/bin", **env}
    said["GITHUB_STEP_SUMMARY"] = str(folder / "summary")
    done = subprocess.run(
        ["bash", "-e", "-c", f"{stands_in}\n{script}"], cwd=folder, env=said, capture_output=True, text=True, timeout=60
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.parametrize("good_at,rc,tries", [(1, 0, 1), (2, 0, 2), (9, 1, 3)])
def test_a_node_that_is_away_is_asked_again_and_the_key_never_stays(
    tmp_path: Path, good_at: int, rc: int, tries: int
) -> None:
    seed = base64.b64encode(b"a made-up seed").decode()
    stands_in = f"""
    mktemp() {{ mkdir -p {tmp_path}/keys; echo {tmp_path}/keys; }}
    sleep() {{ echo "sleep $*" >> {tmp_path}/asked; }}
    python3() {{
      echo "python3 $*" >> {tmp_path}/asked
      cmp -s "$CIRIS_PIPELINE_ED25519_SEED_FILE" {tmp_path}/seed || echo "no key" >> {tmp_path}/asked
      [ "$(grep -c ^python3 {tmp_path}/asked)" -ge {good_at} ]
    }}"""
    (tmp_path / "seed").write_bytes(b"a made-up seed")
    done, said = _bash(_script("register", "Sign it"), stands_in, tmp_path, ED=seed, ML=seed)
    asked = (tmp_path / "asked").read_text().splitlines()
    call = f"python3 tools/release/register_builds.py --version 9.9.9 --tree {tmp_path}/tree --send"
    assert done == rc, said
    assert asked == [line for n in range(tries) for line in (["sleep 300"] if n else []) + [call]]
    assert not (tmp_path / "keys").exists(), "the key's files are gone, however it ended"


def test_without_the_key_it_says_so(tmp_path: Path) -> None:
    done, said = _bash(_script("register", "Sign it"), "", tmp_path, ED="", ML="")
    assert done == 1
    assert "secrets are not set" in said


@pytest.mark.parametrize("changed", [False, True])
def test_the_tree_reaches_the_key_only_when_it_is_the_package(tmp_path: Path, changed: bool) -> None:
    (tmp_path / "requirements.txt").write_text("ciris-client==0.8.3\nciris-server==0.7.13  # the node\n")
    stands_in = f"""
    sleep() {{ echo slept >> {tmp_path}/asked; }}
    pip() {{
      echo "pip $*" >> {tmp_path}/asked
      [ "$(grep -c ^pip {tmp_path}/asked)" -ge 3 ] || return 1  # not there at once
      mkdir -p {tmp_path}/package; cp {tmp_path}/ciris_agent-9.9.9-py3-none-any.whl {tmp_path}/package/
    }}
    python3() {{
      case "$1 $2" in
        "-m tools.dev.stage_runtime") mkdir -p {tmp_path}/tree/ciris_engine; printf staged > {tmp_path}/tree/ciris_engine/.a ;;
        *) command python3 {ROOT}/"$@" ;;
      esac
    }}"""
    with zipfile.ZipFile(tmp_path / "ciris_agent-9.9.9-py3-none-any.whl", "w") as wheel:
        wheel.writestr("ciris_engine/.a", "something else" if changed else "staged")
        wheel.writestr("ciris_agent-9.9.9.dist-info/METADATA", "its papers")
    done, said = _bash(_script("register-tree", "The tree as installs carry it"), stands_in, tmp_path)
    asked = (tmp_path / "asked").read_text().splitlines()
    assert [line.split()[0] for line in asked] == ["pip", "slept", "pip", "slept", "pip"]
    assert asked[0].endswith("ciris-agent==9.9.9")
    if changed:
        assert done != 0
        assert "the tree is not what ciris_agent-9.9.9-py3-none-any.whl installs: 1 of 1 files differ" in said
        assert not (tmp_path / "tree.tar").exists()
    else:
        assert done == 0, said
        with tarfile.open(tmp_path / "tree.tar") as tar:
            assert "./ciris_engine/.a" in tar.getnames(), "dot files too"
        assert "1 files, each as" in (tmp_path / "summary").read_text()


def test_a_server_that_reads_no_rows_is_refused_before_anything(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("ciris-server==0.7.10\n")
    stands_in = f'python3() {{ command python3 {ROOT}/"$@"; }}\npip() {{ touch {tmp_path}/asked; }}'
    done, said = _bash(_script("register-tree", "The tree as installs carry it"), stands_in, tmp_path)
    assert done != 0
    assert "never registered" in said
    assert not (tmp_path / "asked").exists()


def test_the_fresh_install_takes_the_name_of_the_tag_as_well(tmp_path: Path) -> None:
    flow = yaml.safe_load((WORKFLOWS / "registered-install.yml").read_text(encoding="utf-8"))
    assert set(flow[True]) == {"workflow_call", "workflow_dispatch"}  # PyYAML reads `on` as true
    script = next(s["run"] for s in flow["jobs"]["look"]["steps"] if s.get("name", "").startswith("Install it"))
    first = script[: script.index("python -m venv")]
    for said, taken in (("9.9.9", "9.9.9"), ("9.9.9-stable", "9.9.9")):
        assert _bash(first + 'echo "=$version="', "", tmp_path, VERSION=said) == (0, f"={taken}=\n")
    assert _bash(first, "", tmp_path, VERSION="main; rm -rf x")[0] == 1
    assert os.fspath(JOBS["registered-install"]["uses"]) == "./.github/workflows/registered-install.yml"
