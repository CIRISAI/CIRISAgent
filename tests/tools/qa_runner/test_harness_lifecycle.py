"""The `lifecycle` host part for CIRISHarness cycles (CIRISHarness#47): background, foreground, process, log,
session, probe. No device here: adb, simctl and HTTP are fakes, and what is pinned is what each one is ASKED and
how its answer is read. The cycle itself is proven by the engine on a runner."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest
import yaml

from tools.qa_runner import harness_adapters as ha
from tools.qa_runner import harness_lifecycle as hl

ROOT = Path(__file__).resolve().parents[3]
SPEC = ROOT / "tools" / "qa_runner" / "harness_runs" / "five_platform_sleep_resume.yaml"

ANDROID = hl.PhoneLeg(platform="android", device_id="emulator-5554", adb="/sdk/adb")
IOS_UDID = "SIM-1"


class Runner:
    """Records every argv; answers by the first rule whose words are all in the argv."""

    def __init__(self, rules: Optional[List[Tuple[Tuple[str, ...], int, str]]] = None) -> None:
        self.calls: List[List[str]] = []
        self.rules = rules or []

    def __call__(self, argv: List[str], timeout_s: float) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for words, rc, out in self.rules:
            if all(w in joined for w in words):
                return subprocess.CompletedProcess(argv, rc, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def said(self, *words: str) -> List[List[str]]:
        return [c for c in self.calls if all(w in " ".join(c) for w in words)]


class Http:
    def __init__(self, answers: Dict[str, Tuple[int, str]]) -> None:
        self.answers = answers
        self.calls: List[Tuple[str, str, bool]] = []

    def __call__(
        self, url: str, token: str = "", body: Optional[Dict[str, str]] = None, timeout: float = 5.0
    ) -> Tuple[int, str]:
        self.calls.append((url, token, body is not None))
        for part, answer in self.answers.items():
            if part in url:
                return answer
        return 0, ""


class Screen:
    def __init__(self, name: str = "Interact", dead: bool = False) -> None:
        self.name, self.dead = name, dead

    def screen(self) -> str:
        if self.dead:
            raise RuntimeError("no answer")
        return self.name


def _env(leg: hl.PhoneLeg) -> Dict[str, str]:
    env: Dict[str, str] = {}
    hl.export_leg(leg, env)
    return env


def _part(leg: hl.PhoneLeg, run: Optional[Runner] = None, http: Optional[Http] = None, now: float = 1_000_000.0):
    return hl.AppLifecycle(run=run or Runner(), http=http or Http({}), environ=_env(leg), clock=lambda: now)


# ─── which phone ──────────────────────────────────────────────────────────────


def test_the_leg_round_trips_through_the_environment() -> None:
    assert hl.exported_leg(_env(ANDROID)) == ANDROID


def test_no_phone_leg_is_unimplemented_by_name_and_does_nothing() -> None:
    run = Runner()
    part = hl.AppLifecycle(run=run, http=Http({}), environ={})
    with pytest.raises(Exception, match=hl.LEG_ENV):
        part.background("app", None)
    with pytest.raises(Exception, match=hl.LEG_ENV):
        part.process("app", None)
    assert run.calls == []


@pytest.mark.parametrize("raw", ["not json", "[]", '{"platform": "linux", "device_id": "x"}', '{"platform": "ios"}'])
def test_a_leg_that_is_not_a_phone_is_refused(raw: str) -> None:
    with pytest.raises(hl.LifecycleFailed):
        hl.exported_leg({hl.LEG_ENV: raw})


# ─── background / foreground ──────────────────────────────────────────────────


def test_android_background_presses_home_on_this_device() -> None:
    run = Runner()
    assert _part(ANDROID, run).background("app", None) is True
    assert run.calls == [["/sdk/adb", "-s", "emulator-5554", "shell", "input", "keyevent", "KEYCODE_HOME"]]


def test_android_foreground_is_the_start_intent_and_never_a_stop() -> None:
    run = Runner()
    assert _part(ANDROID, run).foreground("app", None) is True
    assert run.calls == [["/sdk/adb", "-s", "emulator-5554", *hl.ANDROID_START]]
    assert not run.said("force-stop") and not run.said("kill")


def test_the_host_starts_the_app_with_the_intent_the_part_returns_it_with() -> None:
    """MainActivity is `standard`: only an intent equal to the one that made the task brings it back untouched."""
    source = (ROOT / "tools" / "qa_runner" / "harness_adapters.py").read_text(encoding="utf-8")
    assert "self._adb(leg, list(lifecycle_part.ANDROID_START), 60)" in source
    assert source.count('"am", "start"') == 0, "a second, different start intent in the host"
    manifest = (ROOT / "apps" / "android" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    activity = manifest.split('android:name=".MainActivity"', 1)[1].split("</activity>", 1)[0]
    assert "launchMode" not in activity, "MainActivity has a launch mode now: re-read ANDROID_START's reason"


def test_a_refused_action_is_false_not_true() -> None:
    assert _part(ANDROID, Runner([(("KEYCODE_HOME",), 1, "")])).background("app", None) is False
    assert _part(ANDROID, Runner([(("am", "start"), 0, "Error: Activity class does not exist")])).foreground(
        "app", None
    ) is False


def test_ios_background_opens_another_app_and_foreground_relaunches_without_terminating() -> None:
    run = Runner()
    part = _part(hl.PhoneLeg(platform="ios", device_id=IOS_UDID, home="/h"), run)
    assert part.background("app", None) is True
    assert part.foreground("app", None) is True
    assert run.calls == [
        ["xcrun", "simctl", "launch", IOS_UDID, hl.IOS_OTHER_APP],
        ["xcrun", "simctl", "launch", IOS_UDID, hl.IOS_BUNDLE],
    ]
    assert not run.said("terminate")


# ─── the process's identity ───────────────────────────────────────────────────


def _stat(pid: int, start: int, comm: str = "iris.mobile.debug") -> str:
    # proc(5): pid (comm) then fields 3..21 (state ... itrealvalue), the start time (22), vsize (23)
    before = ["S", "1", "1", "0", "0", "-1", "4194560", "0", "0", "0", "0", "3", "4", "0", "0", "20", "0", "40", "0"]
    assert len(before) == 19
    return f"{pid} ({comm}) " + " ".join([*before, str(start), "9"]) + "\n"


def test_the_start_time_field_is_the_one_the_kernel_calls_starttime() -> None:
    """Against a real /proc: the 20th word after the name is field 22, and it does not change while we live."""
    stat = Path("/proc/self/stat")
    if not stat.exists():
        pytest.skip("no /proc here")
    words = stat.read_text().rsplit(")", 1)[-1].split()
    uptime_ticks = float(Path("/proc/uptime").read_text().split()[0]) * 100
    assert words[19].isdigit() and 0 < int(words[19]) <= uptime_ticks + 100
    assert stat.read_text().rsplit(")", 1)[-1].split()[19] == words[19]


def test_android_process_is_the_pid_and_the_kernels_start_time() -> None:
    run = Runner([(("pidof",), 0, "4242\n"), (("/proc/4242/stat",), 0, _stat(4242, 777123))])
    assert _part(ANDROID, run).process("app", None) == {"pid": 4242, "started": "777123"}
    assert run.said("run-as", hl.ANDROID_PACKAGE, "/proc/4242/stat"), "the stat is read as the app's own user"


def test_android_start_time_survives_a_process_name_with_spaces_and_brackets() -> None:
    run = Runner([(("pidof",), 0, "7\n"), (("/proc/7/stat",), 0, _stat(7, 55, comm="a b) (c"))])
    assert _part(ANDROID, run).process("app", None)["started"] == "55"


def test_a_restart_reads_as_a_different_process() -> None:
    before = _part(ANDROID, Runner([(("pidof",), 0, "10\n"), (("/proc/10/stat",), 0, _stat(10, 100))]))
    after = _part(ANDROID, Runner([(("pidof",), 0, "11\n"), (("/proc/11/stat",), 0, _stat(11, 900))]))
    assert before.process("app", None) != after.process("app", None)


def test_android_process_that_is_gone_or_unreadable_raises_instead_of_guessing() -> None:
    with pytest.raises(hl.LifecycleFailed, match="not running"):
        _part(ANDROID, Runner([(("pidof",), 1, "")])).process("app", None)
    with pytest.raises(hl.LifecycleFailed, match="no start time"):
        _part(ANDROID, Runner([(("pidof",), 0, "9\n"), (("/proc/9/stat",), 1, "")])).process("app", None)


def test_ios_process_is_launchds_pid_and_the_runners_start_time() -> None:
    listing = "PID\tStatus\tLabel\n-\t0\tcom.apple.other\n812\t0\tUIKitApplication:ai.ciris.mobile[a1b2][rb-legacy]\n"
    run = Runner([(("launchctl", "list"), 0, listing), (("ps", "-p", "812"), 0, "Sun Dec 13 10:00:00 2026\n")])
    part = _part(hl.PhoneLeg(platform="ios", device_id=IOS_UDID, home="/h"), run)
    assert part.process("app", None) == {"pid": 812, "started": "Sun Dec 13 10:00:00 2026"}
    with pytest.raises(hl.LifecycleFailed, match="not running"):
        _part(
            hl.PhoneLeg(platform="ios", device_id=IOS_UDID), Runner([(("launchctl",), 0, "-\t0\tcom.apple.other\n")])
        ).process("app", None)


# ─── the log ──────────────────────────────────────────────────────────────────


def test_lines_since_keeps_what_follows_a_kept_line() -> None:
    lines = [
        "2026-12-13 10:00:00.100 - a - INFO - early",
        "  continuation of early",
        "2026-12-13 10:00:30.250 - ciris_node.ciris_server - INFO - LIFECYCLE background — paused",
        "Traceback (most recent call last):",
        "12-13 10:00:31 no year, so no stamp of its own",
    ]
    kept = hl.lines_since(lines, datetime(2026, 12, 13, 10, 0, 30, 250000))
    assert kept == lines[2:]
    assert hl.lines_since(lines, datetime(2026, 12, 13, 10, 0, 30, 251000)) == []


def test_android_log_cuts_on_the_devices_clock_not_the_runners() -> None:
    """The device says it is 10:05:00; the engine asks for the last 40 s of ITS clock."""
    files = "\n".join(
        [
            "2026-12-13 10:04:10.000 - x - INFO - before the cycle",
            "2026-12-13 10:04:25.000 - ciris_node.ciris_server - INFO - LIFECYCLE background — paused",
        ]
    )
    logcat = "2026-12-13 10:04:00.000  1  1 I NodeLifecycle: old\n2026-12-13 10:04:50.000  1  1 I NodeLifecycle: woke\n"
    run = Runner(
        [
            (("shell", "date"), 0, "2026-12-13 10:05:00\n"),
            (("run-as", "ciris_agent_"), 0, files),
            (("logcat", "-d"), 0, logcat),
        ]
    )
    now = 1_000_000.0
    lines = _part(ANDROID, run, now=now).log("app", None, now - 40)
    assert [ln.rsplit(" ", 1)[-1] for ln in lines] == ["paused", "woke"]
    # one string after exec-out: the glob has to expand on the device, as the app's user
    cat = run.said("exec-out", "run-as")[0]
    assert cat[-1] == f"run-as {hl.ANDROID_PACKAGE} sh -c 'cat {hl.ANDROID_LOGS}/{hl.AGENT_LOG_GLOB} 2>/dev/null'"
    assert run.said("logcat", "-v", "year"), "logcat without the year has no stamp this reads"


def test_since_s_is_read_in_exactly_one_place(monkeypatch) -> None:
    """CIRISHarness#47 had not settled the clock of `since_s`; `since_epoch` is where that is decided."""
    run = Runner(
        [
            (("shell", "date"), 0, "2026-12-13 10:05:00\n"),
            (("run-as", "ciris_agent_"), 0, "2026-12-13 10:04:25.000 - x - INFO - kept"),
        ]
    )
    now = 1_000_000.0
    part = _part(ANDROID, run, now=now)
    assert part.log("app", None, now - 40) == ["2026-12-13 10:04:25.000 - x - INFO - kept"]
    # a later engine means "seconds ago": the one function changes and `log` follows
    monkeypatch.setattr(hl, "since_epoch", lambda ago: now - ago)
    assert part.log("app", None, 40) == ["2026-12-13 10:04:25.000 - x - INFO - kept"]
    assert part.log("app", None, 30) == []
    source = (ROOT / "tools" / "qa_runner" / "harness_lifecycle.py").read_text(encoding="utf-8")
    body = source.split("class AppLifecycle", 1)[1]
    assert body.count("since_s") == body.count("since_s: float") + body.count("since_epoch(since_s)") + body.count(
        "`since_s`"
    ), "`log` uses since_s somewhere other than through since_epoch"


