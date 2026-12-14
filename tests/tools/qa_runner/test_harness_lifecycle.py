"""The `lifecycle` and `facts` host parts for CIRISHarness v0.9.0 (cycles.py, facts.py): background, foreground,
process, log, session, probe; and the device's one fact. No device here: adb, simctl and HTTP are fakes, and what is
pinned is what each one is ASKED and how its answer is read.

The tests from "the engine's own judge" down run the part under the ENGINE's cycles.Runner, against a phone that
keeps its own clock. They need an engine that has cycles (v0.9.0): they are skipped under the pinned v0.7.2 and
where no engine is installed."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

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


class Clock:
    """The part's clock, moved by hand."""

    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class Showing:
    """A screen that shows the names it is given, one per look, and the last one from then on."""

    def __init__(self, *names: str) -> None:
        self.names = list(names)
        self.looks = 0

    def screen(self) -> str:
        name = self.names[min(self.looks, len(self.names) - 1)]
        self.looks += 1
        if name == "<no answer>":
            raise RuntimeError("no answer")
        return name


def _env(leg: hl.PhoneLeg) -> Dict[str, str]:
    env: Dict[str, str] = {}
    hl.export_leg(leg, env)
    return env


def _part(leg: hl.PhoneLeg, run: Optional[Runner] = None, http: Optional[Http] = None, now: float = 1_000_000.0):
    clock = Clock(now)  # it moves only when the part sleeps (waiting for the app to settle)
    return hl.AppLifecycle(run=run or Runner(), http=http or Http({}), environ=_env(leg), clock=clock, sleep=clock.sleep)


# ─── which phone ──────────────────────────────────────────────────────────────


def test_the_leg_round_trips_through_the_environment() -> None:
    assert hl.exported_leg(_env(ANDROID)) == ANDROID


def test_no_phone_leg_does_nothing_and_says_which_variable_is_missing() -> None:
    run = Runner()
    part = hl.AppLifecycle(run=run, http=Http({}), environ={})
    with pytest.raises(Exception, match=hl.LEG_ENV):
        part.background("app", None)
    with pytest.raises(Exception, match=hl.LEG_ENV):
        part.process("app", None)
    assert run.calls == []


def test_the_registered_part_has_its_methods_only_on_a_phone_leg() -> None:
    """The engine calls a cycle `unimplemented`, by name, when the part lacks a method it needs (cycles.Runner.run:
    `callable(getattr(part, m, None))`). That is the truth on a desktop leg; a method that raised would be `error`."""
    env: Dict[str, str] = {}
    registered = hl.PhoneLifecycle(hl.AppLifecycle(run=Runner(), http=Http({}), environ=env), environ=env)
    assert [m for m in hl.METHODS if callable(getattr(registered, m, None))] == []
    hl.export_leg(ANDROID, env)  # what AndroidHost.node does, later than registration
    assert [m for m in hl.METHODS if callable(getattr(registered, m, None))] == list(hl.METHODS)
    assert registered.background("app", None) is True
    assert not hasattr(registered, "restart")


@pytest.mark.parametrize("raw", ["not json", "[]", '{"platform": "linux", "device_id": "x"}', '{"platform": "ios"}'])
def test_a_leg_that_is_not_a_phone_is_refused(raw: str) -> None:
    with pytest.raises(hl.LifecycleFailed):
        hl.exported_leg({hl.LEG_ENV: raw})


# ─── background / foreground ──────────────────────────────────────────────────


def test_android_background_presses_home_on_this_device() -> None:
    run = Runner()
    assert _part(ANDROID, run).background("app", None) is True
    assert run.calls == [["/sdk/adb", "-s", "emulator-5554", "shell", "input", "keyevent", "KEYCODE_HOME"]]


LAUNCHER_RETURN = [
    "/sdk/adb", "-s", "emulator-5554", "shell", "am", "start",
    "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", "-f", "0x10200000",
    "-n", "ai.ciris.mobile.debug/ai.ciris.mobile.MainActivity",
]  # fmt: skip


def test_android_foreground_is_the_launchers_intent_and_never_a_stop() -> None:
    run = Runner()
    assert _part(ANDROID, run).foreground("app", None) is True
    assert run.calls == [LAUNCHER_RETURN]
    assert not run.said("force-stop") and not run.said("kill")


def test_the_return_is_what_a_person_sends_and_not_the_harness_start() -> None:
    """A return that repeats the harness's own start always matches the task and resumes it: that is what hid a
    second MainActivity stacked on the first, on a real phone, behind a green pid and a green node."""
    assert hl.ANDROID_RETURN != hl.ANDROID_START
    said = " ".join(hl.ANDROID_RETURN)
    assert "-a android.intent.action.MAIN" in said and "-c android.intent.category.LAUNCHER" in said
    assert "--es" not in hl.ANDROID_RETURN and "CIRIS_TEST_MODE" not in said, "an extra is the harness's, not a person's"
    # the launcher's flags: NEW_TASK | RESET_TASK_IF_NEEDED
    assert int(hl.ANDROID_RETURN[hl.ANDROID_RETURN.index("-f") + 1], 16) == 0x10000000 | 0x00200000
    # the start is still the plain one, in one place, and it is the START only
    assert "-a" not in hl.ANDROID_START and "-c" not in hl.ANDROID_START
    source = (ROOT / "tools" / "qa_runner" / "harness_adapters.py").read_text(encoding="utf-8")
    assert "self._adb(leg, list(lifecycle_part.ANDROID_START), 60)" in source
    assert source.count('"am", "start"') == 0, "a second, different start intent in the host"
    assert "ANDROID_RETURN" not in source
    part = (ROOT / "tools" / "qa_runner" / "harness_lifecycle.py").read_text(encoding="utf-8")
    assert part.count("list(ANDROID_RETURN)") == 1 and "list(ANDROID_START)" not in part


