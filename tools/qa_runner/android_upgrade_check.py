"""The Android upgrade check: a phone that has been using the released app takes the update, and nothing is lost.

Every phone gets a release as an update over its own data. A first run on an empty emulator, which is what every
other Android run here is, never opens a store the old version wrote. So this does what a person's phone does:

1. the RELEASED app (a debug build of the release's tag) is installed, claimed and set up, and used: rooms with
   messages, more than a hundred settings, a message to the assistant;
2. the NEW app is installed over it, as an update, and started;
3. what must still be true is read: the same identity keys, the same sign-in, no setup wizard, every room and message,
   every setting, the old message in the history, the assistant in WORK and answering, and the Chats reads quick on
   the store the old version filled (tools/qa_runner/harness_reads_check.py).

Both builds are made on one runner, so they carry the same debug signature and the second installs over the first.
Setup is through the API, as tools/release/check_node_key_survives.py does it on a desktop; the old app's wizard is
not driven. The person then signs in on the old app's own sign-in screen, so the app holds a session of its own, and
after the update the app must open signed in without being asked again (no test of the client's installs an older
Android app with a stored session and updates it). WHAT THIS DOES NOT SHOW: a store aged by weeks, and a phone's
secure chip (an emulator's keystore is software).

    python3 tools/qa_runner/android_upgrade_check.py --old old.apk --new new.apk --out out/
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from tools.qa_runner import harness_adapters as host  # noqa: E402
from tools.qa_runner import harness_lifecycle as lifecycle  # noqa: E402
from tools.qa_runner import harness_live_probe as probe  # noqa: E402
from tools.qa_runner import harness_reads_check as reads  # noqa: E402
from tools.qa_runner.harness_screen import AutomationScreen, ScreenError  # noqa: E402
from tools.release import check_node_key_survives as keys  # noqa: E402

AGENT, NODE = keys.BASE, keys.NODE
PACKAGE = host.ANDROID_PACKAGE
SETTINGS = [f"qa.upgrade.s{i:03d}" for i in range(130)]
MARKER = "heron-42"
ROOMS, MESSAGES = 4, 20
#: What the app draws when it is signed in (the top bar's stop), and when it asks for a sign-in.
SHELL, LOGIN = "btn_stop_everything", "btn_local_login"
#: The first start unpacks the embedded Python; an update's first start does it again.
START_WITHIN_S = 900.0


class Phone:
    def __init__(self, serial: str, out: Path) -> None:
        sdk = Path(os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or "/usr/local/lib/android/sdk")
        self.adb_path = shutil.which("adb") or str(sdk / "platform-tools" / "adb")
        self.serial = serial
        self.out = out

    def adb(self, *args: str, timeout: float = 180) -> "subprocess.CompletedProcess[bytes]":
        argv = [self.adb_path, *(["-s", self.serial] if self.serial else []), *args]
        return subprocess.run(argv, capture_output=True, timeout=timeout)

    def said(self, *args: str, timeout: float = 180) -> str:
        r = self.adb(*args, timeout=timeout)
        return (r.stdout + r.stderr).decode("utf-8", "replace").strip()

    def install(self, apk: Path, over: bool) -> str:
        said = self.said("install", *(["-r"] if over else []), str(apk), timeout=600)
        if "Success" not in said:
            raise SystemExit(f"adb install {apk.name}: {said[-400:]}")
        return said.splitlines()[-1]

    def start(self) -> None:
        """The app started the way the harness's Android leg starts it: the mock model, a test identity that expires."""
        for prop, value in host.android_props({"CIRIS_NODE_IDENTITY_TTL_S": "3300"}, "qa", mock=True):
            self.adb("shell", "setprop", prop, value)
        for port in (host.AGENT_PORT, host.NODE_PORT, host.IOS_TEST_PORT):
            self.adb("forward", f"tcp:{port}", f"tcp:{port}")
        self.adb("shell", "am", "force-stop", PACKAGE)
        said = self.said(*lifecycle.ANDROID_START)
        if "Error" in said:
            raise SystemExit(f"am start: {said[-300:]}")

    def wait_up(self, seconds: float = START_WITHIN_S) -> float:
        t0 = time.monotonic()
        waits = [f"{AGENT}/v1/system/health", f"{NODE}/v1/setup/status"]
        while time.monotonic() - t0 < seconds:
            waits = [u for u in waits if not host._http_ok(u)]
            if not waits:
                return time.monotonic() - t0
            time.sleep(3)
        raise SystemExit(f"the app's backend never served within {seconds:.0f}s: {waits}; {self.said('logcat', '-d', '-t', '40')[-1500:]}")

    def picture(self, name: str) -> None:
        png = self.adb("exec-out", "screencap", "-p", timeout=60).stdout
        if png:
            (self.out / f"{name}.png").write_bytes(png)

    def read(self, path: str) -> Optional[bytes]:
        r = self.adb("exec-out", "run-as", PACKAGE, "cat", path, timeout=60)
        return r.stdout if r.returncode == 0 and r.stdout and b"No such file" not in r.stdout else None

    def keep_logs(self, name: str) -> None:
        dest = self.out / name
        dest.mkdir(parents=True, exist_ok=True)
        tar = self.adb("exec-out", "run-as", PACKAGE, "tar", "-cf", "-", host.ANDROID_LOGS, timeout=180).stdout
        try:
            with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
                for m in (m for m in tf.getmembers() if m.isfile()):
                    src = tf.extractfile(m)
                    if src is not None:
                        (dest / Path(m.name).name).write_bytes(src.read())
        except tarfile.TarError:
            pass
        (dest / "logcat.txt").write_bytes(self.adb("logcat", "-d", "-v", "time", timeout=180).stdout)


