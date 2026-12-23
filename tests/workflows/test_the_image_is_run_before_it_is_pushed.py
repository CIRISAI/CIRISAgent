"""The agent's Docker image is run before anybody can pull it. Until 3.1.2 it was only ever built."""

import pathlib

import yaml

_BUILD = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows" / "build.yml"


def test_no_push_comes_before_the_run():
    steps = yaml.safe_load(_BUILD.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
    [run] = [n for n, step in enumerate(steps) if "docker_image_check" in step.get("run", "")]
    builds = [(n, step["with"]) for n, step in enumerate(steps) if "build-push-action" in step.get("uses", "")]
    before = [with_ for n, with_ in builds if n < run]
    assert [with_.get("tags") for with_ in before] == ["ciris-agent:to-try"], "only the image to try is built before"
    assert all(not with_.get("push") for with_ in before)
    pushed = [with_ for n, with_ in builds if n > run and with_["file"] == before[0]["file"]]
    assert len(pushed) == 1 and pushed[0]["push"], "and the same Dockerfile is pushed after"