def test_a_device_that_does_not_say_the_time_is_a_failure_not_an_empty_log() -> None:
    with pytest.raises(hl.LifecycleFailed, match="what time it is"):
        _part(ANDROID, Runner([(("shell", "date"), 0, "garbage")])).log("app", None, 0.0)


def test_ios_log_reads_the_apps_home_on_the_runner(tmp_path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "ciris_agent_20261213_100000.log").write_text(
        "2020-01-01 00:00:00.000 - x - INFO - long ago\n2999-01-01 00:00:00.000 - x - INFO - LIFECYCLE foreground\n",
        encoding="utf-8",
    )
    (logs / "incidents_latest.log").write_text("2999-01-01 00:00:00.000 - not an agent log\n", encoding="utf-8")
    part = _part(hl.PhoneLeg(platform="ios", device_id=IOS_UDID, home=str(tmp_path)))
    since = datetime(2500, 1, 1).timestamp()
    assert part.log("app", None, since) == ["2999-01-01 00:00:00.000 - x - INFO - LIFECYCLE foreground"]
    with pytest.raises(hl.LifecycleFailed, match="no CIRIS home"):
        _part(hl.PhoneLeg(platform="ios", device_id=IOS_UDID)).log("app", None, 0.0)


# ─── the session ──────────────────────────────────────────────────────────────


