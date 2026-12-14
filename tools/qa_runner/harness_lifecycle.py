"""CIRISAgent's `lifecycle` host part for CIRISHarness cycles (CIRISHarness#47, the v0.9.0 contract: the engine's
cycles.py): background the phone app, bring it back, and give the engine what it needs to judge that the app RESUMED
and did not restart.

The product behaviour under test (branch feat/phone-sleeps-30s-after-background): 30 s after the app goes to the
background the node is put to sleep, and on return it is woken, in the same process and the same Python runtime.

The engine owns the judgement and the run spec owns the product's words (tools/qa_runner/harness_runs/
five_platform_sleep_resume.yaml: the node's two LIFECYCLE lines, the once-per-boot line that must not reappear, the
probe names). This module is only the six reads and actions the engine names, each `(device, screen[, since_s])`.
The engine always calls `background` and `foreground`; each of the other four only when the spec's `expect` needs
it. `foreground` is called once after any `background` that did not answer false, on error paths too, so it
answers in any state and never raises:

  background  send the app to the background, WITHOUT stopping it
              android: KEYCODE_HOME                 ios: launch Settings over it (simctl has no "home")
  foreground  bring the SAME app instance back, never a fresh start, THE WAY A PERSON DOES
              android: the launcher's intent, NOT the harness's own start (ANDROID_RETURN; no force-stop)
              ios: `simctl launch` (no terminate)
  process     {"pid", "started"}: the app process's identity
              android: pidof + /proc/<pid>/stat field 22     ios: launchd's pid + the runner's `ps -o lstart=`
  log         the agent's log lines (the node's tracing lands in them as ciris_node.* records) since a time;
              android adds logcat (the Kotlin shell, the substrate's stdout)
  session     a session made BEFORE the sleep still works, with no new sign-in: the first call signs in with the
              first run's credentials and keeps the token; every later call only presents that token
              (GET /v1/auth/me), and the app itself must not have fallen back to Login or Setup
  probe       {"agent_api", "node_api", "app"}: :8080/v1/system/health, :4243/v1/health, the automation server
              {"same_screen", "not_startup"}: what the PERSON sees after the return (see "A RESUME THE PERSON SEES")

A RESUME THE PERSON SEES. On a real phone (2026-12-13) the app "restarted instead of resuming" while every other
answer here said it had resumed: the same pid, the node awake in 7 ms, no second runtime, the session alive. The
launcher's intent had not matched the task adb started, MainActivity had the default launch mode, and a SECOND
MainActivity was put on top of the first; it ran the client's startup sequence again and sat about 10 s on
"LOADING SERVICES 0 / 22" (fixed by launchMode singleTop, CIRISAgent#1456). Three things here exist for that:
  - `foreground` returns with the launcher's intent. A return that repeats the harness's own start always matches
    the task and resumes it cleanly, which is exactly what hid the defect;
  - `same_screen`: the screen `background` saw just before it sent the app back is the screen the app shows now;
  - `not_startup`: from `foreground` on, for STARTUP_WATCH_S, the app never showed the `Startup` screen. The engine
    reads `probe` every half second until every probe is true, so each read is one look at the screen, and
    `not_startup` is false until the watch is over: a replay that had finished by a single late look is still
    seen. Once `Startup` is seen the answer stays false.
The run spec adds the client's own line (`startCIRIS() CALLED`, logcat) to `absent`, a witness that does not depend
on how often the screen was read.

A SETTLED APP. The engine starts a cycle with `after: end` when the first run's destination is reached, and that is
judged on the NODE: on the first real run (Android emulator, 2026-12-13) the app was still on its `Startup` screen,
finishing the sequence that follows setup, and reached `Interact` three seconds after it had been sent to the
background. `same_screen` then compared `Startup` with `Interact` and failed a resume that was sound. So before
the app is sent back the part waits for it to be on a screen it stays on (`_settle`: not a screen the app passes
through by itself, and the same for SETTLE_HOLD_S). The engine reads `process` and `session` before it starts the
cycle's clock, so the wait is made in whichever of them comes first and costs the hold nothing; `background` makes
it itself only when neither was asked. What the app showed, and when, is written to stderr (`lifecycle: ...`): a
probe can only answer true or false, and a false `same_screen` with nothing saying which two screens is no evidence.

WHICH DEVICE. A cycle runs inside the leg's first run, which is a CHILD of the process that brought the phone up,
and the part is given a device name and a Screen, not the leg. The PlatformHost (harness_adapters.AndroidHost /
IOSHost, at `node`) exports the phone as HARNESS_LIFECYCLE_LEG in its environment, which the first run inherits (as
HARNESS_CARD_MODE already is). What is registered is `PhoneLifecycle`: it has the six methods only while a phone
leg is exported, so on a desktop leg the engine finds a part with none of them and the cycle is `unimplemented`,
by name, and not an `error` from a method that raised.

`since_s` is a WALL-CLOCK EPOCH FLOAT: `time.time()` on the RUNNER, read just before the engine called `background`
or `foreground` (it passes only those two values). `since_epoch()` is the one place that reads it. A phone's clock
is not the runner's, so `log` never compares the two directly: see AppLifecycle.log.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Mapping, MutableMapping, Optional, Protocol, Tuple, TypedDict

AGENT_URL = "http://127.0.0.1:8080"
NODE_URL = "http://127.0.0.1:4243"
ANDROID_PACKAGE = "ai.ciris.mobile.debug"
ANDROID_ACTIVITY = "ai.ciris.mobile.MainActivity"
ANDROID_LOGS = "files/ciris/logs"
#: How the harness STARTS the app (harness_adapters.AndroidHost.node): a plain intent to the component, with the
#: test-mode extra. Never how it is brought back: see ANDROID_RETURN.
ANDROID_START = ["shell", "am", "start", "-n", f"{ANDROID_PACKAGE}/{ANDROID_ACTIVITY}", "--es", "CIRIS_TEST_MODE", "true"]
#: How the app is BROUGHT BACK: what a tap on its icon sends (action MAIN, category LAUNCHER, the launcher's flags
#: NEW_TASK | RESET_TASK_IF_NEEDED). It is deliberately NOT ANDROID_START. Android brings a task forward untouched
#: only for an intent equal to the one that made it (extras do not count), so a return that repeats the harness's
#: own start resumes cleanly on any build. A person's return does not equal it, and on a build whose MainActivity
#: stacks a second copy for an unequal intent the person sees the startup sequence again. Returning as the person
#: does is what lets `same_screen`, `not_startup` and the spec's `absent` line see that.
ANDROID_RETURN = [
    "shell", "am", "start",
    "-a", "android.intent.action.MAIN",
    "-c", "android.intent.category.LAUNCHER",
    "-f", "0x10200000",
    "-n", f"{ANDROID_PACKAGE}/{ANDROID_ACTIVITY}",
]  # fmt: skip
IOS_BUNDLE = "ai.ciris.mobile"
#: An app every simulator has; launching it puts ours in the background.
IOS_OTHER_APP = "com.apple.Preferences"
AGENT_LOG_GLOB = "ciris_agent_*.log"

#: What the PlatformHost exports for this part (and for the engine's child processes).
LEG_ENV = "HARNESS_LIFECYCLE_LEG"
#: The switches that turn the sleep ON in a test-mode build (a QA build does not sleep without them):
#: NodeLifecycle.kt PROP_SLEEP_IN_BACKGROUND, NodeLifecycle.swift CIRIS_SLEEP_IN_BACKGROUND.
ANDROID_SLEEP_PROP = "debug.ciris.sleep_in_background"
IOS_SLEEP_ENV = "CIRIS_SLEEP_IN_BACKGROUND"

PROBES = ("agent_api", "node_api", "app", "same_screen", "not_startup")
#: The client's name for the screen its startup sequence shows (GET /screen; CIRISClient ComposedScreenReport).
STARTUP_SCREEN = "Startup"
#: How long after `foreground` the screen is watched for STARTUP_SCREEN before `not_startup` may be true. The replay
#: seen on a real phone lasted about 10 s and began with the return. The spec's `resume_within_s` must be longer
#: than this (a test holds the two together), or the probe could never be true.
STARTUP_WATCH_S = 12.0
#: The fewest looks at the screen, inside the watch, for `not_startup` to be true: an app that did not answer was
#: not seen to be free of the startup screen.
STARTUP_MIN_LOOKS = 3
#: Screens the app passes through by itself. The screen "before" is not taken while one of them shows.
TRANSIENT_SCREENS = frozenset({STARTUP_SCREEN})
#: Before the app is sent back: how long it is given to be on a screen it stays on, how long that screen must hold,
#: and how often it is looked at.
SETTLE_WAIT_S = 30.0
SETTLE_HOLD_S = 2.0
SETTLE_POLL_S = 0.5
#: The engine's names for the part's methods (cycles.METHODS).
METHODS = ("background", "foreground", "process", "log", "session", "probe")
#: Seconds a device's log cut-off is moved EARLIER, so a line is kept and not lost. The cut-off is already free of
#: clock skew (AppLifecycle.log); this covers what is left: the device's `date` reads whole seconds, and its answer
#: is a few tens of milliseconds old when it arrives.
DEVICE_CUTOFF_SLACK_S = 2.0
#: Screens that mean the app holds no session.
SIGNED_OUT_SCREENS = frozenset({"Login", "Setup"})
#: The engine's first-run texts when it cannot be asked (ciris_harness.first_run.DEFAULT_TEXTS).
FIRST_RUN_USERNAME, FIRST_RUN_PASSWORD = "qaadmin", "QaAdmin!2345"

_LINE_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[.,](\d{1,6}))?")


class LifecycleFailed(RuntimeError):
    """A read or an action could not be done; the message is the record's."""


