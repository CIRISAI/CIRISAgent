"""One command from a clean checkout to the signed file for Google Play: what is missing is said first and all at once,
the key is the one Google knows, and the finished file is read again before anybody uploads it."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional

import pytest

from tools import fetch_client_artifacts
from tools.release import android_release as ar

PINS = ar.Pins(version="3.1.4", code="250", sdk="36", server="0.7.10", client="0.8.2")
FINGERPRINT = ":".join(ar.SIGNER[i : i + 2].upper() for i in range(0, 64, 2))
OTHER = ":".join(["AB"] * 32)


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in ("CIRIS_KEYSTORE_PATH", "CIRIS_KEYSTORE_PASSWORD", "CIRIS_KEY_PASSWORD", "CIRIS_KEY_ALIAS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def _java(place: Path, says: str, status: int = 0) -> Path:
    """A Java whose keytool says this, and writes down how it was called."""
    (place / "bin").mkdir(parents=True, exist_ok=True)
    (place / "says").write_text(says)
    tool = place / "bin" / "keytool"
    tool.write_text(f'#!/bin/sh\necho "$@" > "{place}/asked"\ncat "{place}/says"\nexit {status}\n')
    tool.chmod(0o755)
    return place


# ------------------------------------------------------------------------------------------------------------- the key


def test_the_key_that_google_knows_is_taken(home: Path) -> None:
    (home / "ciris-release-key.jks").write_bytes(b"x")
    (home / ".keystore_pass").write_text("made up\n")
    java = _java(home / "java", f"Alias name: ciris-release-key\n\t SHA256: {FINGERPRINT}\n")
    assert ar.key_problem(java) is None
    assert "made up" not in (home / "java" / "asked").read_text(), "the password stands in no command line"


@pytest.mark.parametrize("content", ["", " \n"])
def test_an_empty_password_is_refused_before_anything_is_built(home: Path, content: str) -> None:
    """Gradle took an empty one, and said so only after minutes of building."""
    (home / "ciris-release-key.jks").write_bytes(b"x")
    (home / ".keystore_pass").write_text(content)
    problem = ar.key_problem(_java(home / "java", ""))
    assert problem is not None and "none is set, or it is empty" in problem.what
    assert not (home / "java" / "asked").exists()


@pytest.mark.parametrize(
    "says, status, what",
    [
        ("keytool error: java.io.IOException: keystore password was incorrect", 1, "does not open"),
        ("keytool error: java.lang.Exception: Alias <ciris-release-key> does not exist", 1, "holds no key named"),
        (f"\t SHA256: {OTHER}\n", 0, "the right signing key"),
    ],
)
def test_a_key_that_cannot_sign_for_us_is_named(home: Path, says: str, status: int, what: str) -> None:
    (home / "ciris-release-key.jks").write_bytes(b"x")
    (home / ".keystore_pass").write_text("made up")
    problem = ar.key_problem(_java(home / "java", says, status))
    assert problem is not None and what in problem.what


def test_a_missing_key_is_to_be_copied_not_made_anew(home: Path) -> None:
    problem = ar.key_problem(home)
    assert problem is not None and "Don't make a new one" in problem.then


def test_the_password_comes_from_where_the_build_takes_it(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (home / ".keystore_pass").write_text("from the file\n")
    assert ar.password("CIRIS_KEYSTORE_PASSWORD", "cirisKeystorePassword") == "from the file"
    (home / ".gradle").mkdir()
    (home / ".gradle" / "gradle.properties").write_text(
        "org.gradle.daemon=true\ncirisKeystorePassword = from gradle \n"
    )
    assert ar.password("CIRIS_KEYSTORE_PASSWORD", "cirisKeystorePassword") == "from gradle"
    monkeypatch.setenv("CIRIS_KEYSTORE_PASSWORD", "from the environment")
    assert ar.password("CIRIS_KEYSTORE_PASSWORD", "cirisKeystorePassword") == "from the environment"


# ------------------------------------------------------------------------------------------------- what has to be there


def test_everything_that_is_missing_is_said_at_once(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    for name in ("find_java", "find_python", "find_sdk"):
        monkeypatch.setattr(ar, name, lambda: None)
    monkeypatch.setattr(ar, "left_overs", lambda _pins: [])
    monkeypatch.setattr(ar, "strangers", lambda: [])
    monkeypatch.setattr(ar, "checkout_state", lambda _pins: ("abc1234 a commit", ["apps/android/build.gradle"], []))
    monkeypatch.setattr(ar, "build", lambda *_: pytest.fail("nothing may be built"))
    assert ar.main([]) == 1
    said = capsys.readouterr().err
    for what in ("Java 17", "Python 3.10", "Android SDK", "a clean checkout: 1 tracked files"):
        assert what in said


def test_a_test_build_with_a_released_name_is_not_taken(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pip takes a wheel that lies there before the one on PyPI, and both are called the same."""
    wheel = tmp_path / "ciris_server-0.7.10-cp310-abi3-android_24_arm64_v8a.whl"
    wheel.write_bytes(b"a test build")
    monkeypatch.setattr(ar, "WHEELS", tmp_path)
    monkeypatch.setattr(ar, "ANDROID", tmp_path)
    monkeypatch.setattr(ar, "published_wheels", lambda *_: {wheel.name: "0" * 64})
    assert [m.what for m in ar.left_overs(PINS)] == [f"{wheel} is not the released file"]
    monkeypatch.setattr(ar, "published_wheels", lambda *_: {wheel.name: ar._sha256(wheel)})
    assert ar.left_overs(PINS) == []