def app_shows(drv: AutomationScreen, seconds: float) -> str:
    """`shell` when the app is signed in, `login` when it asks for a sign-in (seen twice, 3 s apart: a start may pass
    through it), else what was on screen when the wait ran out."""
    end = time.monotonic() + seconds
    last, asked = "the app's automation server never answered", 0
    while time.monotonic() < end:
        try:
            tags = {e.test_tag for e in drv.tree()}
            if SHELL in tags:
                return "shell"
            asked = asked + 1 if LOGIN in tags or "input_password" in tags else 0
            if asked >= 2:
                return "login"
            last = f"screen {drv.screen()!r}, tags {sorted(t for t in tags if t)[:25]}"
        except ScreenError as e:
            last = str(e)
        time.sleep(3)
    return last


def sign_in_on_the_app(drv: AutomationScreen) -> Tuple[bool, str]:
    """The owner signs in on the app's own sign-in screen, so the app keeps a session of its own."""
    seen = app_shows(drv, 300)
    if seen == "shell":
        return True, "the app was signed in already"
    if seen != "login":
        return False, seen
    try:
        if not any(e.test_tag == "input_password" for e in drv.tree()):
            drv.click(LOGIN)
            time.sleep(2)
        drv.input("input_username", keys.USER)
        drv.input("input_password", keys.PASSWORD)
        drv.click("btn_login_submit")
    except ScreenError as e:
        return False, str(e)
    seen = app_shows(drv, 120)
    return seen == "shell", "signed in on the app's sign-in screen" if seen == "shell" else f"after the sign-in: {seen}"


def versions() -> Dict[str, str]:
    """agent, server and client versions as the running agent says them."""
    status, body = probe._call("GET", f"{AGENT}/v1/system/health", None, "", 30)
    found: Dict[str, str] = {}

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("agent_version", "server_version", "client_version") and isinstance(v, str):
                    found[k] = v
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    try:
        walk(json.loads(body))
    except ValueError:
        pass
    return found


def session() -> str:
    for _ in range(40):
        status, body = probe._call("POST", f"{NODE}/v1/auth/login", {"username": keys.USER, "password": keys.PASSWORD}, "", 30)
        token = probe._data(body, "access_token")
        if status == 200 and isinstance(token, str) and token:
            return token
        time.sleep(3)
    return ""


def call(method: str, url: str, body: Optional[object], token: str, timeout: float = 120) -> Tuple[int, str]:
    """One request; a refusal as too many (429) is waited out and asked again."""
    for _ in range(6):
        status, text = probe._call(method, url, body, token, timeout)
        if status != 429:
            return status, text
        time.sleep(10)
    return status, text