def test_the_session_is_signed_in_once_and_only_presented_after_that() -> None:
    http = Http({"/v1/auth/login": (200, json.dumps({"access_token": "tok-1"})), "/v1/auth/me": (200, "{}")})
    part = _part(ANDROID, http=http)
    assert part.session("app", Screen()) is True  # before the sleep
    assert part.session("app", Screen()) is True  # after the resume
    assert part.session("app", Screen()) is True
    assert part.sign_ins == 1
    logins = [c for c in http.calls if "/v1/auth/login" in c[0]]
    assert len(logins) == 1, "a sign-in after the resume would prove nothing about the session before it"
    assert [c[1] for c in http.calls if "/v1/auth/me" in c[0]] == ["tok-1"] * 3


def test_a_session_the_resume_lost_is_false_and_is_not_repaired_by_signing_in_again() -> None:
    http = Http({"/v1/auth/login": (200, json.dumps({"access_token": "tok-1"})), "/v1/auth/me": (200, "{}")})
    part = _part(ANDROID, http=http)
    assert part.session("app", Screen()) is True
    http.answers["/v1/auth/me"] = (401, "")  # what a second runtime with a fresh auth state answers
    assert part.session("app", Screen()) is False
    assert part.session("app", Screen()) is False
    assert part.sign_ins == 1