def test_a_file_git_does_not_know_is_named_before_it_travels_in_the_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Also one that git ignores: the build takes whatever lies in our packages."""
    for name in (
        "ciris_engine/constants.py",
        "ciris_adapters/wallet/providers/_build_secrets.py",
        "ciris_engine/gui_static/index.html",  # no part of the app
        "ciris_engine/__pycache__/constants.pyc",
        "ciris_adapters/ciris_verify/libciris_verify_ffi.dylib",  # taken out again by the build
        "apps/android/wheels/pydantic_core-2.23.4-cp310-cp310-android_24_x86_64.whl",
        "apps/android/wheels/ciris_server-0.7.10-cp310-abi3-android_24_x86_64.whl",  # looked at by its sum
    ):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"")
    (tmp_path / ".gitignore").write_text("_build_secrets.py\n__pycache__/\ngui_static/\n")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@example.org"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", ".gitignore", "ciris_engine/constants.py"], check=True)

    def run(*command: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)

    monkeypatch.setattr(ar, "_run", run)
    monkeypatch.setattr(ar, "ROOT", tmp_path)
    (found,) = ar.strangers()
    assert "ciris_adapters/wallet/providers/_build_secrets.py" in found.what and "pydantic_core-2.23.4" in found.what
    assert not any(x in found.what for x in ("gui_static", "pycache", "constants.py", "dylib", "ciris_server"))


def test_without_the_ndk_it_is_said(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The build goes on without it: the libraries stay larger, and Google gets no symbols for crashes in them."""
    (tmp_path / "platforms" / "android-36").mkdir(parents=True)
    for name, answer in (("find_sdk", tmp_path), ("find_java", tmp_path), ("find_python", tmp_path)):
        monkeypatch.setattr(ar, name, lambda answer=answer: answer)
    monkeypatch.setattr(ar, "key_problem", lambda _java: None)
    monkeypatch.setattr(ar, "strangers", lambda: [])
    monkeypatch.setattr(ar, "left_overs", lambda _pins: [])
    monkeypatch.setattr(ar.shutil, "disk_usage", lambda _place: SimpleNamespace(free=10**12))
    monkeypatch.setattr(ar.shutil, "which", lambda _name: None)
    (said,) = ar.look(PINS)[1]
    assert f"NDK {ar.NDK}" in said.what and "Android Studio" in said.then and ar.NDK in said.then
    tool = tmp_path / "cmdline-tools" / "19.0" / "bin" / "sdkmanager"  # it isn't always called "latest"
    tool.parent.mkdir(parents=True)
    tool.touch()
    (said,) = ar.look(PINS)[1]
    assert said.then == f"'{tool}' --sdk_root='{tmp_path}' 'ndk;{ar.NDK}'"
    (tmp_path / "ndk" / ar.NDK).mkdir(parents=True)
    assert ar.look(PINS)[1] == []


def test_the_pins_are_read_from_this_checkout() -> None:
    pins = ar.read_pins()
    assert pins.version.count(".") == 2 and int(pins.code) >= 250 and pins.sdk.isdigit()
    assert f'"ciris-server=={pins.server}"' in ar.BUILD_GRADLE.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------------- the finished file


