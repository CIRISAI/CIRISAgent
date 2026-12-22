"""The job that holds the pipeline key never runs code from a tag (the Bridge's review, 2026-12-22)."""

from pathlib import Path

import yaml

JOBS = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / ".github/workflows/register-builds.yml").read_text(encoding="utf-8")
)["jobs"]


def text(job):
    return yaml.safe_dump(JOBS[job])


def test_the_key_is_in_one_job_behind_the_approval():
    assert [name for name in JOBS if "secrets." in text(name)] == ["register"]
    assert JOBS["register"]["environment"] == "build-registry" and "environment" not in JOBS["stage"]


def test_that_job_takes_the_trees_as_data():
    said = text("register")
    assert JOBS["register"]["needs"] == "stage"
    assert "worktree" not in said and "stage_runtime" not in said and "-stable" not in said
    checkout = next(s for s in JOBS["register"]["steps"] if "checkout" in s.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ github.sha }}" and "filter=" in said


def test_it_starts_from_main_and_shows_each_tags_commit():
    assert "refs/heads/main" in JOBS["stage"]["if"]
    assert "GITHUB_STEP_SUMMARY" in text("stage") and "rev-parse" in text("stage")
