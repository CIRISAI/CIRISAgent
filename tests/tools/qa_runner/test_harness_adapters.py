"""CIRISAgent's CIRISHarness host: the pieces that run without a runner (the legs themselves are proven in CI)."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

from tools.dev import harness_build as hb
from tools.qa_runner import harness_adapters as ha
from tools.qa_runner import harness_probe as hp

ROOT = Path(__file__).resolve().parents[3]


def test_manifest_names_only_existing_paths() -> None:
    doc = json.loads((ROOT / "ciris-harness.json").read_text(encoding="utf-8"))
    assert doc["host"] == "CIRISAgent"
    assert doc["adapters"] == "tools.qa_runner.harness_adapters"
    for member in ("runs", "platform_legs", "log_gate"):
        assert (ROOT / doc[member]).exists(), f"{member}: {doc[member]} does not exist"
    assert "cards_bundle" in doc["$comment"], "the TODO for CIRISHarness 0.6.0's cards_bundle is gone"


def test_every_platform_has_a_host() -> None:
    assert isinstance(ha.platform("linux"), ha.AgentDesktopHost)
    assert isinstance(ha.platform("macos"), ha.AgentDesktopHost)
    assert isinstance(ha.platform("ios"), ha.IOSHost)
    assert isinstance(ha.platform("android"), ha.AndroidHost)
    with pytest.raises(ha.LegFailed):
        ha.platform("plan9")


def test_teardown_of_a_leg_that_never_started_is_quiet(tmp_path) -> None:
    assert ha._stop(tmp_path / "agent.pid") == "none started"
    assert ha._copy_logs(ha.LegPaths(tmp_path / "work", tmp_path / "ev")) == "no agent logs"
    leg = _Leg(tmp_path)
    assert "nothing was started" not in ha.AndroidHost().teardown(leg, 1.0)  # type: ignore[arg-type]
    assert ha.IOSHost().teardown(leg, 1.0) == "nothing was started"  # type: ignore[arg-type]


def test_leg_paths_put_the_incidents_log_in_the_leg_home(tmp_path) -> None:
    p = ha.LegPaths(tmp_path / "linux", tmp_path / "ev")
    assert p.incidents_log == tmp_path / "linux" / "franc" / "logs" / "incidents_latest.log"


def test_a_desktop_legs_home_holds_the_escape_that_broke_windows_starts() -> None:
    """`\\f` in the path: read with escapes it is a form feed, and the data folder cannot be made (WinError 123)."""
    from pathlib import PureWindowsPath

    home = PureWindowsPath(r"D:\a\CIRISAgent\harness-work\windows") / ha.HOME_NAME
    assert "\\f" in str(home) and "\\a" in str(home)


def test_pinned_reads_exactly_one_requirement(tmp_path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("ciris-client==0.6.8  # note\nciris-server==0.6.10\n", encoding="utf-8")
    assert hb.pinned("ciris-client", req) == "0.6.8"
    assert hb.pinned("ciris-server", req) == "0.6.10"
    req.write_text("ciris-client==0.6.8\nciris-client==0.6.9\n", encoding="utf-8")
    with pytest.raises(hb.BuildFailed):
        hb.pinned("ciris-client", req)


def test_the_real_requirements_pin_both_components() -> None:
    assert hb.pinned("ciris-client")
    assert hb.pinned("ciris-server")


def test_build_refuses_a_platform_it_does_not_build() -> None:
    assert hb.main(["ios"]) == hb.NOT_YET


def test_probe_reads_setup_required() -> None:
    assert hp._setup_required('{"data": {"setup_required": true}}') is True
    assert hp._setup_required('{"data": {"setup_required": false}}') is False
    assert hp._setup_required("not json") is None


def test_probe_against_nothing_fails_every_fact() -> None:
    rep = hp.probe("http://127.0.0.1:9", "http://127.0.0.1:9")
    assert rep.tests and all(c.status != "passed" for c in rep.tests)


def test_manifest_pins_read_one_version_each_from_requirements() -> None:
    doc = json.loads((ROOT / "ciris-harness.json").read_text(encoding="utf-8"))
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    for component, dist in (("server", "ciris-server"), ("client", "ciris-client")):
        path, regex = doc["pins"][component].split(":", 1)
        assert path == "requirements.txt"
        found = re.findall(regex, req, re.M)
        assert found == [hb.pinned(dist)], f"pins.{component} reads {found}"
    assert doc["build"]["agent"] == {
        "cmd": "python tools/dev/harness_build.py wheel",
        "output": "dist/*.whl",
        "kind": "wheel",
        # one wheel per OS: the jar inside tags it for the platform it was built on
        "runs_on": {"linux": "ubuntu-latest", "macos": "macos-15", "windows": "windows-latest"},
        # gives the build `gh` access, which a run on test builds needs
        "setup_action": "./.github/actions/harness-build-setup",
    }


class _Leg:
    def __init__(self, tmp: Path, provider: str = "mock", llm_args: str = "--mock-llm") -> None:
        self.platform = "linux"
        self.work = tmp / "work"
        self.evidence = tmp / "ev"
        self.test_url = ""
        self.node_url = "http://127.0.0.1:9"
        self.node_env: dict[str, str] = {}
        self.vars = {"llm_args": llm_args}
        self.info: dict[str, str] = {}
        self.model = {"provider": provider, "id": "llm"}
        self.agent_url = ""
        self.builds: dict[str, dict[str, object]] = {}


def test_ai_on_the_mock_model_needs_the_agent_started_with_mock_llm(tmp_path) -> None:
    host = ha.AgentDesktopHost("linux")
    with pytest.raises(ha.LegFailed, match="started with"):
        host.ai(_Leg(tmp_path, llm_args=""), 5.0)  # type: ignore[arg-type]
    leg = _Leg(tmp_path)
    with pytest.raises(ha.LegFailed, match="does not answer"):
        host.ai(leg, 5.0)  # type: ignore[arg-type]
    assert leg.agent_url == ""


def test_ai_on_a_real_provider_is_unimplemented(tmp_path) -> None:
    pl = pytest.importorskip("ciris_harness.platform_leg")
    with pytest.raises(pl.StepUnimplemented):
        ha.AgentDesktopHost("linux").ai(_Leg(tmp_path, provider="openrouter"), 5.0)  # type: ignore[arg-type]


def test_the_agent_wheel_comes_from_the_run_build(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("HARNESS_AGENT_WHEEL", raising=False)
    wheel = tmp_path / "ciris_agent-2.0.0-py3-none-linux_x86_64.whl"
    wheel.write_bytes(b"")
    leg = _Leg(tmp_path)
    leg.builds = {"agent": {"wheel": str(wheel)}}
    assert ha.agent_wheel(leg) == wheel  # type: ignore[arg-type]
    leg.builds = {}
    monkeypatch.setenv("HARNESS_AGENT_WHEEL", str(tmp_path / "gone.whl"))
    with pytest.raises(ha.LegFailed, match="not a file"):
        ha.agent_wheel(leg)  # type: ignore[arg-type]


def test_only_linux_wraps_the_app_in_xvfb() -> None:
    jar = Path("CIRIS.jar")
    assert ha.AgentDesktopHost("linux").app_argv("java", jar)[0] == "xvfb-run"
    assert ha.AgentDesktopHost("macos").app_argv("java", jar) == ["java", "-jar", "CIRIS.jar"]
    assert ha.AgentDesktopHost("windows").app_argv("java", jar) == ["java", "-jar", "CIRIS.jar"]


def test_boot_needs_xvfb_only_on_linux(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ha, "find_java", lambda: "/opt/java/bin/java")
    monkeypatch.setattr(ha, "java_major", lambda java: (17, 'openjdk version "17.0.1"'))
    real_which = ha.shutil.which
    monkeypatch.setattr(ha.shutil, "which", lambda name: None if name == "xvfb-run" else real_which(name))
    with pytest.raises(ha.LegFailed, match="xvfb-run"):
        ha.AgentDesktopHost("linux").boot(_Leg(tmp_path), 5.0)  # type: ignore[arg-type]
    for platform in ("macos", "windows"):
        leg = _Leg(tmp_path)
        said = ha.AgentDesktopHost(platform).boot(leg, 5.0)  # type: ignore[arg-type]
        assert "desktop session" in said
        assert leg.vars["java"] == "/opt/java/bin/java"
        assert leg.vars["incidents_log"].endswith("incidents_latest.log")


def test_legs_declare_all_five() -> None:
    import yaml

    doc = yaml.safe_load((ROOT / "tools/qa_runner/harness_legs.yaml").read_text(encoding="utf-8"))
    assert set(doc["legs"]) == {"linux", "macos", "windows", "ios", "android"}
    assert doc["legs"]["android"]["build"] == "python3 tools/dev/harness_build.py android"
    assert all(leg["build"] is None and leg["why"] for p, leg in doc["legs"].items() if p != "android")
    # the app embeds its agent: `node` launches it, and the embedded Python's first start outlasts the default
    assert doc["legs"]["ios"]["limits"]["node"] >= 300


def test_ios_launch_env_reaches_the_app_only_through_simctl_child() -> None:
    env = ha.ios_launch_env({"CIRIS_NODE_IDENTITY_TTL_S": "2700"}, {"PATH": "/bin", "CIRIS_TRACE_RUN_KIND": "qa"})
    assert env["PATH"] == "/bin"
    assert env["SIMCTL_CHILD_CIRIS_NODE_IDENTITY_TTL_S"] == "2700"
    assert env["SIMCTL_CHILD_CIRIS_MOCK_LLM"] == "true"
    assert env["SIMCTL_CHILD_CIRIS_TEST_MODE"] == "true"
    assert env["SIMCTL_CHILD_CIRIS_TEST_PORT"] == str(ha.IOS_TEST_PORT)
    assert env["SIMCTL_CHILD_CIRIS_TRACE_RUN_KIND"] == "qa"
    assert env["SIMCTL_CHILD_CIRIS_SLEEP_IN_BACKGROUND"] == "true"
    assert "CIRIS_NODE_IDENTITY_TTL_S" not in env  # simctl itself would get it, never the app


def test_ios_install_without_the_hooks_app_fails_by_name(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("HARNESS_IOS_APP", raising=False)
    leg = _Leg(tmp_path)
    leg.vars["udid"] = "SIM-1"
    with pytest.raises(ha.LegFailed, match="HARNESS_IOS_APP"):
        ha.IOSHost().install(leg, 30.0)  # type: ignore[arg-type]


def test_the_node_and_app_run_without_the_checkout_on_pythonpath(monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    assert "PYTHONPATH" not in ha._agent_env()


def test_android_props_carry_the_ttl_the_mock_and_the_run_kind() -> None:
    props = dict(ha.android_props({"CIRIS_NODE_IDENTITY_TTL_S": "2700"}, "qa"))
    assert props == {
        "debug.CIRIS_TEST_MODE": "true",
        "debug.ciris.mock_llm": "true",
        "debug.ciris.trace_run_kind": "qa",
        "debug.ciris.sleep_in_background": "true",
        "debug.ciris.node_identity_ttl_s": "2700",
    }


def test_android_props_refuse_a_node_env_the_app_cannot_read() -> None:
    with pytest.raises(ha.LegFailed, match="CIRIS_SOMETHING_NEW"):
        ha.android_props({"CIRIS_SOMETHING_NEW": "1"}, "qa")


def test_the_android_mirror_keeps_the_last_copy_on_a_failed_read(tmp_path) -> None:
    from tools.qa_runner import harness_android_mirror as mirror

    out = tmp_path / "incidents_latest.log"
    out.write_text("kept")
    assert mirror.pull(str(tmp_path / "no-adb"), "emulator-5554", "pkg", "f", out) is False
    assert out.read_text() == "kept"


def test_a_live_run_tells_the_plan_which_provider_to_pick(monkeypatch):
    class Desktop:
        def state(self):
            return {"onDeviceModel": False}

    monkeypatch.setenv("HARNESS_MODEL", "openrouter:qwen/qwen3.6-35b-a3b")
    assert ha.facts("app", Desktop()) == {"provider": "other_provider", "device.on_device": False}
    monkeypatch.setenv("HARNESS_MODEL", "mock:llm")
    assert ha.facts("app", Desktop()) == {"device.on_device": False}
    with pytest.raises(ValueError, match="anthropic"):
        ha.ai_answers("anthropic:claude")


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_a_process_that_ended_is_not_waited_for_or_killed(tmp_path):
    """Nobody collects the exit of an agent the leg started: it is a zombie, and a zombie still takes a signal."""
    pidfile = tmp_path / "agent.pid"
    code = "import signal,sys,time; signal.signal(signal.SIGTERM, lambda *a: sys.exit(0)); print('up', flush=True); time.sleep(60)"
    ha._start([sys.executable, "-c", code], dict(os.environ), tmp_path / "log", pidfile, tmp_path, cwd=tmp_path)
    while "up" not in (tmp_path / "log").read_text():
        time.sleep(0.05)
    t0 = time.monotonic()
    assert ha._stop(pidfile, grace_s=15).endswith("stopped")
    assert time.monotonic() - t0 < 5


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
@pytest.mark.parametrize(
    ("states", "runs"),
    [(["Z"], False), ([], False), (["S"], True), (["Z", "R"], True), (None, True)],
)
def test_not_permitted_is_decided_by_the_states(monkeypatch, states, runs):
    """macOS answers EPERM for a group in which only ended processes are left. Read as "still running" it made the stop
    wait its whole time, then crash on the kill: the restart check on the Mac, run 51328509520."""
    from tools.qa_runner import platform_procs

    def refused(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(ha.os, "killpg", refused)
    monkeypatch.setattr(platform_procs, "group_states", lambda pgid: states)
    assert ha._group_runs(os.getpid()) is runs