def count(body: str) -> int:
    """How many messages an answer of GET /v1/chat/<room>/messages lists."""
    try:
        doc = json.loads(body)
    except ValueError:
        return -1
    data = doc.get("data", doc) if isinstance(doc, dict) else doc
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("messages", "items", "entries"):
            if isinstance(data.get(key), list):
                return len(data[key])
    return -1


def wait_work(token: str, seconds: float = 300) -> str:
    state: object = None
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _, body = probe._call("GET", f"{AGENT}/v1/agent/status", None, token, 30)
        state = probe._data(body, "cognitive_state")
        if isinstance(state, str) and state.upper().endswith("WORK"):
            return state
        time.sleep(5)
    return str(state)


def claim(phone: Phone, work: Path) -> None:
    """Claim the node and complete setup by API. The PIN is a file on the phone: it is copied here while it is asked for."""
    pins = work / "pin"
    pins.mkdir(parents=True, exist_ok=True)
    done = threading.Event()

    def copy() -> None:
        while not done.is_set():
            pin = phone.read("files/ciris/claim_pin")
            if pin:
                (pins / "claim_pin").write_bytes(pin)
            done.wait(2)

    threading.Thread(target=copy, daemon=True).start()
    try:
        asyncio.run(keys._claim_and_set_up(pins))
    finally:
        done.set()
        shutil.rmtree(pins, ignore_errors=True)  # a claim PIN is not evidence


def use(report: probe.Report, token: str) -> Dict[str, int]:
    """What a person's phone holds before an update. Returns each room's message count."""
    rooms, _, wrong = reads.fill(NODE, token, ROOMS, MESSAGES)
    report.add("old: rooms and messages written", not wrong and len(rooms) == ROOMS, wrong or f"{ROOMS} rooms, {MESSAGES} messages each")
    refused = 0
    for i, key in enumerate(SETTINGS):
        status, _ = call("PUT", f"{AGENT}/v1/config/{key}", {"value": i}, token)
        refused += status != 200
    report.add("old: 130 settings written", refused == 0, f"{refused} refused")
    status, body = call("POST", f"{AGENT}/v1/agent/interact", {"message": f"remember the upgrade marker {MARKER}"}, token, 180)
    report.add("old: a message to the assistant", status == 200, f"{status} {str(probe._data(body, 'response'))[:80]!r}")
    counts = {}
    for room in rooms:
        _, body = call("GET", f"{NODE}/v1/chat/{room}/messages", None, token)
        counts[room] = count(body)
    return counts


def look(report: probe.Report, token: str, before: Dict[str, str], counts: Dict[str, int]) -> None:
    """After the update: is everything the old version wrote still there, and does the new one work on it?"""
    after = keys.Agent.identity  # noqa: F841 - documents where the shape comes from
    status, body = probe._call("GET", f"{NODE}/v1/identity", None, "", 30)
    doc = probe._member(body, "data") or probe._member(body) or {}
    now = {k: v for k, v in doc.items() if isinstance(v, str)} if isinstance(doc, dict) else {}
    changed = keys.compare(before, now)
    report.add("same identity keys", status == 200 and not changed, "; ".join(changed) or ", ".join(f"{k}={now.get(k, '')[-12:]}" for k in keys.KEY_IDS))
    status, body = probe._call("GET", f"{AGENT}/v1/setup/status", None, "", 30)
    required = probe._data(body, "setup_required")
    report.add("no setup wizard", status == 200 and required is False, f"{status} setup_required={required!r} is_first_run={probe._data(body, 'is_first_run')!r}")
    report.add("same sign-in", bool(token), "the owner's name and password from before the update")
    if not token:
        return
    lost = []
    for room, had in counts.items():
        status, body = call("GET", f"{NODE}/v1/chat/{room}/messages", None, token)
        if status != 200 or count(body) != had:
            lost.append(f"{room[-8:]}: {status}, {count(body)} of {had}")
    report.add("every room and message", not lost and bool(counts), "; ".join(lost) or f"{len(counts)} rooms, {sum(counts.values())} messages")
    found = sum(call("GET", f"{AGENT}/v1/config/{key}", None, token)[0] == 200 for key in SETTINGS)
    report.add("every setting", found == len(SETTINGS), f"{found} of {len(SETTINGS)}")
    status, body = call("GET", f"{AGENT}/v1/agent/history", None, token)
    report.add("the old message is in the history", status == 200 and MARKER in body, str(status))
    state = wait_work(token)
    report.add("the assistant is in WORK", state.upper().endswith("WORK"), state)
    status, body = call("POST", f"{AGENT}/v1/agent/interact", {"message": "hello after the update"}, token, 180)
    report.add("it answers", status == 200 and bool(probe._data(body, "response")), f"{status} {str(probe._data(body, 'response'))[:80]!r}")