def test_foreground_answers_in_any_state_and_never_raises() -> None:
    """The engine calls it once after any `background` that did not answer false, on its error paths too."""
    # already in front: the same intent again, and Android only warns
    warned = Runner([(("am", "start"), 0, "Warning: Activity not started, its current task has been brought to the front")])
    assert _part(ANDROID, warned).foreground("app", None) is True
    # no phone leg at all, a leg that is not one, adb that cannot be run
    assert hl.AppLifecycle(run=Runner(), http=Http({}), environ={}).foreground("app", None) is False
    assert hl.AppLifecycle(run=Runner(), http=Http({}), environ={hl.LEG_ENV: "not json"}).foreground("app", None) is False

    def broken(argv: List[str], timeout_s: float) -> "subprocess.CompletedProcess[str]":
        raise RuntimeError("adb fell over")

    assert hl.AppLifecycle(run=broken, http=Http({}), environ=_env(ANDROID)).foreground("app", None) is False
    # and twice in a row is two launcher returns, nothing else
    run = Runner()
    part = _part(ANDROID, run)
    assert part.foreground("app", None) is True and part.foreground("app", None) is True
    assert run.calls == [LAUNCHER_RETURN] * 2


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
    # only what is new is asked of logcat (the engine reads twice a second), as ONE string for the device's shell
    (asked,) = run.said("logcat")
    assert asked[-2:] == ["shell", "logcat -d -v year -T '2026-12-13 10:04:18.000'"]


def test_logcat_that_refuses_the_time_is_asked_for_everything() -> None:
    line = "2026-12-13 10:04:50.000  1  1 I NodeLifecycle: woke"
    run = Runner(
        [
            (("shell", "date"), 0, "2026-12-13 10:05:00\n"),
            (("logcat", "-T"), 1, "Invalid filter expression"),
            (("logcat -d -v year",), 0, line),
        ]
    )
    now = 1_000_000.0
    assert _part(ANDROID, run, now=now).log("app", None, now - 40) == [line]
    assert [c[-1] for c in run.said("logcat")][-1] == "logcat -d -v year"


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


UP = {":8080/v1/system/health": (200, "{}"), ":4243/v1/health": (200, "{}")}


def test_probe_answers_every_name_the_spec_may_ask_for() -> None:
    answer = _part(ANDROID, http=Http(UP)).probe("app", Screen())
    assert answer == {"agent_api": True, "node_api": True, "app": True, "same_screen": False, "not_startup": False}
    assert set(_part(ANDROID).probe("app", None)) == set(hl.PROBES)
    down = _part(ANDROID, http=Http({":8080/v1/system/health": (200, "{}")})).probe("app", Screen(dead=True))
    assert (down["agent_api"], down["node_api"], down["app"]) == (True, False, False)


def _returned(screen: object, clock: Clock, before: object = None):
    """A part that was sent back while `before` showed, and has just been brought back."""
    part = hl.AppLifecycle(run=Runner(), http=Http(UP), environ=_env(ANDROID), clock=clock, sleep=clock.sleep)
    assert part.background("app", before if before is not None else Screen("Interact")) is True  # type: ignore[arg-type]
    clock.t += 50
    assert part.foreground("app", screen) is True  # type: ignore[arg-type]
    return part


def _poll(part, screen: object, clock: Clock, seconds: float, every: float = 0.5) -> List[Dict[str, bool]]:
    """What the engine does while it waits: one `probe` every `every` seconds."""
    answers = []
    for _ in range(int(seconds / every) + 1):
        answers.append(part.probe("app", screen))
        clock.t += every
    return answers


def test_a_clean_return_is_the_same_screen_and_not_startup_once_the_watch_is_over() -> None:
    clock, screen = Clock(), Showing("Interact")
    part = _returned(screen, clock)
    answers = _poll(part, screen, clock, hl.STARTUP_WATCH_S + 1)
    assert all(a["same_screen"] for a in answers)
    # not before the watch is over: the engine stops reading at the first all-true answer
    early = [a["not_startup"] for a in answers[: int(hl.STARTUP_WATCH_S / 0.5)]]
    assert early and not any(early)
    assert answers[-1] == {"agent_api": True, "node_api": True, "app": True, "same_screen": True, "not_startup": True}


@pytest.mark.parametrize("replay_looks", [1, 4, 20])
def test_a_startup_screen_after_the_return_is_never_forgotten(replay_looks: int) -> None:
    """The phone's case: `Startup` for a while, then the screen the person left. One look at the end sees only
    the second, and `same_screen` is true by then: only the watch knows the startup sequence ran again."""
    clock = Clock()
    screen = Showing(*["Startup"] * replay_looks, "Interact")
    part = _returned(screen, clock)
    answers = _poll(part, screen, clock, 30)
    assert not any(a["not_startup"] for a in answers)
    assert answers[-1]["same_screen"] is True and answers[-1]["app"] is True
    assert part.probe("app", Screen("Interact"))["not_startup"] is False, "seen once is seen for the whole cycle"


def test_a_startup_screen_that_comes_late_in_the_watch_is_seen() -> None:
    clock = Clock()
    screen = Showing(*["Interact"] * 20, "Startup", "Interact")  # 10 s in
    part = _returned(screen, clock)
    assert not any(a["not_startup"] for a in _poll(part, screen, clock, 30))


def test_another_screen_after_the_return_is_not_the_same_screen() -> None:
    clock, screen = Clock(), Showing("Login")
    part = _returned(screen, clock, before=Screen("Interact"))
    answers = _poll(part, screen, clock, hl.STARTUP_WATCH_S + 1)
    assert not any(a["same_screen"] for a in answers)
    assert answers[-1]["not_startup"] is True and answers[-1]["app"] is True, "only same_screen tells this one"


def test_the_screen_before_is_read_at_background_and_not_at_the_return() -> None:
    clock = Clock()
    before = Showing("Adapters")
    part = hl.AppLifecycle(run=Runner(), http=Http(UP), environ=_env(ANDROID), clock=clock, sleep=clock.sleep)
    part.background("app", before)
    looked = before.looks
    assert looked >= 1
    part.foreground("app", before)
    assert before.looks == looked, "the return itself does not look: what it showed before is what was recorded"
    assert part.probe("app", Screen("Adapters"))["same_screen"] is True
    assert part.probe("app", Screen("Interact"))["same_screen"] is False


# ── a settled app ──