def test_an_app_back_on_login_has_no_session_whatever_the_api_says() -> None:
    http = Http({"/v1/auth/login": (200, json.dumps({"access_token": "t"})), "/v1/auth/me": (200, "{}")})
    part = _part(ANDROID, http=http)
    assert part.session("app", Screen("Login")) is False
    assert part.session("app", Screen("Setup")) is False
    assert part.session("app", Screen(dead=True)) is False
    assert part.session("app", Screen("Interact")) is True


@pytest.mark.parametrize("answer", [(401, ""), (200, "not json"), (200, "{}"), (200, '{"access_token": ""}'), (0, "")])
def test_a_sign_in_that_fails_is_no_session(answer: Tuple[int, str]) -> None:
    part = _part(ANDROID, http=Http({"/v1/auth/login": answer, "/v1/auth/me": (200, "{}")}))
    assert part.session("app", Screen()) is False


# ─── the probes ───────────────────────────────────────────────────────────────


def test_probe_answers_every_name_the_spec_may_ask_for() -> None:
    http = Http({":8080/v1/system/health": (200, "{}"), ":4243/v1/health": (200, "{}")})
    assert _part(ANDROID, http=http).probe("app", Screen()) == {"agent_api": True, "node_api": True, "app": True}
    assert set(_part(ANDROID).probe("app", None)) == set(hl.PROBES)
    down = _part(ANDROID, http=Http({":8080/v1/system/health": (200, "{}")})).probe("app", Screen(dead=True))
    assert down == {"agent_api": True, "node_api": False, "app": False}


# ─── registration ─────────────────────────────────────────────────────────────


def test_lifecycle_is_offered_only_to_an_engine_that_has_the_part() -> None:
    """harness_ports.register refuses a part it does not know: the pinned v0.7.2 would fail every leg."""
    v072 = {"name", "screen", "navigator", "failure", "node_reader", "still", "platform", "display_name", "record"}
    assert set(ha.host_parts(v072)) == {"screen", "navigator", "platform"}
    with_47 = ha.host_parts(v072 | {"lifecycle"})
    assert with_47["lifecycle"] is ha.app_lifecycle
    for name in ("background", "foreground", "process", "log", "session", "probe"):
        assert callable(getattr(ha.app_lifecycle, name)), f"CIRISHarness#47 names `{name}`"


