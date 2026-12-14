#!/usr/bin/env python3
"""Which CI jobs can this push affect?

This is the ``scope`` job of ``.github/workflows/build.yml``,
``windows-desktop-ui.yml`` and ``upgrade-longjump.yml``. It is the ONE place
that decides whether a job group runs; the workflows only read its outputs.

Why it exists
-------------
Build and Deploy asked for 23 runners on every push of every pull request
(17 ubuntu, 1 ubuntu-arm, 2 Windows, 3 macOS), a one-line Android manifest
change included, and GitHub's ``on.pull_request.paths`` filter is cumulative
over the whole PR: once one commit has matched, every later push re-runs the
workflow. The organisation's runners were saturated and runs queued for over an
hour.

The rule
--------
Fail open. Every doubt runs MORE, never less:

* a release build runs everything: a tag, a ``release/**`` branch, a PR whose
  head or base is a release branch, ``workflow_dispatch``, ``schedule``;
* a PR carrying the ``ci:full`` label runs everything (read live from the API,
  so "add the label, re-run the run" works; a re-run replays the old payload);
* a path this script does not recognise runs everything, and so does any change
  under ``.github/`` or to this script;
* no ``before``, a force-push or rebase, an API error, a file list at GitHub's
  300-file cap: everything;
* the workflows test ``!= 'false'``, not ``== 'true'``, and also run when the
  scope job itself did not succeed, so a crash here runs everything too.

What "this push" means
----------------------
On ``synchronize`` the changed files are those since the last commit of this PR
whose run of this workflow concluded ``success`` (a ``before`` whose run failed
or was cancelled by the next push has NOT been checked, so its changes stay in
scope until a run is green). With no green run yet, it is the whole PR. On
``opened``/``reopened`` it is the whole PR.

The cost, stated plainly: a job group that a later push cannot affect shows as
skipped on the PR's head commit. It ran, green, on an earlier commit of the
same PR. The ``ci:full`` label is how a reviewer demands it at the head.

A push to main
--------------
Runs everything unless the tree is proven already built: the merged PR's last
Build and Deploy run concluded success, that run recorded (in its scope notice)
the tree it tested, that tree equals this commit's tree, and every verification
job in that run concluded success (not skipped). Even then the unit tests and
the image build still run on main: the first feeds SonarCloud's main-branch
analysis, the second publishes the ``:main`` image.

Standard library only: it runs on a bare runner before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Optional, Pattern, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Areas: what a path is
# --------------------------------------------------------------------------- #

CI = "ci"  # the CI definition itself: always runs everything
PYTHON = "python"  # the product, and everything that builds, packages or runs it
TESTS = "tests"  # the pytest tree
ANDROID = "android"
IOS = "ios"
DOCS = "docs"  # prose and evidence the runtime does not read; tests and guards do
INERT = "inert"  # read by no job in any scoped workflow
UNKNOWN = "unknown"  # not recognised: runs everything

# First match wins. A path matching nothing is UNKNOWN. Keep INERT short: it is
# the only list that can turn checking OFF for a file something reads, and
# tests/tools/test_ci_changed_scope.py fails if a test or guard names one.
RULES: Tuple[Tuple[str, str], ...] = (
    (".github/**", CI),
    ("tools/ci/**", CI),
    ("CHANGELOG*.md", INERT),
    ("benchmark_results/**", INERT),
    ("ciris_signet.svg", INERT),
    (".vscode/**", INERT),
    # The safety corpora are read by tools/qa_runner modules, not only by pytest.
    ("tests/safety/**", PYTHON),
    ("tests/**", TESTS),
    ("apps/ios/**", IOS),
    # The rest of apps/ is the Android shell and the Gradle root it builds from.
    ("apps/**", ANDROID),
    ("docs/**", DOCS),
    ("FSD/**", DOCS),
    ("qa_reports/**", DOCS),
    ("compliance/**", DOCS),
    ("formal/**", DOCS),
    ("evidence/**", DOCS),
    # Root-level only: `*` does not cross a `/`. A .md inside a package stays PYTHON.
    ("*.md", DOCS),
    ("LICENSE", DOCS),
    ("NOTICE", DOCS),
    ("llms.txt", DOCS),
    ("ciris_engine/**", PYTHON),
    ("ciris_adapters/**", PYTHON),
    ("ciris_sdk/**", PYTHON),
    ("tools/**", PYTHON),
    ("localization/**", PYTHON),
    ("config/**", PYTHON),
    ("docker/**", PYTHON),
    ("installers/**", PYTHON),
    ("deployment/**", PYTHON),
    ("scripts/**", PYTHON),
    ("packages/**", PYTHON),
    ("main.py", PYTHON),
    ("version.py", PYTHON),
    ("setup.py", PYTHON),
    ("grace.py", PYTHON),
    ("pyproject.toml", PYTHON),
    ("MANIFEST.in", PYTHON),
    ("requirements*.txt", PYTHON),
    ("mypy.ini", PYTHON),
    ("pytest.ini", PYTHON),
    (".coveragerc*", PYTHON),
    ("sonar-project.properties", PYTHON),
    ("Dockerfile", PYTHON),
    (".dockerignore", PYTHON),
    ("docker-compose*.yml", PYTHON),
    (".gitattributes", PYTHON),
    (".pre-commit-config.yaml", PYTHON),
)

# Build and Deploy job groups, and the areas that can affect each.
#   unit    = Type Check, Test (8 shards), Test Summary
#   backend = Test (persist backend = postgres)
#   product = Staged QA, Build Wheel (3 + headless), Desktop Payload (5)
#   image   = Build Docker Images
# The unit tests and the Type Check guards read the docs and both app shells
# (tests open files under FSD/, docs/, qa_reports/ and apps/), so only
# an INERT change skips them.
GROUP_AREAS: Dict[str, FrozenSet[str]] = {
    "unit": frozenset({PYTHON, TESTS, ANDROID, IOS, DOCS}),
    "backend": frozenset({PYTHON, TESTS}),
    "product": frozenset({PYTHON}),
    "image": frozenset({PYTHON}),
}

# Workflows that keep `on.pull_request.paths` as the outer (cumulative) filter
# and ask this script whether THIS push matched. The lists mirror the workflow
# files exactly; tests/tools/test_ci_changed_scope.py fails on any drift.
WORKFLOW_PATHS: Dict[str, Tuple[str, ...]] = {
    "windows-desktop-ui": (
        "ciris_engine/logic/setup/**",
        "ciris_engine/logic/config/**",
        "ciris_engine/logic/utils/env_file.py",
        "ciris_engine/logic/utils/path_resolution.py",
        "ciris_engine/logic/utils/latest_link.py",
        "ciris_engine/logic/adapters/api/routes/setup/**",
        "tools/qa_runner/modules/web_ui/**",
        "tools/qa_runner/platform_procs.py",
        "client/**",
        ".github/workflows/windows-desktop-ui.yml",
    ),
    "upgrade-longjump": (
        "ciris_engine/logic/persistence/**",
        "ciris_engine/logic/runtime/**",
        "ciris_engine/logic/services/infrastructure/authentication/**",
        "ciris_engine/logic/adapters/api/routes/setup/**",
        "requirements.txt",
        ".github/workflows/upgrade-longjump.yml",
    ),
}
# A change to the scope machinery re-runs the path-table workflows as well.
SCOPE_MACHINERY = "tools/ci/**"

FULL_LABEL = "ci:full"
SCOPE_JOB_NAME = "Scope"
NOTICE_TITLE = "ci-scope"
FILE_CAP = 300  # GitHub's compare API returns at most this many files
GREEN_CANDIDATES = 5

# Test shards at once. A release build keeps all eight so its wall-clock is what
# it was; any other run takes two waves of four.
TEST_SHARDS = 8
TEST_PARALLEL_DEFAULT = 4

# What must have concluded `success` in the merged PR's run for a main push to
# skip the verification jobs: job-name prefix -> how many. Mirrors build.yml and
# desktop-payload.yml; the test file checks the counts against both.
PROOF_JOBS: Dict[str, int] = {
    "Test (persist backend = postgres)": 1,
    "Staged QA (": 2,
    "Build Wheel (": 4,
    "Desktop Payload / Desktop Payload (": 5,
}

_UNSUPPORTED_GLOB = set("?+[]!{}")


def glob_to_regex(pattern: str) -> Pattern[str]:
    """GitHub path-filter globs, the subset this repo uses: ``*`` stays inside a
    path segment, ``**`` crosses them. Anything else is refused, not guessed."""
    bad = _UNSUPPORTED_GLOB.intersection(pattern)
    if bad:
        raise ValueError(f"unsupported glob syntax {sorted(bad)} in {pattern!r}")
    out: List[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


_COMPILED: Dict[str, Pattern[str]] = {}


def matches(pattern: str, path: str) -> bool:
    rx = _COMPILED.get(pattern)
    if rx is None:
        rx = _COMPILED[pattern] = glob_to_regex(pattern)
    return rx.match(path) is not None


def classify(path: str) -> str:
    for pattern, area in RULES:
        if matches(pattern, path):
            return area
    return UNKNOWN


# --------------------------------------------------------------------------- #
# The event
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Facts:
    """Everything the decision reads from the triggering event."""

    event_name: str
    ref: str = ""
    repo: str = ""
    sha: str = ""
    workflow: str = "build.yml"
    default_branch: str = "main"
    action: str = ""
    pr_number: int = 0
    head_ref: str = ""
    base_ref: str = ""
    head_sha: str = ""
    base_sha: str = ""
    before: str = ""
    tree: str = ""


def _is_release_branch(name: str) -> bool:
    return name == "release" or name.startswith("release/")


def release_reason(facts: Facts) -> Optional[str]:
    """Why this is a release build (which runs every job at full width), or None."""
    if facts.event_name == "workflow_dispatch":
        return "workflow_dispatch runs everything"
    if facts.event_name == "schedule":
        return "a scheduled run runs everything"
    if facts.ref.startswith("refs/tags/"):
        return "a tag build runs everything"
    if facts.ref.startswith("refs/heads/") and _is_release_branch(facts.ref[len("refs/heads/") :]):
        return "a release branch runs everything"
    if facts.event_name == "pull_request":
        if _is_release_branch(facts.head_ref):
            return f"PR head {facts.head_ref} is a release branch"
        if _is_release_branch(facts.base_ref):
            return f"PR base {facts.base_ref} is a release branch"
    return None


@dataclass(frozen=True)
class Decision:
    forced: Optional[str] = None  # run everything, and why
    release: bool = False
    files: Tuple[str, ...] = ()
    base: str = ""  # the commit the files were diffed from
    main_push: bool = False
    main_proven: bool = False
    note: str = ""

    @property
    def areas(self) -> FrozenSet[str]:
        return frozenset(classify(f) for f in self.files)


Fetch = Callable[[str], Optional[object]]


def _obj(value: object) -> Dict[str, object]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[object]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class Comparison:
    behind_by: int
    files: Tuple[str, ...]


def compare(fetch: Fetch, repo: str, base: str, head: str) -> Optional[Comparison]:
    """Files changed from the merge base of ``base`` and ``head`` to ``head``.
    None when the answer cannot be trusted (API error, malformed body, file cap)."""
    body = fetch(f"repos/{repo}/compare/{base}...{head}?per_page=1")
    data = _obj(body)
    behind = data.get("behind_by")
    raw = data.get("files")
    if not isinstance(behind, int) or isinstance(behind, bool) or not isinstance(raw, list):
        return None
    if len(raw) >= FILE_CAP:
        return None
    names: List[str] = []
    for entry in raw:
        item = _obj(entry)
        name = _str(item.get("filename"))
        if not name:
            return None
        names.append(name)
        previous = _str(item.get("previous_filename"))  # a rename touches both paths
        if previous:
            names.append(previous)
    return Comparison(behind_by=behind, files=tuple(names))


def live_labels(fetch: Fetch, repo: str, number: int) -> Optional[List[str]]:
    body = fetch(f"repos/{repo}/issues/{number}/labels?per_page=100")
    if not isinstance(body, list):
        return None
    return [_str(_obj(item).get("name")) for item in body]


def green_heads(fetch: Fetch, facts: Facts) -> Optional[List[str]]:
    """Head SHAs of this PR whose run of this workflow concluded success, newest first."""
    body = fetch(
        f"repos/{facts.repo}/actions/workflows/{facts.workflow}/runs"
        f"?event=pull_request&status=success&branch={urllib.parse.quote(facts.head_ref, safe='/')}&per_page=30"
    )
    runs = _obj(body).get("workflow_runs")
    if not isinstance(runs, list):
        return None
    out: List[str] = []
    for entry in runs:
        run = _obj(entry)
        if run.get("conclusion") != "success":
            continue
        numbers = [_obj(p).get("number") for p in _list(run.get("pull_requests"))]
        if facts.pr_number not in numbers:
            continue  # another PR from a same-named branch, or a fork: not ours to trust
        sha = _str(run.get("head_sha"))
        if sha and sha not in out:
            out.append(sha)
    return out


def decide_pull_request(facts: Facts, fetch: Fetch) -> Decision:
    labels = live_labels(fetch, facts.repo, facts.pr_number)
    if labels is None:
        return Decision(forced="could not read the PR's labels")
    if FULL_LABEL in labels:
        return Decision(forced=f"the PR carries the {FULL_LABEL} label")
    if not facts.head_sha or not facts.base_sha:
        return Decision(forced="the event names no head or base commit")

    if facts.action in ("opened", "reopened"):
        whole = compare(fetch, facts.repo, facts.base_sha, facts.head_sha)
        if whole is None:
            return Decision(forced="could not list the PR's changed files")
        return Decision(files=whole.files, base=facts.base_sha, note=f"{facts.action}: the whole PR")

    if facts.action != "synchronize":
        return Decision(forced=f"unrecognised pull_request action {facts.action!r}")

    if not facts.before or set(facts.before) == {"0"}:
        return Decision(forced="the push names no `before` commit")
    since_before = compare(fetch, facts.repo, facts.before, facts.head_sha)
    if since_before is None:
        return Decision(forced="could not compare `before` with the head")
    if since_before.behind_by != 0:
        return Decision(forced="force-push or rebase: `before` is not an ancestor of the head")

    greens = green_heads(fetch, facts)
    if greens is None:
        return Decision(forced="could not list this PR's earlier runs")
    for sha in greens[:GREEN_CANDIDATES]:
        if sha == facts.head_sha:
            continue  # a re-run of a green head re-checks what that push changed
        if sha == facts.before:
            return Decision(files=since_before.files, base=sha, note="since the previous push, which was green")
        since_green = compare(fetch, facts.repo, sha, facts.head_sha)
        if since_green is None:
            return Decision(forced="could not compare the last green commit with the head")
        if since_green.behind_by == 0:
            return Decision(files=since_green.files, base=sha, note="since the last green run of this PR")
    whole = compare(fetch, facts.repo, facts.base_sha, facts.head_sha)
    if whole is None:
        return Decision(forced="could not list the PR's changed files")
    return Decision(files=whole.files, base=facts.base_sha, note="no green run of this PR yet: the whole PR")


def prove_main(facts: Facts, fetch: Fetch) -> Tuple[bool, str]:
    """Was exactly this tree already built green by the merged PR's run?"""
    if not re.fullmatch(r"[0-9a-f]{40}", facts.tree):
        return False, "this commit's tree hash is unknown"
    pulls = fetch(f"repos/{facts.repo}/commits/{facts.sha}/pulls?per_page=100")
    if not isinstance(pulls, list):
        return False, "could not look up the merged PR"
    merged = [
        p
        for p in (_obj(item) for item in pulls)
        if p.get("merged_at")
        and p.get("merge_commit_sha") == facts.sha
        and _obj(p.get("base")).get("ref") == facts.default_branch
    ]
    if len(merged) != 1:
        return False, f"{len(merged)} merged PRs name this commit as their merge commit (need exactly 1)"
    pull = merged[0]
    head = _obj(pull.get("head"))
    head_sha = _str(head.get("sha"))
    if _obj(head.get("repo")).get("full_name") != facts.repo:
        return False, "the merged PR came from a fork (its run had no secrets)"
    if not head_sha:
        return False, "the merged PR names no head commit"

    body = fetch(
        f"repos/{facts.repo}/actions/workflows/{facts.workflow}/runs?event=pull_request&head_sha={head_sha}&per_page=30"
    )
    runs = _obj(body).get("workflow_runs")
    if not isinstance(runs, list):
        return False, "could not list the merged PR's runs"
    green = [
        r
        for r in (_obj(item) for item in runs)
        if r.get("status") == "completed"
        and r.get("conclusion") == "success"
        and r.get("head_sha") == head_sha
        and _obj(r.get("head_repository")).get("full_name") == facts.repo
        and isinstance(r.get("id"), int)
    ]
    if not green:
        return False, f"no successful run of {facts.workflow} on the PR head {head_sha[:9]}"
    run_id = max(int(str(r["id"])) for r in green)

    jobs_body = fetch(f"repos/{facts.repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = _obj(jobs_body).get("jobs")
    if not isinstance(jobs, list) or len(jobs) >= 100:
        return False, f"could not list the jobs of run {run_id}"
    by_name = [(_str(_obj(j).get("name")), _obj(j)) for j in jobs]

    scope_jobs = [j for name, j in by_name if name == SCOPE_JOB_NAME and j.get("conclusion") == "success"]
    if len(scope_jobs) != 1 or not isinstance(scope_jobs[0].get("id"), int):
        return False, f"run {run_id} has no successful {SCOPE_JOB_NAME} job"
    notes = fetch(f"repos/{facts.repo}/check-runs/{scope_jobs[0]['id']}/annotations?per_page=50")
    if not isinstance(notes, list):
        return False, f"could not read the scope notice of run {run_id}"
    trees = set()
    for item in notes:
        note = _obj(item)
        if note.get("title") != NOTICE_TITLE:
            continue
        found = re.search(r"\btree=([0-9a-f]{40})\b", _str(note.get("message")))
        if found:
            trees.add(found.group(1))
    if trees != {facts.tree}:
        return False, f"run {run_id} tested tree {sorted(trees) or 'unrecorded'}, this commit is {facts.tree}"

    for prefix, wanted in PROOF_JOBS.items():
        hits = [j for name, j in by_name if name.startswith(prefix)]
        ok = [j for j in hits if j.get("conclusion") == "success"]
        if len(hits) != wanted or len(ok) != wanted:
            return False, f"run {run_id}: {len(ok)}/{wanted} `{prefix}` jobs succeeded ({len(hits)} present)"
    return True, f"tree {facts.tree[:9]} was built green by run {run_id} of PR #{pull.get('number')}"


def decide(facts: Facts, fetch: Fetch) -> Decision:
    release = release_reason(facts)
    if release:
        return Decision(forced=release, release=True)
    if facts.event_name == "pull_request":
        return decide_pull_request(facts, fetch)
    if facts.event_name == "push" and facts.ref == f"refs/heads/{facts.default_branch}":
        proven, why = prove_main(facts, fetch)
        return Decision(main_push=True, main_proven=proven, note=why)
    return Decision(forced=f"unrecognised event {facts.event_name!r} on {facts.ref!r}")


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #


def _flag(value: bool) -> str:
    return "true" if value else "false"


def outputs(decision: Decision) -> Dict[str, str]:
    """The named booleans the workflows read. Every key is always present."""
    areas = decision.areas
    unsure = sorted(f for f in decision.files if classify(f) in (CI, UNKNOWN))
    everything = decision.forced is not None or bool(unsure)

    if decision.forced is not None:
        reason = decision.forced
    elif decision.main_push:
        reason = decision.note
    elif unsure:
        kind = "CI definition" if classify(unsure[0]) == CI else "unrecognised path"
        reason = f"{kind} changed: {unsure[0]}" + (f" (+{len(unsure) - 1} more)" if len(unsure) > 1 else "")
    else:
        reason = decision.note

    out: Dict[str, str] = {}
    if decision.main_push:
        # unit feeds SonarCloud's main-branch analysis; image publishes :main.
        groups = {"unit": True, "image": True, "backend": not decision.main_proven, "product": not decision.main_proven}
        everything = not decision.main_proven
    else:
        groups = {name: everything or bool(areas & wanted) for name, wanted in GROUP_AREAS.items()}
    for name, on in groups.items():
        out[name] = _flag(on)

    machinery = any(matches(SCOPE_MACHINERY, f) for f in decision.files)
    for workflow, patterns in WORKFLOW_PATHS.items():
        hit = any(matches(p, f) for p in patterns for f in decision.files)
        forced = decision.forced is not None or decision.main_push
        out[workflow.replace("-", "_")] = _flag(forced or machinery or hit)

    for area in (PYTHON, TESTS, ANDROID, IOS, DOCS):
        out[area] = _flag(everything or area in areas)
    out["docs_only"] = _flag(not everything and bool(decision.files) and areas <= {DOCS, INERT})
    out["run_all"] = _flag(everything)
    out["test_max_parallel"] = str(TEST_SHARDS if decision.release else TEST_PARALLEL_DEFAULT)
    out["changed_files"] = "n/a" if (decision.forced is not None or decision.main_push) else str(len(decision.files))
    out["base"] = decision.base
    out["reason"] = " ".join(reason.split())
    return out


def notice(out: Dict[str, str], tree: str) -> str:
    """One line, shown on the run page and read back by ``prove_main``."""
    keys = ("run_all", "unit", "backend", "product", "image")
    return f"tree={tree or 'unknown'} " + " ".join(f"{k}={out[k]}" for k in keys) + f" reason={out['reason']}"


def summary(out: Dict[str, str], facts: Facts, decision: Decision) -> str:
    lines = [
        "## CI scope",
        "",
        f"**{'Everything runs' if out['run_all'] == 'true' else 'Scoped run'}**: {out['reason']}",
        "",
        "| output | value |",
        "|---|---|",
    ]
    lines += [f"| `{key}` | {value} |" for key, value in out.items() if key != "reason"]
    if decision.files:
        lines += ["", f"Changed since `{decision.base[:9]}` ({len(decision.files)} paths):", ""]
        lines += [f"- `{f}` ({classify(f)})" for f in decision.files[:40]]
        if len(decision.files) > 40:
            lines.append(f"- ... {len(decision.files) - 40} more")
    lines += [
        "",
        f"A skipped job group ran on an earlier commit of this PR, or cannot be affected by this push. "
        f"Add the `{FULL_LABEL}` label and re-run this run (or push again) to run everything at the head.",
        "",
        f"Event `{facts.event_name}` `{facts.action}` on `{facts.ref}`; tested tree `{facts.tree or 'unknown'}`.",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# The runner side
# --------------------------------------------------------------------------- #


def api_fetch(path: str) -> Optional[object]:
    """GET one GitHub API path as JSON. None on any failure: the caller fails open."""
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ci-scope"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        try:
            request = urllib.request.Request(f"{base}/{path}", headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 - fixed https API host
                parsed: object = json.loads(response.read().decode("utf-8"))
                return parsed
        except urllib.error.HTTPError as exc:
            print(f"scope: GET {path} -> HTTP {exc.code}", file=sys.stderr)
            if exc.code < 500 and exc.code != 429:
                return None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            print(f"scope: GET {path} failed: {exc}", file=sys.stderr)
        time.sleep(2 * (attempt + 1))
    return None


def _head_tree() -> str:
    try:
        done = subprocess.run(  # nosec B603 B607 - fixed argv, git from the runner image
            ["git", "rev-parse", "HEAD^{tree}"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    tree = done.stdout.strip()
    return tree if done.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", tree) else ""


def facts_from_env(workflow: str) -> Facts:
    event: Dict[str, object] = {}
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                event = _obj(json.load(handle))
        except (OSError, ValueError):
            event = {}
    pull = _obj(event.get("pull_request"))
    head = _obj(pull.get("head"))
    base = _obj(pull.get("base"))
    number = pull.get("number")
    return Facts(
        event_name=os.environ.get("GITHUB_EVENT_NAME", ""),
        ref=os.environ.get("GITHUB_REF", ""),
        repo=os.environ.get("GITHUB_REPOSITORY", ""),
        sha=os.environ.get("GITHUB_SHA", ""),
        workflow=workflow,
        default_branch=_str(_obj(event.get("repository")).get("default_branch")) or "main",
        action=_str(event.get("action")),
        pr_number=number if isinstance(number, int) else 0,
        head_ref=_str(head.get("ref")),
        base_ref=_str(base.get("ref")),
        head_sha=_str(head.get("sha")),
        base_sha=_str(base.get("sha")),
        before=_str(event.get("before")),
        tree=_head_tree(),
    )


def _append(env_name: str, text: str) -> None:
    target = os.environ.get(env_name, "")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--workflow", default="build.yml", help="workflow file whose earlier runs count as green")
    parser.add_argument(
        "--files-from",
        default="",
        help="classify the paths in this file ('-' = stdin) as one ordinary PR push and print the outputs; no API",
    )
    args = parser.parse_args(argv)

    if args.files_from:
        handle = sys.stdin if args.files_from == "-" else open(args.files_from, encoding="utf-8")
        with handle:
            paths = tuple(line.strip() for line in handle if line.strip())
        for key, value in outputs(Decision(files=paths, note="--files-from")).items():
            print(f"{key}={value}")
        return 0

    facts = facts_from_env(args.workflow)
    try:
        decision = decide(facts, api_fetch)
    except Exception as exc:  # noqa: BLE001 - any failure here must run everything, never skip
        decision = Decision(forced=f"scope detection raised {type(exc).__name__}: {exc}")
    out = outputs(decision)
    _append("GITHUB_OUTPUT", "".join(f"{key}={value}\n" for key, value in out.items()))
    _append("GITHUB_STEP_SUMMARY", summary(out, facts, decision))
    line = notice(out, facts.tree)
    print(f"::notice title={NOTICE_TITLE}::{line}")
    for key, value in out.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