def run(old: Path, new: Path, out: Path, serial: str) -> probe.Report:
    report = probe.Report()
    phone = Phone(serial, out)
    work = out / "work"
    work.mkdir(parents=True, exist_ok=True)
    phone.adb("uninstall", PACKAGE)

    # 1. the released app, set up and used
    phone.install(old, over=False)
    phone.start()
    took = phone.wait_up()
    was = versions()
    report.add("old: the released app is up", bool(was.get("agent_version")), f"{was} after {took:.0f}s")
    claim(phone, work)
    token = session()
    if not report.add("old: claimed, set up and signed in", bool(token), f"as {keys.USER}"):
        phone.keep_logs("old-logs")
        return report
    report.add("old: the assistant is in WORK", wait_work(token).upper().endswith("WORK"), "")
    # The app was on its wizard while the API set it up. Started again it finds a set-up phone and asks for a sign-in.
    phone.start()
    phone.wait_up()
    drv = AutomationScreen(base_url=f"http://127.0.0.1:{host.IOS_TEST_PORT}")
    report.add("old: signed in on the app itself", *sign_in_on_the_app(drv))
    phone.picture("old-signed-in")
    token = session()
    wait_work(token)
    counts = use(report, token)
    _, body = probe._call("GET", f"{NODE}/v1/identity", None, "", 30)
    doc = probe._member(body, "data") or probe._member(body) or {}
    before = {k: v for k, v in doc.items() if isinstance(v, str)} if isinstance(doc, dict) else {}
    paths = list(reads.LISTS) + [p for room in counts for p in (f"/v1/communities/{room}", f"/v1/chat/{room}/messages")]
    ok, said = reads.judge("alone", reads.read_alone(NODE, token, paths, 20))
    report.add("old: the Chats reads, for comparison (not judged)", True, said)
    phone.keep_logs("old-logs")

    # 2. the update
    phone.adb("shell", "am", "force-stop", PACKAGE)
    report.add("the new app installs over the old one", True, phone.install(new, over=True))
    phone.start()
    took = phone.wait_up()
    now = versions()
    report.add("the new app is up on the old data", bool(now.get("agent_version")) and now != was, f"{now} after {took:.0f}s (was {was})")

    # 3. what must still be true
    seen = app_shows(drv, 300)
    phone.picture("after-the-update")
    report.add("the app opens signed in, and asks for no sign-in", seen == "shell",
               "the signed-in shell, with the session the old app stored" if seen == "shell" else
               f"it asks for a sign-in: the old app's session did not survive" if seen == "login" else seen)
    token = session()
    look(report, token, before, counts)
    if token:
        report.tests.extend(reads.check(NODE, "", phone.serial or "emulator-5554", session=lambda: token).tests)
    phone.keep_logs("new-logs")
    busy = sum(b"[BUSY]" in p.read_bytes() for p in (out / "new-logs").glob("ciris_agent_*.log"))
    report.add("the new app logs what it is busy with", busy > 0, f"[BUSY] lines in {busy} log file(s)")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--old", required=True, help="the released app: a debug APK built from the release's tag")
    ap.add_argument("--new", required=True, help="this checkout's debug APK, built on the same machine")
    ap.add_argument("--out", required=True)
    ap.add_argument("--serial", default="")
    args = ap.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print("refused: this uninstalls the app from the device it is pointed at; it runs on a CI emulator", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        report = run(Path(args.old), Path(args.new), out, args.serial)
    except SystemExit as e:
        report = probe.Report()
        report.add("could_run", False, str(e))
    (out / "upgrade.json").write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(out / "work", ignore_errors=True)
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
