"""CIRISAgent's `lifecycle` host part for CIRISHarness cycles (CIRISHarness#47): background the phone app, bring it
back, and give the engine what it needs to judge that the app RESUMED and did not restart.

The product behaviour under test (branch feat/phone-sleeps-30s-after-background): 30 s after the app goes to the
background the node is put to sleep, and on return it is woken, in the same process and the same Python runtime.

The engine owns the judgement and the run spec owns the product's words (tools/qa_runner/harness_runs/
five_platform_sleep_resume.yaml: the node's two LIFECYCLE lines, the once-per-boot line that must not reappear, the
probe names). This module is only the six reads and actions the issue names, each `(device, screen[, since_s])`:

  background  send the app to the background, WITHOUT stopping it
              android: KEYCODE_HOME                 ios: launch Settings over it (simctl has no "home")
  foreground  bring the SAME app instance back, never a fresh start
              android: the intent it was started with (no force-stop)   ios: `simctl launch` (no terminate)
  process     {"pid", "started"}: the app process's identity
              android: pidof + /proc/<pid>/stat field 22     ios: launchd's pid + the runner's `ps -o lstart=`
  log         the agent's log lines (the node's tracing lands in them as ciris_node.* records) since a time;
              android adds logcat (the Kotlin shell, the substrate's stdout)
  session     a session made BEFORE the sleep still works, with no new sign-in: the first call signs in with the
              first run's credentials and keeps the token; every later call only presents that token
              (GET /v1/auth/me), and the app itself must not have fallen back to Login or Setup
  probe       {"agent_api", "node_api", "app"}: :8080/v1/system/health, :4243/v1/health, the automation server

WHICH DEVICE. The part is given a device name and a Screen, not the leg. The PlatformHost that brought the phone up
(harness_adapters.AndroidHost / IOSHost, at `node`) exports it as HARNESS_LIFECYCLE_LEG in the process environment,
which the engine's child processes inherit (as HARNESS_CARD_MODE already does). No phone leg exported means a
desktop leg: every action is `unimplemented`, by name.

`since_s`: CIRISHarness#47 says "a time on the engine's clock" and had not settled which clock when this was
written. `since_epoch()` is the ONE place that says what it is (wall-clock seconds since the epoch).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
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
#: How the app is started (harness_adapters.AndroidHost.node) AND how it is brought back. MainActivity's launch mode
#: is `standard`, so Android brings the existing task forward untouched only for an intent equal to the one that
#: made it (extras do not count); any other intent puts a NEW MainActivity on top, which resets the UI.
ANDROID_START = ["shell", "am", "start", "-n", f"{ANDROID_PACKAGE}/{ANDROID_ACTIVITY}", "--es", "CIRIS_TEST_MODE", "true"]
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

PROBES = ("agent_api", "node_api", "app")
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
    """THE ONE PLACE that says what the engine's `since_s` is: wall-clock seconds since the epoch (`time.time()`).

    CIRISHarness#47 calls it "a time on the engine's clock" and had not said which clock when this was written. If
    it ships as anything else (a monotonic reading, "seconds ago"), convert it to the epoch here: `log` reads
    `since_s` through this function and nowhere else.
    """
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


# ─── the part ─────────────────────────────────────────────────────────────────


class AppLifecycle:
    """The `lifecycle` part (CIRISHarness#47), registered by harness_adapters.register_host when the engine has it."""

    def __init__(
        self,
        run: Run = _run,
        http: Http = _http,
        environ: Mapping[str, str] = os.environ,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._run = run
        self._http = http
        self._environ = environ
        self._clock = clock
        #: the session made before the sleep (the first `session` call); never replaced
        self._token: Optional[str] = None
        self.sign_ins = 0

    # ── helpers ──

    def _leg(self) -> PhoneLeg:
        return exported_leg(self._environ)

    def _adb(self, leg: PhoneLeg, args: List[str], timeout_s: float = 30) -> "subprocess.CompletedProcess[str]":
        return self._run([leg.adb or "adb", "-s", leg.device_id, *args], timeout_s)

    def _simctl(self, args: List[str], timeout_s: float = 60) -> "subprocess.CompletedProcess[str]":
        return self._run(["xcrun", "simctl", *args], timeout_s)

    # ── background / foreground ──

    def background(self, device: str, screen: Optional[ScreenLike]) -> bool:
        leg = self._leg()
        if leg.platform == "android":
            return self._adb(leg, ["shell", "input", "keyevent", "KEYCODE_HOME"]).returncode == 0
        return self._simctl(["launch", leg.device_id, IOS_OTHER_APP]).returncode == 0

    def foreground(self, device: str, screen: Optional[ScreenLike]) -> bool:
        """The running instance back in front. Nothing here stops the app first: a stop would make every return a
        restart, which is the defect the cycle exists to catch."""
        leg = self._leg()
        if leg.platform == "android":
            r = self._adb(leg, list(ANDROID_START), 60)
            return r.returncode == 0 and "Error" not in r.stdout
        return self._simctl(["launch", leg.device_id, IOS_BUNDLE]).returncode == 0

    # ── the process's identity ──

    def process(self, device: str, screen: Optional[ScreenLike]) -> ProcessIdentity:
        leg = self._leg()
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
        """The agent's (and its node's) log lines since `since_s`. Android: the app's log files and logcat, their
        stamps in the DEVICE's local time, so the cut-off is taken on the device's clock."""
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
        # `date` reads whole seconds: one second of slack, so a line is kept rather than lost
        cutoff = device_now - timedelta(seconds=self._clock() - since) - timedelta(seconds=1)
        # one string to adb: the device's shell parses it, and the glob must expand as the app's user (run-as)
        files = self._adb(
            leg, ["exec-out", f"run-as {ANDROID_PACKAGE} sh -c 'cat {ANDROID_LOGS}/{AGENT_LOG_GLOB} 2>/dev/null'"], 60
        )
        logcat = self._adb(leg, ["logcat", "-d", "-v", "year"], 60)
        return lines_since(files.stdout.splitlines(), cutoff) + lines_since(logcat.stdout.splitlines(), cutoff)

    # ── the session ──

    def session(self, device: str, screen: Optional[ScreenLike]) -> bool:
        """True while the session made at the first call still works. The first call (before the sleep) signs in
        once with the first run's credentials; after that the same token is presented and nothing signs in again,
        so a `True` after the resume is a session that survived it."""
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
        app = False
        if screen is not None:
            try:
                app = bool(screen.screen())
            except Exception:  # noqa: BLE001 - no answer is the answer
                app = False
        return {
            "agent_api": self._http(f"{AGENT_URL}/v1/system/health")[0] == 200,
            "node_api": self._http(f"{NODE_URL}/v1/health")[0] == 200,
            "app": app,
        }