def _unimplemented(why: str) -> Exception:
    """The engine's StepUnimplemented when it is installed (the cycle is `unimplemented`, by name)."""
    try:
        from ciris_harness.platform_leg import StepUnimplemented  # noqa: PLC0415
    except ImportError:
        return LifecycleFailed(f"unimplemented: {why}")
    return StepUnimplemented(why)


class ProcessIdentity(TypedDict):
    pid: int
    started: str


class ScreenLike(Protocol):
    """As much of the engine's Screen as this part reads."""

    def screen(self) -> str: ...


Run = Callable[[List[str], float], "subprocess.CompletedProcess[str]"]


def _run(argv: List[str], timeout_s: float) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, errors="replace")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout_s:.0f}s")
    except OSError as e:
        return subprocess.CompletedProcess(argv, 127, "", f"{type(e).__name__}: {e}")


def _said(r: "subprocess.CompletedProcess[str]") -> str:
    return f"exit {r.returncode}: {(r.stderr or r.stdout or '').strip()[-300:]}"


# ─── which phone ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PhoneLeg:
    """The phone a PlatformHost brought up: enough to reach it again from any process of the run."""

    platform: str  # android | ios
    device_id: str  # the adb serial | the simulator's udid
    adb: str = ""  # android: the adb to use
    home: str = ""  # ios: the app's CIRIS home, a directory on the runner