def _bundle(
    place: Path,
    version: str = "3.1.4",
    code: str = "250",
    without: str = "",
    machine: Optional[int] = None,
    extra: str = "ciris_engine/data/__init__.py",  # the build adds empty ones
) -> Path:
    def attribute(name: str, value: str) -> bytes:
        return b"\x12" + bytes([len(name)]) + name.encode() + b"\x1a" + bytes([len(value)]) + value.encode()

    def packed(files: Dict[str, bytes]) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for name, content in files.items():
                if not without or without not in name:
                    z.writestr(name, content)
        return out.getvalue()

    def elf(kind: int) -> bytes:
        return b"\x7fELF" + b"\0" * 14 + kind.to_bytes(2, "little")

    path = place / "android-release.aab"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "base/manifest/AndroidManifest.xml",
            attribute("package", ar.PACKAGE) + attribute("versionCode", code) + attribute("versionName", version),
        )
        z.writestr("base/assets/chaquopy/app.imy", packed({"ciris_engine/constants.py": b"", extra: b""}))
        if without != "symbols":
            z.writestr("BUNDLE-METADATA/com.android.tools.build.debugsymbols/arm64-v8a/libonnxruntime.so.sym", b"")
        dists = {f"{n}.dist-info/METADATA": b"" for n in ("ciris_server-0.7.10", "ciris_client-0.8.2")}
        z.writestr("base/assets/chaquopy/requirements-common.imy", packed(dists))
        for processor, kind in ar.PROCESSORS.items():
            library = {"ciris_server/_native.abi3.so": elf(machine or kind)}
            z.writestr(f"base/assets/chaquopy/requirements-{processor}.imy", packed(library))
    return path


def test_a_good_file_has_no_faults(tmp_path: Path) -> None:
    assert ar.faults_of(_bundle(tmp_path), PINS, _java(tmp_path / "java", f"SHA256: {FINGERPRINT}")) == []


@pytest.mark.parametrize(
    "made, says, fault",
    [
        ({}, "Not a signed jar file", "signed by nobody"),
        ({}, f"SHA256: {OTHER}", "not by the key Google knows"),
        ({"code": "249"}, f"SHA256: {FINGERPRINT}", "versionCode is '249', not '250'"),
        ({"version": "3.1.3"}, f"SHA256: {FINGERPRINT}", "versionName is '3.1.3'"),
        ({"without": "ciris_engine"}, f"SHA256: {FINGERPRINT}", "the assistant itself"),
        ({"without": "ciris_server-0.7.10"}, f"SHA256: {FINGERPRINT}", "ciris_server 0.7.10 is not inside"),
        ({"without": "_native"}, f"SHA256: {FINGERPRINT}", "the node for arm64-v8a is not inside"),
        ({"machine": 3}, f"SHA256: {FINGERPRINT}", "one for another processor"),
        ({"extra": "ciris_engine/left.py"}, f"SHA256: {FINGERPRINT}", "not in the repository: ciris_engine/left.py"),
        ({"without": "symbols"}, f"SHA256: {FINGERPRINT}", "no symbols"),
    ],
)
def test_what_must_not_be_uploaded(tmp_path: Path, made: Dict[str, str], says: str, fault: str) -> None:
    faults: List[str] = ar.faults_of(_bundle(tmp_path, **made), PINS, _java(tmp_path / "java", says))  # type: ignore[arg-type]
    assert any(fault in f for f in faults), faults


# ----------------------------------------------------------------------------------------- the client's library, without gh


def test_the_library_is_fetched_without_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: List[str] = []

    class Answer:
        def __enter__(self) -> "Answer":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def urlopen(request: urllib.request.Request, timeout: float) -> Answer:
        asked.append(f"{request.get_method()} {request.full_url}")
        if "0.0.0" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return Answer()

    monkeypatch.setattr(fetch_client_artifacts.urllib.request, "urlopen", urlopen)
    where = "https://github.com/CIRISAI/CIRISClient/releases/download/v0.8.2/ciris-client-0.8.2.aar"
    monkeypatch.setattr(fetch_client_artifacts.shutil, "which", lambda _name: None)
    assert fetch_client_artifacts.asset_url("0.8.2", "ciris-client-0.8.2.aar") == where
    monkeypatch.setattr(fetch_client_artifacts.shutil, "which", lambda _name: "/usr/bin/gh")
    refused = subprocess.CompletedProcess([], 4, "", "To get started with GitHub CLI, please run:  gh auth login")
    monkeypatch.setattr(fetch_client_artifacts.subprocess, "run", lambda *_a, **_k: refused)
    assert fetch_client_artifacts.asset_url("0.8.2", "ciris-client-0.8.2.aar") == where
    assert asked == [f"HEAD {where}"] * 2
    with pytest.raises(SystemExit, match="no public file"):
        fetch_client_artifacts.asset_url("0.0.0", "ciris-client-0.0.0.aar")


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script")
def test_the_command_works_from_any_folder(tmp_path: Path) -> None:
    command = ar.ROOT / "tools" / "build_release_aab.sh"
    assert os.access(command, os.X_OK)
    told = subprocess.run([str(command), "--help"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert told.returncode == 0 and "--check" in told.stdout