class Timed:
    """A screen that shows `names[i]` from `times[i]` seconds on, by `clock`."""

    def __init__(self, clock: Clock, *steps: Tuple[float, str]) -> None:
        self.clock, self.t0, self.steps = clock, clock.t, steps
        self.looks: List[Tuple[float, str]] = []

    def screen(self) -> str:
        at = self.clock.t - self.t0
        name = [n for t, n in self.steps if t <= at][-1]
        self.looks.append((round(at, 2), name))
        return name


def _fresh(clock: Clock, run: Optional[Runner] = None):
    return hl.AppLifecycle(run=run or Runner(), http=Http(UP), environ=_env(ANDROID), clock=clock, sleep=clock.sleep)


def test_an_app_still_finishing_its_startup_is_not_sent_back_until_it_is_on_a_screen_it_stays_on() -> None:
    """The first real run (Android emulator, 2026-12-13): the first run's destination was reached on the node while
    the app still showed `Startup`; it reached `Interact` 3 s after it had been sent back, and a sound resume failed
    `same_screen` on `Startup` against `Interact`."""
    clock, run = Clock(), Runner()
    screen = Timed(clock, (0.0, "Startup"), (3.2, "Interact"))
    part = _fresh(clock, run)
    assert part.background("app", screen) is True
    sent_at = clock.t - screen.t0
    assert 3.2 + hl.SETTLE_HOLD_S <= sent_at <= 3.2 + hl.SETTLE_HOLD_S + 1.0, "sent back early, or long after it settled"
    assert run.said("KEYCODE_HOME")
    clock.t += 50
    part.foreground("app", screen)
    answers = _poll(part, screen, clock, hl.STARTUP_WATCH_S + 1)
    assert answers[-1]["same_screen"] is True and answers[-1]["not_startup"] is True


def test_the_wait_is_made_before_the_cycles_clock_when_the_engine_reads_the_session_first() -> None:
    """The engine reads `process` and `session` before it starts the hold's clock, and `background` after it."""
    clock = Clock()
    screen = Timed(clock, (0.0, "Startup"), (4.0, "Interact"))
    part = _fresh(clock)
    part.session("app", screen)
    waited = clock.t - screen.t0
    assert 4.0 + hl.SETTLE_HOLD_S <= waited <= 4.0 + hl.SETTLE_HOLD_S + 1.0
    before = clock.t
    part.background("app", screen)
    assert clock.t == before, "the app was settled already: `background` must not take time out of the hold"
    assert part.probe("app", screen)["same_screen"] is False  # no return yet
    part.foreground("app", screen)
    assert part.probe("app", screen)["same_screen"] is True


def test_process_settles_too_when_it_is_the_first_thing_asked() -> None:
    clock = Clock()
    screen = Timed(clock, (0.0, "Startup"), (1.0, "Interact"))
    run = Runner([(("pidof",), 0, "6381\n"), (("/stat",), 0, _stat(6381, 24262))])
    part = _fresh(clock, run)
    assert part.process("app", screen) == {"pid": 6381, "started": "24262"}
    assert clock.t - screen.t0 >= 1.0 + hl.SETTLE_HOLD_S


def test_a_screen_the_app_only_passes_through_is_not_taken_for_settled() -> None:
    clock = Clock()
    screen = Timed(clock, (0.0, "Startup"), (1.0, "Setup"), (2.0, "Startup"), (3.0, "Interact"))
    part = _fresh(clock)
    part.background("app", screen)
    assert clock.t - screen.t0 >= 3.0 + hl.SETTLE_HOLD_S
    part.foreground("app", screen)
    assert part.probe("app", screen)["same_screen"] is True


def test_an_app_that_never_settles_is_sent_back_as_it_is_and_the_note_says_so(capsys) -> None:
    clock, run = Clock(), Runner()
    part = _fresh(clock, run)
    start = clock.t
    assert part.background("app", Screen("Startup")) is True
    assert hl.SETTLE_WAIT_S <= clock.t - start <= hl.SETTLE_WAIT_S + 1.0
    assert run.said("KEYCODE_HOME")
    said = capsys.readouterr().err
    assert "did not stay on one screen in 30 s (it shows 'Startup')" in said
    assert "before the background the app shows 'Startup'" in said


def test_a_second_cycle_settles_for_itself() -> None:
    clock = Clock()
    part = _returned(Showing("Interact"), clock)
    screen = Timed(clock, (0.0, "Startup"), (2.0, "Interact"))
    part.background("app", screen)
    assert clock.t - screen.t0 >= 2.0 + hl.SETTLE_HOLD_S


def test_a_clock_that_stands_still_cannot_hold_the_part() -> None:
    part = hl.AppLifecycle(run=Runner(), http=Http(UP), environ=_env(ANDROID), clock=lambda: 5.0, sleep=lambda s: None)
    assert part.background("app", Screen("Interact")) is True


def test_nothing_is_waited_for_after_the_return() -> None:
    """After the return `process` and `session` are read again: a startup screen replaying then is the DEFECT, and
    waiting for it to pass would be waiting for the evidence to go away."""
    clock = Clock()
    part = _returned(Showing("Startup"), clock)
    at = clock.t
    part.session("app", Showing("Startup"))
    assert clock.t == at


def test_the_notes_name_both_screens_when_they_differ(capsys) -> None:
    clock, screen = Clock(), Showing("Login")
    part = _returned(screen, clock, before=Screen("Interact"))
    capsys.readouterr()
    _poll(part, screen, clock, 3)
    said = capsys.readouterr().err
    assert said.count("lifecycle:") == 1, "one note per change of screen, not one per look"
    assert "after the return the app shows 'Login' (before the background: 'Interact')" in said


def test_an_app_that_did_not_say_where_it_was_cannot_be_on_the_same_screen() -> None:
    clock = Clock()
    part = _returned(Screen("Interact"), clock, before=Screen(dead=True))
    clock.t += hl.STARTUP_WATCH_S + 1
    assert part.probe("app", Screen("Interact"))["same_screen"] is False


