"""A harness run on test builds uses those builds or fails; it never quietly runs the published pin."""

import json
from pathlib import Path

import pytest

from tools.dev import harness_candidates as hc

SERVER_ASSETS = [
    "ciris_server-0.7.6-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
    "ciris_server-0.7.6-cp310-abi3-manylinux_2_17_aarch64.whl",
    "ciris_server-0.7.6-cp310-abi3-macosx_11_0_arm64.whl",
    "ciris_server-0.7.6-cp310-abi3-win_amd64.whl",
    "ciris_server-0.7.6-cp310-abi3-android_24_x86_64.whl",
    "ciris_server-0.7.6-cp310-abi3-android_24_arm64_v8a.whl",
    "ciris_server-0.7.6-cp310-abi3-android_24_armeabi_v7a.whl",
    "ciris-server-v0.7.6-ios.tar.gz",
    "SHA256SUMS",
]
V = "0.6.19+preview.gabcdef0"
CLIENT_ASSETS = [
    f"ciris_client-{V}-py3-none-any.whl",
    f"ciris_client-{V}-py3-none-manylinux_2_17_x86_64.whl",
    f"ciris_client-{V}-py3-none-macosx_11_0_arm64.whl",
    f"ciris_client-{V}-py3-none-macosx_10_9_x86_64.whl",
    f"ciris_client-{V}-py3-none-win_amd64.whl",
    f"ciris-client-{V}.aar",
    f"ciris-client-{V}-cards.zip",
]
BOTH = {
    "server": {"form": "candidate", "version": "test-0.7.6-0123abcd"},
    "client": {"form": "preview", "version": "preview-0619"},
}


def _env(**components):
    return {"HARNESS_COMPONENTS": json.dumps(components)}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "apps/android/wheels").mkdir(parents=True)
    (tmp_path / "requirements.txt").write_text("a==1\nciris-server==0.7.5  # why\nciris-client==0.6.18  # why\n")
    (tmp_path / "apps/android/build.gradle").write_text('install "ciris-server==0.7.5"  // x\n')
    (tmp_path / "apps/android/wheels/ciris_server-0.6.6-cp310-abi3-android_24_x86_64.whl").write_text("old")
    return tmp_path


@pytest.fixture
def releases(monkeypatch):
    held = {"test-0.7.6-0123abcd": list(SERVER_ASSETS), "preview-0619": list(CLIENT_ASSETS)}

    def gh(argv):
        tag = argv[2]
        if argv[1] == "view":
            return json.dumps({"assets": [{"name": a} for a in held[tag]]})
        name, folder = argv[argv.index("--pattern") + 1], Path(argv[argv.index("--dir") + 1])
        assert name in held[tag]
        (folder / name).write_text("new")
        return ""

    monkeypatch.setattr(hc, "_gh", gh)
    return held


@pytest.mark.parametrize("env", [{}, _env(server={"form": "pin"}, client={"form": "pin", "version": "v0.6.18"})])
def test_an_ordinary_run_changes_nothing(tree, env):
    before = (tree / "requirements.txt").read_text()
    done = hc.prepare("linux", tree / "dl", env, tree)
    assert (done.versions, done.env) == ({}, {})
    assert (tree / "requirements.txt").read_text() == before


@pytest.mark.parametrize("platform,wheels", [("linux", 2), ("macos", 2), ("windows", 2), ("android", 4), ("ios", 0)])
def test_the_tree_can_only_install_the_test_builds(tree, releases, platform, wheels):
    done = hc.prepare(platform, tree / "dl", _env(**BOTH), tree)
    assert done.versions == {"server": "0.7.6", "client": V}
    pins = (tree / "requirements.txt").read_text()
    assert f"ciris-server==0.7.6\nciris-client=={V}\n" in pins and "0.7.5" not in pins and "0.6.18" not in pins
    assert len(list((tree / "dl").glob("*.whl"))) == wheels
    assert done.env["PIP_FIND_LINKS"].endswith("/dl")
    assert done.env["CIRIS_CLIENT_VERSION"] == V
    assert done.env["CIRIS_CLIENT_RELEASE_TAG"] == "preview-0619"
    assert done.env["CIRIS_SERVER_RELEASE_TAG"] == "test-0.7.6-0123abcd"


def test_android_gets_the_wheels_chaquopy_reads(tree, releases):
    hc.prepare("android", tree / "dl", _env(**BOTH), tree)
    held = sorted(p.name for p in (tree / "apps/android/wheels").glob("*.whl"))
    assert held == sorted(
        [f"ciris_client-{V}-py3-none-any.whl", *(a for a in SERVER_ASSETS if "android" in a)]
    ), "the old server wheel is gone"
    assert 'install "ciris-server==0.7.6"' in (tree / "apps/android/build.gradle").read_text()


@pytest.mark.parametrize("platform,missing", [("windows", "win_amd64"), ("android", "android_24_arm64"), ("linux", "manylinux")])
def test_a_missing_wheel_is_an_error_not_the_pin(tree, releases, platform, missing):
    releases["test-0.7.6-0123abcd"] = [a for a in SERVER_ASSETS if missing not in a]
    before = (tree / "requirements.txt").read_text()
    with pytest.raises(hc.CandidateError, match="has 0 assets"):
        hc.prepare(platform, tree / "dl", _env(**BOTH), tree)
    assert (tree / "requirements.txt").read_text() == before


def test_a_release_with_two_versions_is_refused(tree, releases):
    releases["preview-0619"].append("ciris-client-0.6.18.aar")
    with pytest.raises(hc.CandidateError, match="expected one"):
        hc.prepare("linux", tree / "dl", _env(**BOTH), tree)


@pytest.mark.parametrize("component,form", [("client", "sha"), ("server", "wheel"), ("server", "tag")])
def test_a_form_this_build_does_not_take_is_refused(component, form):
    with pytest.raises(hc.CandidateError, match=form):
        hc.candidates(_env(**{component: {"form": form, "version": "x"}}))


def test_every_abi_the_apk_packs_has_a_wheel():
    import re

    gradle = (Path(__file__).resolve().parents[2] / "apps/android/build.gradle").read_text(encoding="utf-8")
    packed = re.findall(r'"([a-z0-9_-]+)"', " ".join(re.findall(r"abiFilters.*", gradle)))
    assert packed and {f"android_24_{abi.replace('-', '_')}" for abi in packed} <= set(hc.ANDROID_ABIS)


@pytest.mark.parametrize("version", ["0.6.19", V])
def test_the_ios_build_reads_a_test_builds_version(tmp_path, monkeypatch, version):
    """It read `0.6.18` out of `0.6.18+preview.g…`, called the framework wrong and stopped the build (run 50953197024)."""
    from tools import prepare_ios_build as ios

    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"ciris-client=={version}  # why\n")
    monkeypatch.setattr(ios, "REQUIREMENTS", requirements)
    assert ios.client_pin() == version