def test_the_host_switches_the_sleep_on_before_it_starts_the_app() -> None:
    assert dict(ha.android_props({}, "qa"))[hl.ANDROID_SLEEP_PROP] == "true"
    assert ha.ios_launch_env({}, {})[f"SIMCTL_CHILD_{hl.IOS_SLEEP_ENV}"] == "true"


def test_the_switches_are_the_ones_the_app_reads() -> None:
    """The app side is its own change (feat/phone-sleeps-30s-after-background); once both are in one tree the
    names must be the same on both sides."""
    kt = ROOT / "apps" / "android" / "src" / "main" / "kotlin" / "ai" / "ciris" / "mobile" / "NodeLifecycle.kt"
    swift = ROOT / "apps" / "ios" / "iosApp" / "NodeLifecycle.swift"
    if not kt.exists() or not swift.exists():
        pytest.skip("the app change is not in this tree yet")
    assert f'"{hl.ANDROID_SLEEP_PROP}"' in kt.read_text(encoding="utf-8")
    assert f'"{hl.IOS_SLEEP_ENV}"' in swift.read_text(encoding="utf-8")


# ─── the run spec ─────────────────────────────────────────────────────────────

#: What ciris-server 0.6.11 wrote when the two verbs were called (recorded from the wheel).
NODE_SAID_BACKGROUND = (
    "ciris_server::node_lifecycle: LIFECYCLE background — every periodic loop is paused and none is mid-pass, "
    'the transport is told last was="foreground" waited_ms=0 transport_suspended=false transport="none_registered"'
)
NODE_SAID_FOREGROUND = (
    "ciris_server::node_lifecycle: LIFECYCLE foreground — every periodic loop resumes and runs its catch-up pass "
    'now was="background"'
)


def _cycle() -> dict:
    doc = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    assert doc["harness_run"] == 1 and doc["run"] == SPEC.stem
    (cycle,) = doc["cycles"]
    assert cycle["device"] in doc["devices"]
    return cycle  # type: ignore[no-any-return]


def test_the_cycle_is_the_shape_the_issue_gives() -> None:
    cycle = _cycle()
    assert set(cycle) == {"name", "kind", "device", "after", "hold_s", "resume_within_s", "expect"}
    assert cycle["kind"] == "background" and cycle["after"] == "end"
    assert set(cycle["expect"]) == {"background_line", "foreground_line", "absent", "same_process", "session", "probes"}
    assert cycle["expect"]["same_process"] is True and cycle["expect"]["session"] is True


def test_the_hold_outlasts_the_grace_and_the_sleep() -> None:
    # 30 s callback grace + the longer of the two sleep deadlines (iOS, 10 s)
    assert _cycle()["hold_s"] >= 30 + 10


def test_the_expected_lines_are_the_nodes_own_words() -> None:
    expect = _cycle()["expect"]
    assert re.search(expect["background_line"], NODE_SAID_BACKGROUND)
    assert re.search(expect["foreground_line"], NODE_SAID_FOREGROUND)
    assert not re.search(expect["background_line"], NODE_SAID_FOREGROUND)
    assert not re.search(expect["foreground_line"], NODE_SAID_BACKGROUND)


def test_every_absent_line_is_one_a_runtime_start_really_writes() -> None:
    """A regex nothing ever writes can never match: the check would pass on a cold boot."""
    sources = "\n".join(
        (ROOT / p).read_text(encoding="utf-8")
        for p in (
            "ciris_engine/logic/runtime/ciris_runtime.py",
            "apps/android/src/main/python/mobile_main.py",
            "apps/ios/Resources/app/ciris_ios/kmp_main.py",
        )
    )
    logged = [ln for ln in sources.splitlines() if re.search(r"\b\w*log\w*\.(info|warning|error)\(", ln)]
    absent = _cycle()["expect"]["absent"]
    assert len(absent) >= 2
    for pattern in absent:
        assert [ln for ln in logged if re.search(pattern, ln)], f"nothing logs {pattern!r}"
        assert not re.search(pattern, NODE_SAID_BACKGROUND) and not re.search(pattern, NODE_SAID_FOREGROUND)


def test_the_spec_asks_only_for_probes_the_host_answers() -> None:
    assert set(_cycle()["expect"]["probes"]) <= set(hl.PROBES)