def test_an_app_that_does_not_answer_was_not_seen_to_be_free_of_the_startup_screen() -> None:
    clock, screen = Clock(), Showing("<no answer>")
    part = _returned(screen, clock)
    answers = _poll(part, screen, clock, hl.STARTUP_WATCH_S + 5)
    assert not any(a["not_startup"] or a["same_screen"] or a["app"] for a in answers)
    # two looks that answered are not enough either
    clock, screen = Clock(), Showing("Interact", "Interact", "<no answer>")
    part = _returned(screen, clock)
    assert hl.STARTUP_MIN_LOOKS == 3
    assert not any(a["not_startup"] for a in _poll(part, screen, clock, hl.STARTUP_WATCH_S + 5))


def test_the_watch_is_of_one_return_and_starts_again_with_the_next() -> None:
    clock = Clock()
    screen = Showing("Startup", "Interact")
    part = _returned(screen, clock)
    assert not any(a["not_startup"] for a in _poll(part, screen, clock, hl.STARTUP_WATCH_S + 1))
    # a second cycle on the same part: what the first one saw is not carried over, and neither is its watch
    clean = Showing("Interact")
    part.background("app", clean)
    assert part.probe("app", clean)["not_startup"] is False and part.probe("app", clean)["same_screen"] is False
    clock.t += 50
    part.foreground("app", clean)
    assert part.probe("app", clean)["not_startup"] is False, "the new watch has only begun"
    assert _poll(part, clean, clock, hl.STARTUP_WATCH_S + 1)[-1]["not_startup"] is True


def test_the_startup_screen_is_the_clients_own_name_for_it() -> None:
    """CIRISClient ComposedScreenReport: the first frame, and Setup holding on StartupScreen, are `Startup` on /screen."""
    assert hl.STARTUP_SCREEN == "Startup"


# ─── registration ─────────────────────────────────────────────────────────────


V072_HOST = frozenset(
    {"name", "screen", "navigator", "failure", "node_reader", "still", "platform", "display_name", "record"}
)


def test_lifecycle_and_facts_are_offered_only_to_an_engine_that_has_them(monkeypatch) -> None:
    """harness_ports.register refuses a part it does not know: the pinned v0.7.2 would fail every leg."""
    assert set(ha.host_parts(V072_HOST)) == {"screen", "navigator", "platform"}
    assert set(ha.host_parts(V072_HOST | {"lifecycle"})) == {"screen", "navigator", "platform", "lifecycle"}
    assert set(ha.host_parts(V072_HOST | {"facts"})) == {"screen", "navigator", "platform", "facts"}
    v090 = ha.host_parts(V072_HOST | {"quiet", "lifecycle", "facts"})
    assert v090["lifecycle"] is ha.app_lifecycle and v090["facts"] is ha.facts
    assert isinstance(ha.app_lifecycle, hl.PhoneLifecycle)
    env: Dict[str, str] = {}
    hl.export_leg(ANDROID, env)
    monkeypatch.setenv(hl.LEG_ENV, env[hl.LEG_ENV])
    for name in hl.METHODS:
        assert callable(getattr(ha.app_lifecycle, name)), f"the engine names `{name}`"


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


def test_the_cycle_is_the_shape_the_engine_reads() -> None:
    cycle = _cycle()
    assert set(cycle) == {"name", "kind", "device", "after", "hold_s", "resume_within_s", "expect"}
    assert cycle["kind"] == "background" and cycle["after"] == "end"
    assert set(cycle["expect"]) == {"background_line", "foreground_line", "absent", "same_process", "session", "probes"}
    assert cycle["expect"]["same_process"] is True and cycle["expect"]["session"] is True


#: Eric's phone, 2026-12-13: the node's LIFECYCLE background line 36.7 s after the background (30 s grace + 5.3 s
#: sleep, the whole 5 s deadline used); the foreground line 1 s after the return.
MEASURED_BACKGROUND_LINE_S = 36.7
MEASURED_FOREGROUND_LINE_S = 1.0


def test_the_resume_wait_is_longer_than_the_watch_for_the_startup_screen() -> None:
    """`not_startup` is not true before the watch is over: a wait no longer than the watch could never pass."""
    cycle = _cycle()
    assert {"same_screen", "not_startup"} <= set(cycle["expect"]["probes"])
    assert cycle["resume_within_s"] >= hl.STARTUP_WATCH_S + 5
    assert hl.STARTUP_WATCH_S >= 10 + 2, "the replay seen on a real phone lasted about 10 s"


def test_the_hold_outlasts_the_grace_and_the_sleep_with_room() -> None:
    cycle = _cycle()
    # 30 s callback grace + the longer of the two sleep deadlines (iOS, 10 s)
    assert cycle["hold_s"] >= 30 + 10
    assert cycle["hold_s"] - MEASURED_BACKGROUND_LINE_S >= 10, "under 10 s of margin on what a real phone took"
    assert cycle["resume_within_s"] >= 10 * MEASURED_FOREGROUND_LINE_S


def test_the_expected_lines_are_the_nodes_own_words() -> None:
    expect = _cycle()["expect"]
    assert re.search(expect["background_line"], NODE_SAID_BACKGROUND)
    assert re.search(expect["foreground_line"], NODE_SAID_FOREGROUND)
    assert not re.search(expect["background_line"], NODE_SAID_FOREGROUND)
    assert not re.search(expect["foreground_line"], NODE_SAID_BACKGROUND)


#: `absent` lines the CLIENT writes, as logcat shows them. They are not in this repository, so each is held here
#: as the line the pinned client logs (CIRISClient client/shared/.../viewmodels/StartupViewModel.kt, startCIRIS():
#: `PlatformLogger.w(TAG, "[STARTUP][0ms] === startCIRIS() CALLED ===")`, TAG "StartupViewModel").
CLIENT_SAID_STARTUP = "12-13 13:53:37.412 23927 23927 W StartupViewModel: [STARTUP][0ms] === startCIRIS() CALLED ==="
CLIENT_LINES = {r"startCIRIS\(\) CALLED": CLIENT_SAID_STARTUP}


def test_every_absent_line_is_one_a_start_really_writes() -> None:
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
    assert set(CLIENT_LINES) <= set(absent), "the second start of the SCREEN is not looked for"
    for pattern in absent:
        if pattern in CLIENT_LINES:
            assert re.search(pattern, CLIENT_LINES[pattern]), f"{pattern!r} does not match the client's own line"
        else:
            assert [ln for ln in logged if re.search(pattern, ln)], f"nothing logs {pattern!r}"
        assert not re.search(pattern, NODE_SAID_BACKGROUND) and not re.search(pattern, NODE_SAID_FOREGROUND)