def export_leg(leg: PhoneLeg, environ: MutableMapping[str, str] = os.environ) -> None:
    environ[LEG_ENV] = json.dumps(asdict(leg))


def exported_leg(environ: Mapping[str, str] = os.environ) -> PhoneLeg:
    raw = environ.get(LEG_ENV, "").strip()
    if not raw:
        raise _unimplemented(
            f"a cycle backgrounds a phone app, and no phone leg was brought up here ({LEG_ENV} is unset: "
            "a desktop leg, or the host's `node` step did not run)"
        )
    try:
        doc = json.loads(raw)
        leg = PhoneLeg(
            platform=str(doc["platform"]),
            device_id=str(doc["device_id"]),
            adb=str(doc.get("adb", "")),
            home=str(doc.get("home", "")),
        )
    except (ValueError, KeyError, TypeError):
        raise LifecycleFailed(f"{LEG_ENV} is not a phone leg: {raw[:200]!r}") from None
    if leg.platform not in ("android", "ios") or not leg.device_id:
        raise LifecycleFailed(f"{LEG_ENV} names no android or ios device: {raw[:200]!r}")
    return leg


# ─── time ─────────────────────────────────────────────────────────────────────


def since_epoch(since_s: float) -> float:
    """THE ONE PLACE that reads the engine's `since_s`: wall-clock seconds since the epoch, `time.time()` on the
    runner, read just before the engine called `background` or `foreground` (CIRISHarness v0.9.0, cycles.py).
    `log` reads `since_s` through this function and nowhere else."""
    return float(since_s)


