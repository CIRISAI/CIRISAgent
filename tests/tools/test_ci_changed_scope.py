"""The CI scope decision: which jobs one push can affect (tools/ci/changed_scope.py).

WHY THIS EXISTS

Build and Deploy asked for 23 runners on every push of every pull request, and
the organisation's runners queued for an hour. ``changed_scope.py`` now decides
per push which job groups the changed files can reach. That makes it a gate that
can turn checking OFF, so the bar here is the usual one for this repository: a
gate is not trusted until it has been seen to fail.

Two directions are pinned, and the second is the one that matters:

* a push that cannot affect a job group skips it (the saving);
* a push that CAN affect a group turns it ON, and every doubt turns everything
  on. A detector that always answered "skip" fails most of this file.

The last section reads the workflow files themselves: every scoped job must have
the fail-open ``if``, the path tables must equal the workflows' own lists, and
the three trigger/limit rules of the runner diet must still hold.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import pathlib
import sys
from typing import Any, Dict, List, Optional, cast

import pytest

yaml = pytest.importorskip("yaml")

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
_PATH = ROOT / "tools" / "ci" / "changed_scope.py"
_spec = importlib.util.spec_from_file_location("changed_scope", _PATH)
assert _spec and _spec.loader
cs = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cs  # dataclasses resolve their module via sys.modules
_spec.loader.exec_module(cs)

REPO = "CIRISAI/CIRISAgent"
HEAD = "a" * 40
BEFORE = "b" * 40
GREEN = "c" * 40
BASE = "d" * 40
TREE = "e" * 40
MERGE = "f" * 40

GROUPS = ("unit", "backend", "product", "image")


# --------------------------------------------------------------------------- #
# A fake GitHub
# --------------------------------------------------------------------------- #


class FakeApi:
    """Answers the exact API paths the script asks for; anything else is an
    API error (None), which the script must treat as "run everything"."""

    def __init__(self) -> None:
        self.routes: Dict[str, object] = {}
        self.calls: List[str] = []

    def __call__(self, path: str) -> Optional[object]:
        self.calls.append(path)
        return self.routes.get(path)

    def labels(self, *names: str, number: int = 7) -> "FakeApi":
        self.routes[f"repos/{REPO}/issues/{number}/labels?per_page=100"] = [{"name": n} for n in names]
        return self

    def compare(self, base: str, head: str, files: List[str], behind_by: int = 0) -> "FakeApi":
        self.routes[f"repos/{REPO}/compare/{base}...{head}?per_page=1"] = {
            "behind_by": behind_by,
            "files": [{"filename": f} for f in files],
        }
        return self

    def green_runs(self, *shas: str, number: int = 7, workflow: str = "build.yml") -> "FakeApi":
        self.routes[
            f"repos/{REPO}/actions/workflows/{workflow}/runs?event=pull_request&status=success&branch=fix/thing&per_page=30"
        ] = {
            "workflow_runs": [
                {"head_sha": s, "conclusion": "success", "pull_requests": [{"number": number}]} for s in shas
            ]
        }
        return self


def pr_facts(**over: object) -> Any:
    base: Dict[str, object] = dict(
        event_name="pull_request",
        ref="refs/pull/7/merge",
        repo=REPO,
        sha=MERGE,
        workflow="build.yml",
        action="synchronize",
        pr_number=7,
        head_ref="fix/thing",
        base_ref="main",
        head_sha=HEAD,
        base_sha=BASE,
        before=BEFORE,
        tree=TREE,
    )
    base.update(over)
    return cs.Facts(**base)


def push_of(files: List[str], **over: object) -> Dict[str, str]:
    """Outputs for an ordinary second push to a PR whose previous push was green."""
    api = FakeApi().labels().compare(BEFORE, HEAD, files).green_runs(BEFORE)
    return cast(Dict[str, str], cs.outputs(cs.decide(pr_facts(**over), api)))


def on(out: Dict[str, str]) -> List[str]:
    return [g for g in GROUPS if out[g] == "true"]


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path,area",
    [
        (".github/workflows/build.yml", "ci"),
        (".github/actions/x/action.yml", "ci"),
        ("tools/ci/changed_scope.py", "ci"),
        ("ciris_engine/logic/runtime/ciris_runtime.py", "python"),
        ("ciris_engine/data/localized/am.json", "python"),
        ("ciris_engine/logic/dma/README.md", "python"),  # a .md inside a package is not "docs"
        ("ciris_adapters/wallet/adapter.py", "python"),
        ("tools/qa_runner/runner.py", "python"),
        ("requirements.txt", "python"),
        ("requirements-dev.txt", "python"),
        ("setup.py", "python"),
        ("docker/agent/Dockerfile", "python"),
        ("installers/payload/python.json", "python"),
        ("tests/safety/amharic_mental_health/battery.json", "python"),  # qa_runner modules read these
        ("tests/tools/test_x.py", "tests"),
        ("apps/android/src/main/AndroidManifest.xml", "android"),
        ("apps/android/src/main/kotlin/ai/ciris/mobile/MainActivity.kt", "android"),
        ("apps/build.gradle.kts", "android"),
        ("apps/ios/substrate.lock.json", "ios"),
        ("apps/ios/iosApp/ContentView.swift", "ios"),
        ("README.md", "docs"),
        ("CLAUDE.md", "docs"),
        ("FSD/CSD_STANDARD.md", "docs"),
        ("docs/results/index.html", "docs"),
        ("qa_reports/safety_sweeps.json", "docs"),
        ("CHANGELOG.md", "inert"),
        ("benchmark_results/run1.json", "inert"),
        (".gitignore", "unknown"),
        ("some_new_top_level/thing.txt", "unknown"),
        ("Makefile", "unknown"),
    ],
)
def test_classify(path: str, area: str) -> None:
    assert cs.classify(path) == area


def test_star_stays_in_one_segment_and_double_star_crosses() -> None:
    assert cs.matches("*.md", "README.md")
    assert not cs.matches("*.md", "docs/README.md")
    assert cs.matches("docs/**", "docs/a/b/c.md")
    assert not cs.matches("docs/**", "docsx/a.md")
    assert cs.matches("requirements*.txt", "requirements-dev.txt")
    assert not cs.matches("requirements*.txt", "x/requirements.txt")
    assert cs.matches("a/**/z.py", "a/z.py") and cs.matches("a/**/z.py", "a/b/c/z.py")
    assert not cs.matches("main.py", "mainXpy")  # the dot is literal


@pytest.mark.parametrize("pattern", ["!docs/**", "a/[bc].py", "a?.py", "a+.py"])
def test_unsupported_glob_syntax_is_refused_not_guessed(pattern: str) -> None:
    with pytest.raises(ValueError):
        cs.glob_to_regex(pattern)


# --------------------------------------------------------------------------- #
# The saving: a push that cannot affect a group skips it
# --------------------------------------------------------------------------- #


def test_docs_only_push_requests_nothing_heavy() -> None:
    out = push_of(["README.md", "FSD/SOMETHING.md", "docs/guide.md"])
    assert out["run_all"] == "false" and out["docs_only"] == "true"
    # Unit tests still run: tests and two Type Check guards read the docs.
    assert on(out) == ["unit"]
    assert out["windows_desktop_ui"] == "false" and out["upgrade_longjump"] == "false"


def test_inert_only_push_requests_nothing() -> None:
    out = push_of(["CHANGELOG.md"])
    assert on(out) == [] and out["run_all"] == "false"


def test_android_manifest_push_skips_the_product_jobs() -> None:
    out = push_of(["apps/android/src/main/AndroidManifest.xml"])
    assert out["android"] == "true" and out["ios"] == "false" and out["python"] == "false"
    assert on(out) == ["unit"]


def test_tests_only_push_skips_wheels_payloads_and_image() -> None:
    out = push_of(["tests/ciris_engine/logic/test_x.py"])
    assert on(out) == ["unit", "backend"]


def test_python_push_outside_their_paths_does_not_start_the_path_table_workflows() -> None:
    out = push_of(["ciris_engine/logic/dma/pdma.py"])
    assert out["windows_desktop_ui"] == "false" and out["upgrade_longjump"] == "false"


# --------------------------------------------------------------------------- #
# The gate: a push that CAN affect a group turns it ON
# (an always-"skip" detector fails every test from here to the workflow section)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path,expected",
    [
        ("ciris_engine/logic/dma/pdma.py", ["unit", "backend", "product", "image"]),
        ("ciris_adapters/wallet/adapter.py", ["unit", "backend", "product", "image"]),
        ("requirements.txt", ["unit", "backend", "product", "image"]),
        ("tools/dev/build_desktop_payload.py", ["unit", "backend", "product", "image"]),
        ("docker/agent/Dockerfile", ["unit", "backend", "product", "image"]),
        ("installers/payload/python.json", ["unit", "backend", "product", "image"]),
        ("tests/safety/x/battery.json", ["unit", "backend", "product", "image"]),
        ("tests/test_x.py", ["unit", "backend"]),
        ("apps/android/src/main/kotlin/ai/ciris/mobile/Main.kt", ["unit"]),
        ("apps/ios/iosApp/ContentView.swift", ["unit"]),
        ("FSD/CSD_STANDARD.md", ["unit"]),
    ],
)
def test_each_area_turns_its_jobs_on(path: str, expected: List[str]) -> None:
    assert on(push_of([path])) == expected


def test_a_kotlin_file_is_android() -> None:
    out = push_of(["apps/android/src/main/kotlin/ai/ciris/mobile/Main.kt"])
    assert out["android"] == "true" and out["unit"] == "true"


def test_one_python_file_among_docs_turns_everything_on() -> None:
    out = push_of(["README.md", "docs/a.md", "ciris_engine/constants.py"])
    assert on(out) == list(GROUPS) and out["docs_only"] == "false"


@pytest.mark.parametrize("path", [".gitignore", "brand_new_dir/file.bin", "Makefile"])
def test_unknown_path_runs_everything(path: str) -> None:
    out = push_of(["README.md", path])
    assert out["run_all"] == "true" and on(out) == list(GROUPS)
    assert "unrecognised path" in out["reason"]


@pytest.mark.parametrize("path", [".github/workflows/safety-battery.yml", "tools/ci/changed_scope.py"])
def test_ci_definition_change_runs_everything(path: str) -> None:
    out = push_of([path])
    assert out["run_all"] == "true" and on(out) == list(GROUPS)


def test_scope_machinery_change_also_runs_the_path_table_workflows() -> None:
    out = push_of(["tools/ci/changed_scope.py"])
    assert out["windows_desktop_ui"] == "true" and out["upgrade_longjump"] == "true"


@pytest.mark.parametrize(
    "path,key",
    [
        ("ciris_engine/logic/utils/env_file.py", "windows_desktop_ui"),
        ("client/shared/x.kt", "windows_desktop_ui"),
        (".github/workflows/windows-desktop-ui.yml", "windows_desktop_ui"),
        ("ciris_engine/logic/persistence/models/tasks.py", "upgrade_longjump"),
        ("requirements.txt", "upgrade_longjump"),
        (".github/workflows/upgrade-longjump.yml", "upgrade_longjump"),
    ],
)
def test_path_table_workflows_turn_on_for_their_own_paths(path: str, key: str) -> None:
    assert push_of([path])[key] == "true"


def test_a_renamed_file_counts_under_both_names() -> None:
    api = FakeApi().labels().green_runs(BEFORE)
    api.routes[f"repos/{REPO}/compare/{BEFORE}...{HEAD}?per_page=1"] = {
        "behind_by": 0,
        "files": [{"filename": "docs/moved.md", "previous_filename": "ciris_engine/moved.md"}],
    }
    assert on(cs.outputs(cs.decide(pr_facts(), api))) == list(GROUPS)


# --------------------------------------------------------------------------- #
# The one rule: a release build runs everything
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "over",
    [
        dict(head_ref="release/3.0.9"),
        dict(base_ref="release/3.0.9"),
        dict(event_name="push", ref="refs/tags/v3.0.9-stable"),
        dict(event_name="push", ref="refs/heads/release/3.0.9"),
        dict(event_name="workflow_dispatch", ref="refs/heads/fix/thing"),
        dict(event_name="schedule", ref="refs/heads/main"),
    ],
)
def test_release_builds_run_everything_at_full_width(over: Dict[str, object]) -> None:
    api = FakeApi()  # a release build must not even need the API
    decision = cs.decide(pr_facts(**over), api)
    out = cs.outputs(decision)
    assert out["run_all"] == "true" and on(out) == list(GROUPS)
    assert out["windows_desktop_ui"] == "true" and out["upgrade_longjump"] == "true"
    assert out["test_max_parallel"] == "8"
    assert api.calls == []


def test_a_docs_only_push_to_a_release_pr_still_runs_everything() -> None:
    out = push_of(["README.md"], head_ref="release/3.0.9")
    assert out["run_all"] == "true" and on(out) == list(GROUPS)


def test_an_ordinary_push_takes_the_test_shards_four_at_a_time() -> None:
    assert push_of(["ciris_engine/constants.py"])["test_max_parallel"] == "4"


def test_the_full_label_runs_everything() -> None:
    api = FakeApi().labels("bug", "ci:full").compare(BEFORE, HEAD, ["README.md"]).green_runs(BEFORE)
    out = cs.outputs(cs.decide(pr_facts(), api))
    assert out["run_all"] == "true" and "ci:full" in out["reason"]


# --------------------------------------------------------------------------- #
# Fail open: every doubt runs everything
# --------------------------------------------------------------------------- #


def _forced(facts: Any, api: FakeApi) -> str:
    decision = cs.decide(facts, api)
    out = cs.outputs(decision)
    assert out["run_all"] == "true" and on(out) == list(GROUPS), out
    assert out["windows_desktop_ui"] == "true" and out["upgrade_longjump"] == "true"
    return cast(str, out["reason"])


@pytest.mark.parametrize("before", ["", "0" * 40])
def test_no_before_runs_everything(before: str) -> None:
    assert "before" in _forced(pr_facts(before=before), FakeApi().labels())


def test_force_push_or_rebase_runs_everything() -> None:
    api = FakeApi().labels().compare(BEFORE, HEAD, ["README.md"], behind_by=3).green_runs(BEFORE)
    assert "force-push" in _forced(pr_facts(), api)


def test_api_error_on_labels_runs_everything() -> None:
    assert "labels" in _forced(pr_facts(), FakeApi())


def test_api_error_on_compare_runs_everything() -> None:
    assert "compare" in _forced(pr_facts(), FakeApi().labels())


def test_api_error_on_the_run_list_runs_everything() -> None:
    api = FakeApi().labels().compare(BEFORE, HEAD, ["README.md"])
    assert "earlier runs" in _forced(pr_facts(), api)


def test_a_file_list_at_the_api_cap_runs_everything() -> None:
    api = FakeApi().labels().compare(BEFORE, HEAD, ["docs/%d.md" % i for i in range(300)]).green_runs(BEFORE)
    assert "compare" in _forced(pr_facts(), api)


def test_a_malformed_compare_body_runs_everything() -> None:
    api = FakeApi().labels().green_runs(BEFORE)
    api.routes[f"repos/{REPO}/compare/{BEFORE}...{HEAD}?per_page=1"] = {"behind_by": 0}  # no `files`
    assert "compare" in _forced(pr_facts(), api)


def test_unrecognised_action_and_event_run_everything() -> None:
    assert "action" in _forced(pr_facts(action="labeled"), FakeApi().labels())
    assert "unrecognised event" in _forced(pr_facts(event_name="pull_request_target"), FakeApi())
    assert "unrecognised event" in _forced(pr_facts(event_name="push", ref="refs/heads/some-branch"), FakeApi())


def test_a_crash_inside_the_decision_runs_everything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(_facts: object, _fetch: object) -> object:
        raise RuntimeError("kaboom")

    out_file = tmp_path / "out"
    monkeypatch.setattr(cs, "decide", boom)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert cs.main([]) == 0
    written = dict(line.split("=", 1) for line in out_file.read_text().splitlines())
    assert written["run_all"] == "true" and all(written[g] == "true" for g in GROUPS)
    assert "kaboom" in written["reason"]
    assert "::notice title=ci-scope::" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# "This push" means: since the last GREEN run, not since the last push
# --------------------------------------------------------------------------- #


def test_a_failed_or_cancelled_previous_push_stays_in_scope() -> None:
    """Push 1 changed Kotlin and its run did not go green (it failed, or push 2
    cancelled it). Push 2 changes only docs. Judged against `before` alone, the
    mobile-reading jobs would be skipped at a head whose Kotlin was never
    checked, and the PR would show green. The scope is taken from the last green
    commit instead."""
    api = (
        FakeApi()
        .labels()
        .compare(BEFORE, HEAD, ["README.md"])  # push 2 alone: docs
        .green_runs(GREEN)  # BEFORE is not in the green list
        .compare(GREEN, HEAD, ["README.md", "ciris_engine/logic/x.py"])  # since green: python too
    )
    decision = cs.decide(pr_facts(), api)
    assert decision.base == GREEN
    assert on(cs.outputs(decision)) == list(GROUPS)


def test_with_no_green_run_yet_the_whole_pr_is_in_scope() -> None:
    api = (
        FakeApi()
        .labels()
        .compare(BEFORE, HEAD, ["README.md"])
        .green_runs()
        .compare(BASE, HEAD, ["README.md", "tests/test_x.py"])
    )
    decision = cs.decide(pr_facts(), api)
    assert decision.base == BASE and on(cs.outputs(decision)) == ["unit", "backend"]


def test_a_green_run_of_another_pr_on_a_same_named_branch_is_not_trusted() -> None:
    api = (
        FakeApi()
        .labels()
        .compare(BEFORE, HEAD, ["README.md"])
        .green_runs(BEFORE, number=99)
        .compare(BASE, HEAD, ["README.md", "ciris_engine/x.py"])
    )
    decision = cs.decide(pr_facts(), api)
    assert decision.base == BASE and on(cs.outputs(decision)) == list(GROUPS)


def test_a_green_commit_that_is_not_an_ancestor_is_passed_over() -> None:
    api = (
        FakeApi()
        .labels()
        .compare(BEFORE, HEAD, ["README.md"])
        .green_runs(GREEN)
        .compare(GREEN, HEAD, ["README.md"], behind_by=2)
        .compare(BASE, HEAD, ["README.md", "tests/test_x.py"])
    )
    assert cs.decide(pr_facts(), api).base == BASE


def test_opened_and_reopened_take_the_whole_pr() -> None:
    for action in ("opened", "reopened"):
        api = FakeApi().labels().compare(BASE, HEAD, ["apps/ios/x.swift"], behind_by=12)
        decision = cs.decide(pr_facts(action=action, before=""), api)
        assert decision.base == BASE and on(cs.outputs(decision)) == ["unit"]


def test_the_green_lookup_is_per_workflow() -> None:
    api = FakeApi().labels().compare(BEFORE, HEAD, ["README.md"]).green_runs(BEFORE, workflow="upgrade-longjump.yml")
    decision = cs.decide(pr_facts(workflow="upgrade-longjump.yml"), api)
    assert decision.forced is None and decision.base == BEFORE
    assert cs.outputs(decision)["upgrade_longjump"] == "false"


# --------------------------------------------------------------------------- #
# A push to main: everything, unless this exact tree is proven built green
# --------------------------------------------------------------------------- #

PR_HEAD = "9" * 40
RUN_ID = 4242
SCOPE_JOB_ID = 777


def _proof_jobs() -> List[Dict[str, object]]:
    jobs: List[Dict[str, object]] = [{"id": SCOPE_JOB_ID, "name": "Scope", "conclusion": "success"}]
    names = (
        ["Type Check", "Test Summary", "Build Docker Images", "Test (persist backend = postgres)"]
        + [f"Test (shard {i}/8)" for i in range(1, 9)]
        + ["Staged QA (all_1)", "Staged QA (all_2)"]
        + [
            "Build Wheel (macOS ARM64)",
            "Build Wheel (Linux x64)",
            "Build Wheel (Windows x64)",
            "Build Wheel (Headless)",
        ]
        + [
            f"Desktop Payload / Desktop Payload ({t})"
            for t in ("windows-x86_64", "macos-arm64", "macos-x86_64", "linux-x86_64", "linux-aarch64")
        ]
    )
    jobs += [{"id": 1000 + i, "name": n, "conclusion": "success"} for i, n in enumerate(names)]
    jobs += [{"id": 2000, "name": "Release Gate (tag == CIRIS_VERSION)", "conclusion": "skipped"}]
    return jobs


def main_api() -> FakeApi:
    api = FakeApi()
    api.routes[f"repos/{REPO}/commits/{MERGE}/pulls?per_page=100"] = [
        {
            "number": 7,
            "merged_at": "2026-12-13T00:00:00Z",
            "merge_commit_sha": MERGE,
            "base": {"ref": "main"},
            "head": {"sha": PR_HEAD, "repo": {"full_name": REPO}},
        }
    ]
    api.routes[f"repos/{REPO}/actions/workflows/build.yml/runs?event=pull_request&head_sha={PR_HEAD}&per_page=30"] = {
        "workflow_runs": [
            {
                "id": RUN_ID,
                "status": "completed",
                "conclusion": "success",
                "head_sha": PR_HEAD,
                "head_repository": {"full_name": REPO},
            }
        ]
    }
    api.routes[f"repos/{REPO}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"] = {"jobs": _proof_jobs()}
    api.routes[f"repos/{REPO}/check-runs/{SCOPE_JOB_ID}/annotations?per_page=50"] = [
        {"title": "ci-scope", "message": f"tree={TREE} run_all=true unit=true reason=x"}
    ]
    return api


def main_facts() -> Any:
    return cs.Facts(event_name="push", ref="refs/heads/main", repo=REPO, sha=MERGE, workflow="build.yml", tree=TREE)


def test_main_push_with_a_proven_tree_skips_only_the_verification_jobs() -> None:
    decision = cs.decide(main_facts(), main_api())
    out = cs.outputs(decision)
    assert decision.main_proven, decision.note
    # unit feeds SonarCloud's main analysis and image publishes :main: both always run.
    assert on(out) == ["unit", "image"]
    assert out["run_all"] == "false"


def test_the_notice_a_run_writes_is_the_notice_the_proof_reads() -> None:
    out = cs.outputs(cs.Decision(forced="x"))
    api = main_api()
    api.routes[f"repos/{REPO}/check-runs/{SCOPE_JOB_ID}/annotations?per_page=50"] = [
        {"title": cs.NOTICE_TITLE, "message": cs.notice(out, TREE)}
    ]
    assert cs.prove_main(main_facts(), api)[0]


def _unproven(api: FakeApi, facts: Optional[Any] = None) -> str:
    decision = cs.decide(facts or main_facts(), api)
    out = cs.outputs(decision)
    assert not decision.main_proven
    assert out["run_all"] == "true" and on(out) == list(GROUPS)
    return cast(str, decision.note)


def test_main_push_with_no_proof_at_all_runs_everything() -> None:
    assert "merged PR" in _unproven(FakeApi())


def test_main_push_whose_tree_differs_runs_everything() -> None:
    api = main_api()
    api.routes[f"repos/{REPO}/check-runs/{SCOPE_JOB_ID}/annotations?per_page=50"] = [
        {"title": "ci-scope", "message": "tree=" + "1" * 40 + " run_all=true"}
    ]
    assert "tested tree" in _unproven(api)


def test_main_push_whose_pr_run_recorded_no_tree_runs_everything() -> None:
    api = main_api()
    api.routes[f"repos/{REPO}/check-runs/{SCOPE_JOB_ID}/annotations?per_page=50"] = []
    assert "unrecorded" in _unproven(api)


def test_main_push_whose_pr_run_skipped_a_verification_job_runs_everything() -> None:
    """The PR's last push was scoped, so its run skipped the macOS payload: that
    run proves nothing about the payload, however green it is."""
    api = main_api()
    jobs = _proof_jobs()
    next(j for j in jobs if "macos-arm64" in str(j["name"]))["conclusion"] = "skipped"
    api.routes[f"repos/{REPO}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"] = {"jobs": jobs}
    assert "Desktop Payload" in _unproven(api)


def test_main_push_whose_pr_run_lacks_a_verification_job_runs_everything() -> None:
    api = main_api()
    jobs = [j for j in _proof_jobs() if j["name"] != "Staged QA (all_2)"]
    api.routes[f"repos/{REPO}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100"] = {"jobs": jobs}
    assert "Staged QA" in _unproven(api)


def test_main_push_whose_pr_run_was_not_green_runs_everything() -> None:
    api = main_api()
    key = f"repos/{REPO}/actions/workflows/build.yml/runs?event=pull_request&head_sha={PR_HEAD}&per_page=30"
    cast(Dict[str, Any], api.routes[key])["workflow_runs"][0]["conclusion"] = "failure"
    assert "no successful run" in _unproven(api)


def test_main_push_of_a_fork_pr_runs_everything() -> None:
    api = main_api()
    pulls = cast(List[Dict[str, Any]], api.routes[f"repos/{REPO}/commits/{MERGE}/pulls?per_page=100"])
    pulls[0]["head"]["repo"]["full_name"] = "someone/CIRISAgent"
    assert "fork" in _unproven(api)


def test_main_push_that_is_not_one_prs_merge_commit_runs_everything() -> None:
    api = main_api()
    pulls = cast(List[Dict[str, Any]], api.routes[f"repos/{REPO}/commits/{MERGE}/pulls?per_page=100"])
    pulls[0]["merge_commit_sha"] = "0" * 40
    assert "need exactly 1" in _unproven(api)


def test_main_push_with_an_unknown_own_tree_runs_everything() -> None:
    assert "tree hash is unknown" in _unproven(main_api(), dataclasses.replace(main_facts(), tree=""))


# --------------------------------------------------------------------------- #
# The workflow files
# --------------------------------------------------------------------------- #


def _load(name: str) -> Dict[str, Any]:
    return cast(Dict[str, Any], yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8")))


def _on(workflow: Dict[str, Any]) -> Dict[str, Any]:
    raw: Any = workflow
    return cast(Dict[str, Any], raw.get("on", raw.get(True)) or {})  # PyYAML reads bare `on` as True


# Run unless cancelled; run when the scope job did not succeed; run unless the
# output is exactly 'false' (so a missing output runs).
SCOPE_CLAUSE = "(needs.scope.result != 'success' || needs.scope.outputs.{} != 'false')"
FAIL_OPEN = "!cancelled() && " + SCOPE_CLAUSE

# build.yml job -> the scope output that gates it. Jobs gated on a release tag
# are not listed: they only ever run on a tag, where everything runs.
BUILD_GATES = {
    "typecheck": "unit",
    "test": "unit",
    "test-postgres": "backend",
    "staged-qa": "product",
    "build-wheel": "product",
    "build-desktop-payload": "product",
    "build-wheel-headless": "product",
    "build": "image",
}
TAG_ONLY = "startsWith(github.ref, 'refs/tags/v')"


def _needs(job: Dict[str, Any]) -> List[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def fail_open_violations(jobs: Dict[str, Any], gates: Dict[str, str]) -> List[str]:
    """Every way a job could be skipped by a scope job that failed, or by a
    missing output. A plain function so the fixtures below can show it FAILS."""
    problems: List[str] = []
    declared = set((jobs.get("scope") or {}).get("outputs") or {})
    for job_id, output in gates.items():
        job = jobs.get(job_id)
        if job is None:
            problems.append(f"{job_id}: job is gone (rename it in the gate table too)")
            continue
        cond = str(job.get("if", ""))
        if "scope" not in _needs(job):
            problems.append(f"{job_id}: does not need `scope`")
        if not cond.startswith("${{ !cancelled() && ") or SCOPE_CLAUSE.format(output) not in cond:
            problems.append(f"{job_id}: `if` is not the fail-open form for `{output}` (if={cond!r})")
        if "== 'true'" in cond:
            problems.append(f"{job_id}: `if` tests == 'true', which skips when the output is missing")
        if "matrix." in cond:
            problems.append(f"{job_id}: `matrix` is not available in a job-level `if`")
        if output not in declared:
            problems.append(f"{job_id}: scope job does not declare output `{output}`")
    return problems


def test_every_build_job_is_gated_fail_open() -> None:
    jobs = _load("build.yml")["jobs"]
    assert not fail_open_violations(jobs, BUILD_GATES)


def test_every_build_job_is_either_gated_or_tag_only() -> None:
    """A new job must be placed deliberately: scoped, or release-only."""
    jobs = _load("build.yml")["jobs"]
    for job_id, job in jobs.items():
        if job_id in BUILD_GATES or job_id in ("scope", "test-summary"):
            continue
        assert TAG_ONLY in str(job.get("if", "")), f"{job_id} is neither scoped nor gated on a release tag"


def test_scope_outputs_are_keys_the_script_writes() -> None:
    written = set(cs.outputs(cs.Decision(forced="x")))
    for name in ("build.yml", "windows-desktop-ui.yml", "upgrade-longjump.yml"):
        for key, expr in _load(name)["jobs"]["scope"]["outputs"].items():
            source = str(expr).replace("${{ steps.scope.outputs.", "").replace(" }}", "")
            assert source in written, f"{name}: output {key} reads {source}, which the script never writes"


def test_scope_job_cannot_fail_on_a_script_error() -> None:
    """A failed scope job on a release tag would hold back the publish jobs
    (their implicit success() sees it), so the step must swallow the exit code;
    with no outputs written, every job runs."""
    for name in ("build.yml", "windows-desktop-ui.yml", "upgrade-longjump.yml"):
        step = next(s for s in _load(name)["jobs"]["scope"]["steps"] if s.get("id") == "scope")
        body = str(step["run"])
        assert f"if python3 tools/ci/changed_scope.py --workflow {name}; then" in body, name
        assert "${{" not in body, f"{name}: no expressions in the run body (pass values through env)"


def test_test_summary_does_not_inherit_a_failed_scope() -> None:
    cond = str(_load("build.yml")["jobs"]["test-summary"]["if"])
    assert "!cancelled()" in cond
    assert "needs.typecheck.result == 'success'" in cond and "needs.test.result == 'success'" in cond


def test_test_shards_fall_back_to_no_limit() -> None:
    strategy = _load("build.yml")["jobs"]["test"]["strategy"]
    assert strategy["max-parallel"] == "${{ fromJSON(needs.scope.outputs.test_max_parallel || '8') }}"
    assert len(strategy["matrix"]["shard"]) == cs.TEST_SHARDS


@pytest.mark.parametrize(
    "name,job_id", [("windows-desktop-ui.yml", "desktop-ui"), ("upgrade-longjump.yml", "longjump")]
)
def test_path_table_workflows_are_gated_fail_open(name: str, job_id: str) -> None:
    workflow = _load(name)
    assert not fail_open_violations(workflow["jobs"], {job_id: "affected"})
    key = name[: -len(".yml")]
    assert workflow["jobs"]["scope"]["outputs"]["affected"] == "${{ steps.scope.outputs.%s }}" % key.replace("-", "_")
    # The script's list IS the workflow's list: drift either way fails here.
    assert list(cs.WORKFLOW_PATHS[key]) == _on(workflow)["pull_request"]["paths"]


def test_proof_job_counts_match_the_workflows() -> None:
    build = _load("build.yml")["jobs"]
    payload = _load("desktop-payload.yml")["jobs"]["payload"]
    assert build["test-postgres"]["name"] == "Test (persist backend = postgres)"
    assert build["staged-qa"]["name"].startswith("Staged QA (")
    assert build["build-wheel"]["name"].startswith("Build Wheel (")
    assert build["build-wheel-headless"]["name"].startswith("Build Wheel (")
    assert f'{build["build-desktop-payload"]["name"]} / {payload["name"]}'.startswith(
        "Desktop Payload / Desktop Payload ("
    )
    assert build["scope"]["name"] == cs.SCOPE_JOB_NAME
    assert cs.PROOF_JOBS == {
        "Test (persist backend = postgres)": 1,
        "Staged QA (": len(build["staged-qa"]["strategy"]["matrix"]["subset"]),
        "Build Wheel (": len(build["build-wheel"]["strategy"]["matrix"]["include"]) + 1,
        "Desktop Payload / Desktop Payload (": len(payload["strategy"]["matrix"]["include"]),
    }
    # Every job the proof lets a main push skip is one the proof checked.
    proven_groups = {job for job, group in BUILD_GATES.items() if group in ("backend", "product")}
    assert proven_groups == {
        "test-postgres",
        "staged-qa",
        "build-wheel",
        "build-wheel-headless",
        "build-desktop-payload",
    }


def test_safety_battery_never_runs_on_pull_request() -> None:
    """It makes live LLM calls that cost money; dispatch or schedule only."""
    triggers = _on(_load("safety-battery.yml"))
    assert set(triggers) == {"schedule", "workflow_dispatch"}, sorted(triggers)


def test_no_workflow_that_calls_the_safety_battery_runs_on_pull_request() -> None:
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = _load(path.name)
        calls = [
            j for j in (workflow.get("jobs") or {}).values() if "safety-battery.yml" in str((j or {}).get("uses", ""))
        ]
        assert not (calls and "pull_request" in _on(workflow)), path.name


def test_five_platform_live_qa_is_manual() -> None:
    assert set(_on(_load("five-platform-live-qa.yml"))) == {"workflow_dispatch"}


def test_every_matrix_job_carries_max_parallel() -> None:
    missing = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for job_id, job in (_load(path.name).get("jobs") or {}).items():
            strategy = (job or {}).get("strategy") or {}
            if "matrix" in strategy and "max-parallel" not in strategy:
                missing.append(f"{path.name}:{job_id}")
    assert not missing, f"matrix jobs with no max-parallel: {missing}"


def test_every_scheduled_workflow_is_bounded() -> None:
    """A scheduled workflow's matrices carry max-parallel (the test above); one
    with no matrix has nothing for max-parallel to bound, so it must hold a
    concurrency group instead: one run at a time."""
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = _load(path.name)
        if "schedule" not in _on(workflow):
            continue
        has_matrix = any("matrix" in ((j or {}).get("strategy") or {}) for j in workflow["jobs"].values())
        assert has_matrix or workflow.get("concurrency"), f"{path.name}: scheduled, no matrix, no concurrency group"


def test_the_cross_nat_pair_keeps_both_nodes_running_together() -> None:
    strategy = _load("cross-nat-pair.yml")["jobs"]["node"]["strategy"]
    assert strategy["max-parallel"] == len(strategy["matrix"]["include"]) == 2


def test_nothing_reads_a_path_classified_inert() -> None:
    """INERT is the one list that turns checking off for a file. If a test or a
    Type Check guard starts reading one of these, it must leave the list."""
    stems = ("CHANGELOG", "benchmark_results", "ciris_signet")
    readers = [p for p in (ROOT / "tests").rglob("*.py") if p.resolve() != pathlib.Path(__file__).resolve()]
    readers += sorted((ROOT / "tools" / "dev").glob("check_*.py")) + [ROOT / "tools" / "check_evidence.py"]
    hits = [
        f"{p.relative_to(ROOT)}: {stem}"
        for p in readers
        if p.is_file()
        for stem in stems
        if stem in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert not hits, hits


# --------------------------------------------------------------------------- #
# Negative fixtures: the workflow checker must FAIL on what it exists to forbid
# --------------------------------------------------------------------------- #

_SCOPE = {"outputs": {"unit": "x"}}


@pytest.mark.parametrize(
    "job,needle",
    [
        ({"needs": "scope", "if": "needs.scope.outputs.unit == 'true'"}, "fail-open form"),
        ({"needs": "scope", "if": "${{ needs.scope.outputs.unit != 'false' }}"}, "fail-open form"),
        ({"if": "${{ " + FAIL_OPEN.format("unit") + " }}"}, "does not need `scope`"),
        ({"needs": "scope"}, "fail-open form"),
        ({"needs": "scope", "if": "${{ " + FAIL_OPEN.format("unit") + " && matrix.os == 'x' }}"}, "matrix"),
    ],
)
def test_the_fail_open_checker_fails_on_a_job_that_can_be_skipped_by_accident(job: Dict[str, Any], needle: str) -> None:
    problems = fail_open_violations({"scope": _SCOPE, "typecheck": job}, {"typecheck": "unit"})
    assert any(needle in p for p in problems), problems


def test_the_fail_open_checker_fails_on_an_undeclared_output_and_a_missing_job() -> None:
    good = {"needs": "scope", "if": "${{ " + FAIL_OPEN.format("unit") + " }}"}
    assert not fail_open_violations({"scope": _SCOPE, "typecheck": good}, {"typecheck": "unit"})
    assert fail_open_violations({"scope": {"outputs": {}}, "typecheck": good}, {"typecheck": "unit"})
    assert fail_open_violations({"scope": _SCOPE}, {"typecheck": "unit"})
