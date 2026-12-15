"""The desktop app's home is CIRIS_HOME or ~/ciris, never the directory `ciris-agent` was started in.

2026-12-15: `ciris-agent` started from a git checkout (~/CIRISHolon) wrote runtime/desktop/ and
ciris_holon/media/ into that repo, because the launcher used get_ciris_home(), which returns the
cwd in development mode. The server, the logs and the client's heartbeat all used ~/ciris.
"""

import subprocess
from pathlib import Path
from typing import Dict, List
from unittest.mock import patch

import pytest

from ciris_engine import desktop_launcher


def test_home_ignores_a_git_checkout_as_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "some_repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("CIRIS_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    assert desktop_launcher.desktop_home() == tmp_path / "user" / "ciris"


def test_home_honours_ciris_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path / "h"))
    assert desktop_launcher.desktop_home() == tmp_path / "h"
    assert desktop_launcher.desktop_home({"CIRIS_HOME": str(tmp_path / "e")}) == tmp_path / "e"


def test_private_copy_lands_in_home_not_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("CIRIS_HOME", raising=False)  # as on 2026-12-15: nothing set, cwd a checkout
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    jar = tmp_path / "site" / "CIRIS-linux-x64-1.6.13.jar"
    jar.parent.mkdir()
    jar.write_bytes(b"jar")
    copy = desktop_launcher._run_from_private_copy(jar)
    assert (tmp_path / "user" / "ciris") in copy.parents
    assert not (repo / "runtime").exists()


def test_jvm_output_goes_to_a_log_with_the_previous_kept(tmp_path: Path) -> None:
    env: Dict[str, str] = {"CIRIS_HOME": str(tmp_path)}
    logs = tmp_path / "logs"
    first = desktop_launcher._open_desktop_stderr_log(env)
    assert first is not None
    first.write(b"[video4linux2 @ 0x1] Cannot open video device /dev/video0\n")
    first.close()
    second = desktop_launcher._open_desktop_stderr_log(env)
    assert second is not None
    second.close()
    assert (logs / "desktop_app_output.log.1").read_bytes().startswith(b"[video4linux2")
    assert (logs / "desktop_app_output.log").read_bytes() == b""


def test_launch_passes_one_output_log_for_stdout_and_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    jar = tmp_path / "CIRIS-linux-x64-1.6.13.jar"
    jar.write_bytes(b"jar")
    seen: List[object] = []

    class _Proc:
        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    def _popen(args: List[str], **kw: object) -> _Proc:
        seen.append(kw.get("stderr"))
        seen.append(kw.get("stdout"))
        return _Proc()

    with patch.object(desktop_launcher, "find_desktop_jar", return_value=jar), patch.object(
        desktop_launcher, "find_java", return_value="java"
    ), patch.object(desktop_launcher, "_check_java_version", return_value=(True, "17")), patch.object(
        desktop_launcher, "_run_from_private_copy", return_value=jar
    ), patch.object(desktop_launcher.threading, "Thread"), patch.object(
        desktop_launcher.subprocess, "Popen", side_effect=_popen
    ):
        assert desktop_launcher.launch_desktop_app("http://localhost:8080") == 0
    assert len(seen) == 2 and seen[0] is not None and seen[0] is seen[1]
    assert getattr(seen[0], "name", "").endswith("desktop_app_output.log")