def lines_since(lines: List[str], cutoff: datetime) -> List[str]:
    """The lines stamped at or after `cutoff` (the log's own naive local time). A line with no stamp of its own
    (a traceback, a wrapped message) goes with the stamped line before it."""
    kept: List[str] = []
    keeping = False
    for line in lines:
        m = _LINE_TIME.match(line)
        if m:
            stamp = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            if m.group(2):
                stamp += timedelta(microseconds=int(m.group(2).ljust(6, "0")))
            keeping = stamp >= cutoff
        if keeping:
            kept.append(line)
    return kept


def _http(url: str, token: str = "", body: Optional[Mapping[str, str]] = None, timeout: float = 5.0) -> Tuple[int, str]:
    """(status, text); status 0 when nothing answered."""
    data = json.dumps(dict(body)).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(r.status), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return int(e.code), ""
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, ""


Http = Callable[..., Tuple[int, str]]


def _first_run_credentials() -> Tuple[str, str]:
    try:
        from ciris_harness.first_run import DEFAULT_TEXTS  # noqa: PLC0415

        return str(DEFAULT_TEXTS["username"]), str(DEFAULT_TEXTS["password"])
    except (ImportError, KeyError):
        return FIRST_RUN_USERNAME, FIRST_RUN_PASSWORD


def _note(text: str) -> None:
    """One line for the run's log. A probe answers only true or false; this is where the screens are named."""
    print(f"lifecycle: {text}", file=sys.stderr, flush=True)


def _screen_name(screen: Optional[ScreenLike]) -> str:
    """The screen the app says it shows; "" when there is no screen to ask or it did not answer."""
    if screen is None:
        return ""
    try:
        return str(screen.screen() or "")
    except Exception:  # noqa: BLE001 - no answer is the answer
        return ""


# ─── the part ─────────────────────────────────────────────────────────────────