def test_the_android_log_read_includes_the_apps_logcat_where_the_clients_line_is() -> None:
    """`startCIRIS() CALLED` is a logcat line of the app; it is never in the agent's log file."""
    now = datetime(2026, 12, 13, 13, 53, 40)
    line = f"2026-12-13 13:53:37.412 23927 23927 W StartupViewModel: [STARTUP][0ms] === startCIRIS() CALLED ==="
    run = Runner(
        [
            (("shell", "date"), 0, now.strftime("%Y-%m-%d %H:%M:%S") + "\n"),
            (("ciris_agent_",), 0, "2026-12-13 13:53:38.000 - ciris_node.ciris_server - INFO - " + NODE_SAID_FOREGROUND),
            (("logcat",), 0, "2026-12-13 13:50:00.000 23927 23927 W StartupViewModel: old\n" + line),
        ]
    )
    part = hl.AppLifecycle(run=run, http=Http({}), environ=_env(ANDROID), clock=lambda: 1_000_000.0)
    lines = part.log("app", None, 1_000_000.0 - 10)
    (pattern,) = CLIENT_LINES
    assert [ln for ln in lines if re.search(pattern, ln)] == [line]
    assert any("LIFECYCLE foreground" in ln for ln in lines) and not any(ln.endswith(": old") for ln in lines)
    assert run.said("logcat"), "logcat was not read"


def test_the_spec_asks_only_for_probes_the_host_answers() -> None:
    assert set(_cycle()["expect"]["probes"]) <= set(hl.PROBES)


# ─── the device's fact ────────────────────────────────────────────────────────


class StateScreen:
    def __init__(self, state: Optional[dict] = None, dead: bool = False) -> None:
        self._state, self.dead, self.reads = state or {}, dead, 0

    def state(self) -> dict:
        self.reads += 1
        if self.dead:
            raise ha.ScreenError("GET /state: no answer")
        return dict(self._state)


@pytest.mark.parametrize("value", [True, False, "true"])
def test_facts_is_what_the_app_says_of_its_own_device(value: object) -> None:
    drv = StateScreen({"screen": "Setup", "onDeviceModel": value, "clientMode": "AGENT"})
    assert ha.facts("app", drv) == {"device.on_device": value}
    assert drv.reads == 1


@pytest.mark.parametrize(
    "state", [{}, {"screen": "Setup"}, {"onDeviceModel": None}, {"onDeviceModel": 1}, {"onDeviceModel": ["yes"]}]
)
def test_an_app_that_does_not_say_offers_no_fact(state: dict) -> None:
    """A desktop, or a client from before the member existed: nothing is made up, and no other key is offered."""
    assert ha.facts("app", StateScreen(state)) == {}


def test_an_app_that_does_not_answer_state_offers_no_fact_and_does_not_raise() -> None:
    assert ha.facts("app", StateScreen(dead=True)) == {}


def test_facts_never_names_a_second_input() -> None:
    """The engine refuses a key the cards do not declare, by name, before any step: everything else the app's
    state holds stays out."""
    state = {"onDeviceModel": True, "screen": "Setup", "clientMode": "AGENT", "device.kind": "phone", "isFirstRun": True}
    assert set(ha.facts("app", StateScreen(state))) == {ha.ON_DEVICE_FACT}


# ─── the verdict ──────────────────────────────────────────────────────────────