class AppLifecycle:
    """The `lifecycle` part (CIRISHarness#47), registered by harness_adapters.register_host when the engine has it."""

    def __init__(
        self,
        run: Run = _run,
        http: Http = _http,
        environ: Mapping[str, str] = os.environ,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._run = run
        self._http = http
        self._environ = environ
        self._clock = clock
        self._sleep = sleep
        #: the session made before the sleep (the first `session` call); never replaced
        self._token: Optional[str] = None
        self.sign_ins = 0
        #: the screen the app showed just before `background` sent it back; None when it did not say
        self._screen_before: Optional[str] = None
        #: the part's clock when `foreground` was called; None until it is (nothing has returned yet)
        self._returned_at: Optional[float] = None
        #: looks at the screen since `foreground` that got an answer, and whether any of them was STARTUP_SCREEN
        self._looks = 0
        self._startup_seen = False
        #: the app was seen to stay on one screen, and has not been sent back since
        self._settled = False
        #: the last screen a `probe` after the return was told, for the note when it changes
        self._last_shown: Optional[str] = None

    # ── helpers ──

    def _leg(self) -> PhoneLeg:
        return exported_leg(self._environ)

    def _adb(self, leg: PhoneLeg, args: List[str], timeout_s: float = 30) -> "subprocess.CompletedProcess[str]":
        return self._run([leg.adb or "adb", "-s", leg.device_id, *args], timeout_s)

    def _simctl(self, args: List[str], timeout_s: float = 60) -> "subprocess.CompletedProcess[str]":
        return self._run(["xcrun", "simctl", *args], timeout_s)

    def _settle(self, screen: Optional[ScreenLike]) -> None:
        """Wait, for at most SETTLE_WAIT_S, until the app is on a screen it stays on (module docstring, "A SETTLED
        APP"). Nothing is waited for after a return, or twice before one background. An app that never settles is
        sent back as it is, and the note says so: the cycle is then judged on what it showed."""
        if screen is None or self._settled or self._returned_at is not None:
            return
        started = self._clock()
        held_since, last = started, ""
        for _ in range(int(SETTLE_WAIT_S / SETTLE_POLL_S) + 2):  # a clock that stands still cannot hold this loop
            name = _screen_name(screen)
            now = self._clock()
            if name != last:
                held_since, last = now, name
            if name and name not in TRANSIENT_SCREENS and now - held_since >= SETTLE_HOLD_S:
                self._settled = True
                _note(f"the app is on {name!r} and stays there ({now - started:.1f} s after it was first looked at)")
                return
            if now - started >= SETTLE_WAIT_S:
                break
            self._sleep(SETTLE_POLL_S)
        _note(f"the app did not stay on one screen in {SETTLE_WAIT_S:g} s (it shows {last or 'nothing'!r}); it is sent back as it is")

    # ── background / foreground ──

    def background(self, device: str, screen: Optional[ScreenLike]) -> bool:
        leg = self._leg()
        # nothing has returned yet; and what the person was looking at, read before the app is sent back, once
        # the app is on a screen it stays on (already waited for in `process` or `session` when the spec asks them)
        self._returned_at, self._looks, self._startup_seen, self._last_shown = None, 0, False, None
        self._settle(screen)
        self._screen_before = _screen_name(screen) or None
        self._settled = False  # the next background settles for itself
        _note(f"before the background the app shows {self._screen_before or 'nothing'!r}")
        if leg.platform == "android":
            return self._adb(leg, ["shell", "input", "keyevent", "KEYCODE_HOME"]).returncode == 0
        return self._simctl(["launch", leg.device_id, IOS_OTHER_APP]).returncode == 0

    def foreground(self, device: str, screen: Optional[ScreenLike]) -> bool:
        """The running instance back in front. Nothing here stops the app first: a stop would make every return a
        restart, which is the defect the cycle exists to catch.

        On Android the return is the LAUNCHER's intent (ANDROID_RETURN), as a person's tap on the icon is, and not
        the intent the harness started the app with: see ANDROID_RETURN for what a repeat of the start hides.

        The engine calls this once after any `background` that did not answer false, on its error paths too, so it
        answers in ANY state and never raises: an app already in front stays there, an app that died is started,
        and a device that cannot be reached is `False`. The watch for the startup screen begins here."""
        try:
            self._returned_at, self._looks, self._startup_seen = self._clock(), 0, False
            leg = self._leg()
            if leg.platform == "android":
                r = self._adb(leg, list(ANDROID_RETURN), 60)
                return r.returncode == 0 and "Error" not in r.stdout
            return self._simctl(["launch", leg.device_id, IOS_BUNDLE]).returncode == 0
        except Exception:  # noqa: BLE001 - the way back never adds a failure of its own
            return False

    # ── the process's identity ──

    def process(self, device: str, screen: Optional[ScreenLike]) -> ProcessIdentity:
        leg = self._leg()
        self._settle(screen)  # before the cycle's clock starts; nothing after a return
        if leg.platform == "android":
            pid_text = self._adb(leg, ["shell", "pidof", ANDROID_PACKAGE]).stdout.strip()
            if not pid_text.isdigit():
                raise LifecycleFailed(f"{ANDROID_PACKAGE} is not running (pidof said {pid_text!r})")
            stat = self._adb(leg, ["exec-out", "run-as", ANDROID_PACKAGE, "cat", f"/proc/{pid_text}/stat"])
            # after "pid (comm) ": state is field 3, so the start time (field 22) is the 20th word
            words = stat.stdout.rsplit(")", 1)[-1].split()
            if stat.returncode != 0 or len(words) < 20 or not words[19].isdigit():
                raise LifecycleFailed(f"no start time for pid {pid_text} (/proc/{pid_text}/stat: {_said(stat)})")
            return {"pid": int(pid_text), "started": words[19]}
        listing = self._simctl(["spawn", leg.device_id, "launchctl", "list"], 30)
        rows = [ln.split() for ln in listing.stdout.splitlines() if f"UIKitApplication:{IOS_BUNDLE}[" in ln]
        if listing.returncode != 0 or not rows or not rows[0][0].isdigit():
            raise LifecycleFailed(f"{IOS_BUNDLE} is not running on {leg.device_id} (launchctl: {_said(listing)})")
        pid = int(rows[0][0])
        # a simulator's processes are the runner's own: the runner's ps knows when this one started
        ps = self._run(["ps", "-p", str(pid), "-o", "lstart="], 15)
        started = ps.stdout.strip()
        if ps.returncode != 0 or not started:
            raise LifecycleFailed(f"no start time for pid {pid} (ps: {_said(ps)})")
        return {"pid": pid, "started": started}

    # ── the log ──

    def log(self, device: str, screen: Optional[ScreenLike], since_s: float) -> List[str]:
        """The agent's (and its node's) log lines since `since_s` (the runner's wall clock).

        CLOCK SKEW. A phone's clock is not the runner's, and a line stamped by a phone two seconds behind would be
        dropped if its stamp were compared with `since_s`. So on Android the two clocks are never compared: the
        runner says how long ago `since_s` was (its own clock, both ends), the device says what time it is now, and
        the cut-off is the device's now minus that long, on the device's clock and in its time zone, which is what
        the lines are stamped with. Skew cancels whatever its size. DEVICE_CUTOFF_SLACK_S earlier covers the rest.
        An iOS simulator's processes are the runner's own: one clock, so the stamp is compared as it is."""
        leg = self._leg()
        since = since_epoch(since_s)
        if leg.platform == "ios":
            if not leg.home:
                raise LifecycleFailed("the iOS leg exported no CIRIS home, so its logs cannot be read")
            lines: List[str] = []
            for path in sorted((Path(leg.home) / "logs").glob(AGENT_LOG_GLOB)):
                try:
                    lines += path.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
            return lines_since(lines, datetime.fromtimestamp(since))
        now = self._adb(leg, ["shell", "date '+%Y-%m-%d %H:%M:%S'"], 15)
        try:
            device_now = datetime.strptime(now.stdout.strip(), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise LifecycleFailed(f"the device did not say what time it is ({_said(now)})") from None
        ago = self._clock() - since  # read after the device answered: its answer is older, so the cut-off is earlier
        cutoff = device_now - timedelta(seconds=ago) - timedelta(seconds=DEVICE_CUTOFF_SLACK_S)
        # one string to adb: the device's shell parses it, and the glob must expand as the app's user (run-as)
        files = self._adb(
            leg, ["exec-out", f"run-as {ANDROID_PACKAGE} sh -c 'cat {ANDROID_LOGS}/{AGENT_LOG_GLOB} 2>/dev/null'"], 60
        )
        # the engine reads the log twice a second while it waits for a line: ask logcat only for what is new
        # (one string, for the device's shell, because the time has a space in it); all of it if that is refused
        stamp = cutoff.strftime("%Y-%m-%d %H:%M:%S.") + f"{cutoff.microsecond // 1000:03d}"
        logcat = self._adb(leg, ["shell", f"logcat -d -v year -T '{stamp}'"], 60)
        if logcat.returncode != 0:
            logcat = self._adb(leg, ["shell", "logcat -d -v year"], 60)
        return lines_since(files.stdout.splitlines(), cutoff) + lines_since(logcat.stdout.splitlines(), cutoff)

    # ── the session ──

    def session(self, device: str, screen: Optional[ScreenLike]) -> bool:
        """True while the session made at the first call still works. The first call (before the sleep) signs in
        once with the first run's credentials; after that the same token is presented and nothing signs in again,
        so a `True` after the resume is a session that survived it."""
        self._settle(screen)  # before the cycle's clock starts; nothing after a return
        if self._token is None:
            username, password = _first_run_credentials()
            status, text = self._http(f"{AGENT_URL}/v1/auth/login", body={"username": username, "password": password})
            self.sign_ins += 1
            try:
                token = json.loads(text).get("access_token") if status == 200 else None
            except (ValueError, AttributeError):
                token = None
            if not isinstance(token, str) or not token:
                return False
            self._token = token
        status, _ = self._http(f"{AGENT_URL}/v1/auth/me", token=self._token)
        if status != 200:
            return False
        if screen is None:
            return True
        try:
            return screen.screen() not in SIGNED_OUT_SCREENS
        except Exception:  # noqa: BLE001 - an app that cannot say where it is has not shown it is signed in
            return False

    # ── the probes ──

    def probe(self, device: str, screen: Optional[ScreenLike]) -> dict[str, bool]:
        """One look at the app and its two APIs. `same_screen` and `not_startup` are about a RETURN: both are
        false when `background` recorded no screen, or `foreground` was never called."""
        now_showing = _screen_name(screen)  # "" when the app did not say
        if self._returned_at is not None and now_showing:
            self._looks += 1
            if now_showing == STARTUP_SCREEN:
                self._startup_seen = True  # and it stays seen: the replay ends by itself, the defect does not
            if now_showing != self._last_shown:
                self._last_shown = now_showing
                _note(
                    f"{self._clock() - self._returned_at:.1f} s after the return the app shows {now_showing!r} "
                    f"(before the background: {self._screen_before or 'nothing'!r})"
                )
        watched = self._returned_at is not None and self._clock() - self._returned_at >= STARTUP_WATCH_S
        return {
            "agent_api": self._http(f"{AGENT_URL}/v1/system/health")[0] == 200,
            "node_api": self._http(f"{NODE_URL}/v1/health")[0] == 200,
            "app": bool(now_showing),
            "same_screen": bool(now_showing) and self._returned_at is not None and now_showing == self._screen_before,
            "not_startup": watched and not self._startup_seen and self._looks >= STARTUP_MIN_LOOKS,
        }


class PhoneLifecycle:
    """What the host registers as `lifecycle`. It has the engine's six methods only while a phone leg is exported
    (LEG_ENV), looked up when the engine asks: the engine calls a cycle `unimplemented`, by name, when the part
    lacks a method the cycle needs, which is the truth on a desktop leg. (A method that raised would be an `error`.)
    """

    def __init__(self, part: AppLifecycle, environ: Mapping[str, str] = os.environ) -> None:
        self._part = part
        self._environ = environ

    def __getattr__(self, name: str) -> object:
        if name in METHODS and self._environ.get(LEG_ENV, "").strip():
            return getattr(self._part, name)
        raise AttributeError(name)