def test_our_workflow_leaves_the_verdict_to_the_engine() -> None:
    """There is no verdict step of ours to read the leg's `cycles` row: the one job is the engine's reusable
    workflow, whose own verdict job merges the leg records. Nothing here may let a red verdict pass."""
    text = (ROOT / ".github" / "workflows" / "harness-five-platform.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert list(doc["jobs"]) == ["qa"]
    assert re.fullmatch(r"CIRISAI/CIRISHarness/\.github/workflows/harness\.yml@v[0-9.]+", doc["jobs"]["qa"]["uses"])
    assert "continue-on-error" not in text
    assert "if:" not in text, "a condition on the one job could skip the verdict with it"


#: A cycle's row as the engine writes it (cycles.Runner._row), failed the way a cold boot fails.
FAILED_ROW = {
    "name": "sleep_resume", "kind": "background", "device": "app", "after": "end", "step": 12, "status": "fail",
    "why": "restarted: pid 6381 → 7002 (started 24262 → 31877)", "hold_s": 50, "resume_within_s": 20,
    "held_s": 50.0, "background_line_s": 36.7, "foreground_line_s": None, "probes_s": 3.5,
    "process_before": {"pid": 6381, "started": "24262"}, "process_after": {"pid": 7002, "started": "31877"},
    "probes": ["agent_api", "node_api", "app"], "background_at": 1797188000.0, "foreground_at": 1797188050.0,
    "seconds": 73.5,
}


@pytest.mark.parametrize("status, verdict, exit_code", [("fail", "fail", 1), ("error", "error", 1), ("pass", "pass", 0)])
def test_a_failed_cycle_row_fails_the_verdict(tmp_path, status: str, verdict: str, exit_code: int) -> None:
    """The contract: a failed cycle does not change the first run's exit code; it reaches the verdict through the
    leg's `cycles` row. From the first run's record to the exit code of the engine's verdict job, with the first
    run itself GREEN."""
    cy = pytest.importorskip("ciris_harness.cycles")
    from ciris_harness import platform_leg as pl
    from ciris_harness import run_spec
    from ciris_harness import verdict as vd

    row = {**FAILED_ROW, "status": status, "why": "" if status == "pass" else FAILED_ROW["why"]}
    first_run = tmp_path / "first_run-android.json"
    first_run.write_text(json.dumps({"command": "run", "verdict": "pass", "ok": True, "cycles": [row]}))
    wanted = cy.from_spec(run_spec.validate(yaml.safe_load(SPEC.read_text(encoding="utf-8")), str(SPEC)), "app")
    cycles_row = cy.leg_row(first_run, wanted, "pass")
    assert cycles_row["name"] == "cycles" and cycles_row["verdict"] == verdict
    assert set(FAILED_ROW) <= set(cycles_row["cycles"][0]), "a row member the contract names is missing"

    # the leg's own verdict, by the engine's own rule, over a green first run and that row
    green_first_run = {"name": "first run new_id_with_agent", "verdict": "pass", "detail": "exit 0"}
    leg = SimpleNamespace(steps=[], mode=[green_first_run, cycles_row], current="")
    leg_verdict, why = pl.LegRun.verdict(leg)  # type: ignore[arg-type]
    assert leg_verdict == verdict
    if status != "pass":
        assert "restarted: pid 6381 → 7002" in (why or "")

    records = tmp_path / "records"
    records.mkdir()
    (records / "platform-android.json").write_text(
        json.dumps({"command": "platform", "verdict": leg_verdict, "ok": leg_verdict == "pass", "failure": why})
    )
    assert vd.merge(records)["verdict"] == verdict
    assert vd.main(["--merge", str(records), "--out", str(tmp_path / "run-record.json")]) == exit_code


def test_a_first_run_that_passed_and_left_no_row_is_not_a_pass(tmp_path) -> None:
    cy = pytest.importorskip("ciris_harness.cycles")
    from ciris_harness import run_spec

    first_run = tmp_path / "first_run-ios.json"
    first_run.write_text(json.dumps({"command": "run", "verdict": "pass", "ok": True}))
    wanted = cy.from_spec(run_spec.validate(yaml.safe_load(SPEC.read_text(encoding="utf-8")), str(SPEC)), "app")
    assert cy.leg_row(first_run, wanted, "pass")["verdict"] == "error"


# ─── the engine's own judge, over this part and this spec ─────────────────────

EPOCH = 1_797_188_000.0
BOOT_LINE = "ciris_engine.logic.runtime.ciris_runtime - INFO - [_initialize_infrastructure] File logging initialized successfully"
SECOND_RUNTIME_LINE = "ciris_engine.logic.runtime.ciris_runtime - INFO - Initializing CIRIS Runtime..."


def _stamp(epoch: float) -> str:
    at = datetime.fromtimestamp(epoch)
    return at.strftime("%Y-%m-%d %H:%M:%S.") + f"{at.microsecond // 1000:03d}"


class Phone:
    """An Android phone as adb and HTTP show it, with ITS OWN CLOCK (`skew_s` from the runner's), an app that puts
    its node to sleep `SLEEPS_AFTER_S` after it is backgrounded and wakes it `WAKES_AFTER_S` after it returns (the
    figures measured on a real phone), and the ways that can go wrong."""

    SLEEPS_AFTER_S, WAKES_AFTER_S, WHOLE_AFTER_S = 36.7, 1.0, 1.5

    def __init__(self, skew_s: float = 0.0, sleeps: bool = True, wakes: bool = True, cold_boots: bool = False,
                 second_runtime: bool = False, loses_session: bool = False, replays_startup_s: float = 0.0,
                 logs_startup: bool = False, lands_on: str = "Interact", settles_after_s: float = 0.0) -> None:
        self.t = 0.0  # the runner's clock: engine `now`, and `wall` is EPOCH + t
        self.skew_s = skew_s
        self.sleeps, self.wakes, self.cold_boots = sleeps, wakes, cold_boots
        self.second_runtime, self.loses_session = second_runtime, loses_session
        #: a second MainActivity stacked on the first: the startup screen for this long after the return, and the
        #: client's line in logcat; and the screen the app is on once it has settled
        self.replays_startup_s, self.logs_startup, self.lands_on = replays_startup_s, logs_startup, lands_on
        #: the app is still on its startup screen for this long after the cycle begins (the first run has only
        #: just ended on the node), and whatever shows when HOME is pressed is what was sent back
        self.settles_after_s = settles_after_s
        self.sent_back_showing = ""
        self.returned_with: List[str] = []
        self.pid, self.started = 6381, 24262
        self.back_at: Optional[float] = None
        self.front_at: Optional[float] = None
        self.adb_calls: List[str] = []
        #: (when on the runner's clock, where, text); stamped with the DEVICE's clock when read
        self.lines: List[Tuple[float, str, str]] = [(-10.0, "file", BOOT_LINE)]  # the boot, before the cycle

    # the clocks
    def now(self) -> float:
        return self.t

    def wall(self) -> float:
        return EPOCH + self.t

    def sleep(self, s: float) -> None:
        # no real sleep returns in no time: the engine's last nap before a deadline can be a rounding error long,
        # and a clock that did not move for it would never reach the deadline
        self.t += max(s, 0.001)

    def _device_epoch(self, t: float) -> float:
        return EPOCH + t + self.skew_s

    def _log(self, where: str) -> str:
        return "\n".join(f"{_stamp(self._device_epoch(t))} - {text}" for t, w, text in self.lines if w == where and t <= self.t)

    # adb
    def run(self, argv: List[str], timeout_s: float) -> "subprocess.CompletedProcess[str]":
        said = " ".join(argv)
        self.adb_calls.append(said)
        self.t += 0.02  # an adb round trip
        out = ""
        if "KEYCODE_HOME" in said:
            self.sent_back_showing = "Startup" if self.t < self.settles_after_s else "Interact"
            self.back_at = self.t
            if self.sleeps:
                self.lines.append((self.t + self.SLEEPS_AFTER_S, "file", "ciris_node.ciris_server - INFO - " + NODE_SAID_BACKGROUND))
        elif "am start" in said:
            self.returned_with.append(said)
            if self.front_at is None and self.back_at is not None:
                self.front_at = self.t
                if self.logs_startup:
                    self.lines.append((self.t + 0.3, "logcat", " 6381  6381 W StartupViewModel: [STARTUP][0ms] === startCIRIS() CALLED ==="))
                if self.cold_boots:
                    self.pid, self.started = 7002, 31877
                    self.lines.append((self.t + 0.8, "file", BOOT_LINE))
                elif self.sleeps and self.wakes:
                    self.lines.append((self.t + self.WAKES_AFTER_S, "file", "ciris_node.ciris_server - INFO - " + NODE_SAID_FOREGROUND))
                    self.lines.append((self.t + 0.1, "logcat", " 6381  6381 I NodeLifecycle: back in the foreground"))
                if self.second_runtime:
                    self.lines.append((self.t + 0.9, "logcat", " 6381  6400 I python.stdout: " + SECOND_RUNTIME_LINE))
        elif "pidof" in said:
            out = f"{self.pid}\n"
        elif "/stat" in said:
            out = _stat(self.pid, self.started)
        elif "shell date" in said:
            out = datetime.fromtimestamp(int(self._device_epoch(self.t))).strftime("%Y-%m-%d %H:%M:%S") + "\n"
        elif "ciris_agent_" in said:
            out = self._log("file")
        elif "logcat" in said:
            out = self._log("logcat")
        return subprocess.CompletedProcess(argv, 0, out, "")

    # HTTP
    def http(self, url: str, token: str = "", body: Optional[Dict[str, str]] = None, timeout: float = 5.0) -> Tuple[int, str]:
        back = self.front_at is not None
        whole = self.back_at is None or (back and self.t >= (self.front_at or 0) + self.WHOLE_AFTER_S)
        if "/v1/auth/login" in url:
            return 200, json.dumps({"access_token": f"session-of-pid-{self.pid}"})
        if "/v1/auth/me" in url:
            lost = back and (self.loses_session or self.cold_boots)
            return (401, "") if lost else (200, "{}")
        return (200, "{}") if whole else (0, "")


class PhoneScreen:
    """GET /screen on `phone`: where the person left it, the startup screen while a second screen replays it, and
    then where the app settles."""

    def __init__(self, phone: Phone) -> None:
        self.phone = phone

    def screen(self) -> str:
        p = self.phone
        if p.front_at is None:
            return "Startup" if p.t < p.settles_after_s else "Interact"
        return "Startup" if p.t < p.front_at + p.replays_startup_s else p.lands_on


def _judged(phone: Phone) -> dict:
    """One run of the spec's cycle by the ENGINE's cycles.Runner, over this host's part, on `phone`."""
    cy = pytest.importorskip("ciris_harness.cycles")
    from ciris_harness import run_spec

    spec = run_spec.validate(yaml.safe_load(SPEC.read_text(encoding="utf-8")), str(SPEC))
    env = _env(ANDROID)
    part = hl.PhoneLifecycle(
        hl.AppLifecycle(run=phone.run, http=phone.http, environ=env, clock=phone.wall, sleep=phone.sleep), environ=env
    )
    runner = cy.Runner(cy.from_spec(spec, "app"), {"app": PhoneScreen(phone)}, default="app", part=part,
                       sleep=phone.sleep, now=phone.now, wall=phone.wall)
    runner.after_step(SimpleNamespace(device="app", n=12))
    (row,) = runner.finish(True)
    return row  # type: ignore[no-any-return]


#: A phone 2.5 s behind the runner, one on time, and one 15 s ahead.
SKEWS = [-2.5, 0.0, 15.0]


@pytest.mark.parametrize("skew_s", SKEWS)
def test_a_phone_that_sleeps_and_resumes_passes_whatever_its_clock_says(skew_s: float) -> None:
    phone = Phone(skew_s=skew_s)
    row = _judged(phone)
    assert (row["status"], row["why"]) == ("pass", "")
    assert 36.5 <= row["background_line_s"] <= 38.0, "the node's line was dropped, or found early"
    assert 0.9 <= row["foreground_line_s"] <= 2.5
    # the probes are not all true before the watch for the startup screen is over, and are soon after it
    assert row["probes_s"] is not None and hl.STARTUP_WATCH_S <= row["probes_s"] <= hl.STARTUP_WATCH_S + 1.5
    assert row["process_before"] == row["process_after"] == {"pid": 6381, "started": "24262"}
    assert 50.0 <= row["held_s"] < 51.0
    # the app was never stopped: one HOME, one start, and nothing that ends a process
    assert sum("KEYCODE_HOME" in c for c in phone.adb_calls) == 1
    assert sum("am start" in c for c in phone.adb_calls) == 1
    assert not [c for c in phone.adb_calls if "force-stop" in c or " kill" in c]
    # and it came back as a person brings it back
    (returned,) = phone.returned_with
    assert "android.intent.category.LAUNCHER" in returned and "CIRIS_TEST_MODE" not in returned


@pytest.mark.parametrize("skew_s", SKEWS)
def test_the_boot_before_the_cycle_is_not_a_second_start(skew_s: float) -> None:
    """The boot line is 10 s older than the background call. A phone 15 s ahead stamps it AFTER the runner's
    `since_s`: compared clock to clock it would be a second start that never happened."""
    assert _judged(Phone(skew_s=skew_s))["status"] == "pass"


@pytest.mark.parametrize("skew_s", SKEWS)
def test_nobody_tells_the_node_to_sleep(skew_s: float) -> None:
    row = _judged(Phone(skew_s=skew_s, sleeps=False))
    assert row["status"] == "fail" and row["background_line_s"] is None
    assert "background_line /LIFECYCLE background/ was not seen" in row["why"]


@pytest.mark.parametrize("skew_s", SKEWS)
def test_nobody_wakes_the_node(skew_s: float) -> None:
    row = _judged(Phone(skew_s=skew_s, wakes=False))
    assert row["status"] == "fail" and row["foreground_line_s"] is None
    assert "foreground_line /LIFECYCLE foreground/ was not seen" in row["why"]
    assert "background_line" not in row["why"], "the sleep itself happened"


@pytest.mark.parametrize("skew_s", SKEWS)
def test_a_cold_boot_on_return_is_a_restart(skew_s: float) -> None:
    row = _judged(Phone(skew_s=skew_s, cold_boots=True))
    assert row["status"] == "fail"
    assert "restarted: pid 6381 → 7002" in row["why"]
    assert "absent[0] /File logging initialized successfully/ matched" in row["why"]
    assert "lifecycle.session answered false after the return" in row["why"]


@pytest.mark.parametrize("skew_s", SKEWS)
def test_a_second_runtime_in_the_same_process_is_caught_by_its_own_line(skew_s: float) -> None:
    row = _judged(Phone(skew_s=skew_s, second_runtime=True))
    assert row["status"] == "fail"
    assert row["process_before"] == row["process_after"], "the same process: only the log tells"
    assert "restarted" not in row["why"]
    assert "/Initializing CIRIS Runtime/ matched" in row["why"]


@pytest.mark.parametrize("settles_after_s", [3.2, 9.0])
def test_a_cycle_that_begins_while_the_app_finishes_its_startup_still_passes(settles_after_s: float) -> None:
    """Run 49177774545 (Android emulator): the app reached `Interact` 3 s after the cycle began. The part waits for
    it before the engine starts the hold's clock, so the hold and the node's line are where they always are."""
    phone = Phone(settles_after_s=settles_after_s)
    row = _judged(phone)
    assert (row["status"], row["why"]) == ("pass", "")
    assert phone.sent_back_showing == "Interact", "the app was sent back while it still showed its startup screen"
    assert phone.back_at is not None and phone.back_at >= settles_after_s + hl.SETTLE_HOLD_S
    assert 36.5 <= row["background_line_s"] <= 38.0 and 50.0 <= row["held_s"] < 51.0, "the wait came out of the hold"


@pytest.mark.parametrize("skew_s", SKEWS)
def test_a_second_screen_stacked_on_the_first_fails_though_everything_else_resumed(skew_s: float) -> None:
    """Eric's phone, 2026-12-13: same pid, node awake, no second runtime, session alive, and the person watched
    the startup sequence run again for about 10 s before the screen they had left came back."""
    row = _judged(Phone(skew_s=skew_s, replays_startup_s=10.0, logs_startup=True))
    assert row["status"] == "fail"
    assert row["process_before"] == row["process_after"] and "restarted" not in row["why"]
    assert row["foreground_line_s"] is not None and "foreground_line" not in row["why"]
    assert "session answered false" not in row["why"]
    assert "probe(s) ['not_startup'] were not true within 20 s of the return" in row["why"]
    assert '"same_screen": true' in row["why"], "the screen was the same again by the end: one late look sees nothing"
    assert "/startCIRIS\\(\\) CALLED/ matched" in row["why"]


def test_the_startup_screen_alone_fails_the_cycle_without_the_log_line() -> None:
    """iOS has no logcat: there the screen is the only witness."""
    row = _judged(Phone(replays_startup_s=3.0))
    assert row["status"] == "fail" and "startCIRIS" not in row["why"]
    assert "probe(s) ['not_startup'] were not true" in row["why"]


def test_the_clients_line_alone_fails_the_cycle_without_a_look_at_the_startup_screen() -> None:
    """A replay shorter than the gap between two looks: the line is the witness that needs no look."""
    row = _judged(Phone(logs_startup=True))
    assert row["status"] == "fail" and "probe(s)" not in row["why"]
    assert "/startCIRIS\\(\\) CALLED/ matched" in row["why"]


def test_a_return_to_another_screen_fails_the_cycle() -> None:
    row = _judged(Phone(lands_on="Adapters"))
    assert row["status"] == "fail"
    assert "probe(s) ['same_screen'] were not true within 20 s of the return" in row["why"]
    assert "startCIRIS" not in row["why"] and "restarted" not in row["why"]


def test_a_session_the_resume_lost_fails_the_cycle() -> None:
    row = _judged(Phone(loses_session=True))
    assert row["status"] == "fail"
    assert row["why"] == (
        "the host's lifecycle.session answered false after the return: the session the first run made no longer works"
    )


def test_a_desktop_leg_is_unimplemented_by_name_not_an_error() -> None:
    cy = pytest.importorskip("ciris_harness.cycles")
    from ciris_harness import run_spec

    spec = run_spec.validate(yaml.safe_load(SPEC.read_text(encoding="utf-8")), str(SPEC))
    run = Runner()
    part = hl.PhoneLifecycle(hl.AppLifecycle(run=run, http=Http({}), environ={}), environ={})
    runner = cy.Runner(cy.from_spec(spec, "app"), {"app": Screen()}, default="app", part=part, sleep=lambda s: None)
    runner.after_step(SimpleNamespace(device="app", n=3))
    (row,) = runner.finish(True)
    assert row["status"] == "unimplemented" and "`lifecycle` part has no" in row["why"]
    assert run.calls == [], "nothing was sent to a device that is not there"


def test_the_engine_takes_this_spec_on_the_phone_legs() -> None:
    pytest.importorskip("ciris_harness.cycles")
    from ciris_harness import resolve, run_spec

    spec = run_spec.validate(yaml.safe_load(SPEC.read_text(encoding="utf-8")), str(SPEC))
    plan = resolve.cycle_checks({"mode": "run"}, spec, ["android", "ios"], spec["duration_minutes"], None)
    assert plan is not None
    assert plan["legs"] == {
        "android": {"device": "app", "cycles": ["sleep_resume"], "waits_s": 70.0},
        "ios": {"device": "app", "cycles": ["sleep_resume"], "waits_s": 70.0},
    }
    with pytest.raises(resolve.ResolveFailure, match="mode run"):
        resolve.cycle_checks({"mode": "suite"}, spec, ["android"], 20, None)


def test_the_engine_registers_both_parts_and_reads_the_fact() -> None:
    pytest.importorskip("ciris_harness.cycles")
    fx = pytest.importorskip("ciris_harness.facts")
    from ciris_harness import harness_ports as ports

    try:
        host = ha.register_host()
        assert host.lifecycle is ha.app_lifecycle and host.facts is ha.facts
        said = fx.read("app", StateScreen({"onDeviceModel": True}))
        assert said == {"status": fx.READ, "said": {"device.on_device": True}, "why": ""}
        assert fx.undeclared(said["said"], ["device.on_device", "you.age"]) == ""
        assert fx.read("app", StateScreen({"screen": "Setup"}))["said"] == {}
        # weakest first: default, fact, observed, spec, asked
        answers, sources = fx.layer(fact=said["said"], asked={"device.on_device": False})
        assert (answers, sources) == ({"device.on_device": False}, {"device.on_device": "asked"})
    finally:
        ports.reset()
