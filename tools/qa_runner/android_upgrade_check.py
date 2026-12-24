"""The Android upgrade check: a phone that has been using the released app takes the update, and nothing is lost.

Every phone gets a release as an update over its own data. A first run on an empty emulator, which is what every
other Android run here is, never opens a store the old version wrote. So this does what a person's phone does:

1. the RELEASED app (a debug build of the release's tag) is installed, claimed and set up, and used: rooms with
   messages, more than a hundred settings, a message to the assistant;
2. the NEW app is installed over it, as an update, and started;
3. what must still be true is read: the same identity keys, the same sign-in, no setup wizard, every room and message,
   every setting, the old message in the history, the assistant in WORK and answering, and the Chats reads quick on
   the store the old version filled (tools/qa_runner/harness_reads_check.py).

Both builds are made on one runner, so they carry the same debug signature and the second installs over the first. The
new one is the build type `shrunk`: the debug app made the way the release is, not debuggable, and shrunk, optimized
and renamed by R8. What R8 took away is missed here, then.
Setup is through the API, as tools/release/check_node_key_survives.py does it on a desktop; the old app's wizard is
not driven. The person then signs in on the old app's own sign-in screen, so the app holds a session of its own, and
after the update the app must open signed in without being asked again (no test of the client's installs an older
Android app with a stored session and updates it).

WITH --rows, the phone is one that has been in use since 3.0.1: 1,000 messages, and about 14,000 of other people's
public identity rows in the store (made up: tools/release/strangers_store.rs). 3.1.0 took 10 to 30 s for a list on
such a phone, timed out sending a message and kept a processor busy in the background. The update must then open that
store, and from its second start on every list must be as quick as on the small store and the app quiet, on screen and
in the background (tools/release/check_full_store.py has the rules). THE PHONE IS TAKEN OFF THE NETWORK before those
rows go in, and stays off: a node offers other nodes what it holds.

WHAT THIS DOES NOT SHOW: a phone's processor and its secure chip (an emulator's keystore is software), and with
--rows the exchange with the serve nodes, which goes through the store too.

    python3 tools/qa_runner/android_upgrade_check.py --old old.apk --new new.apk --out out/ [--rows rows.db]
"""

from __future__ import annotations

import argparse
import asyncio
import html
import io
import json
import os
import re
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
from tools.release import check_full_store as full  # noqa: E402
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
#: With --rows: messages in each room but the first, and what an emulator's noise may add to a read's time on the small
#: store.
MANY_MESSAGES = 340
EMULATOR_MS = 150.0
#: Processors the app may use when nothing is asked of it: on screen (it draws, in software here), and in the
#: background, where it should do next to nothing.
ON_SCREEN_CORES, BACKGROUND_CORES = 0.50, 0.10


class Phone:
    def __init__(self, serial: str, out: Path) -> None:
        sdk = Path(os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or "/usr/local/lib/android/sdk")
        self.adb_path = shutil.which("adb") or str(sdk / "platform-tools" / "adb")
        self.serial = serial
        self.out = out
        self.lives_s = 3300  # the test identity ends by itself after this long
        self.open = True  # Android lets `run-as` into the installed app (a debuggable build)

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
        entered = self.said("shell", "run-as", PACKAGE, "id")
        self.open = "uid=" in entered
        if not self.open:  # made like a release: root reads its folder, on an emulator without Google Play
            self.said("root")
            self.adb("wait-for-device")
            if "uid=0" not in self.said("shell", "id"):
                raise SystemExit(f"neither run-as ({entered[-160:]}) nor root gets into the app's folder on this device")
        return said.splitlines()[-1]

    def inside(self, *command: str) -> Tuple[str, ...]:
        """A command in the app's own folder, for `adb shell`."""
        return ("run-as", PACKAGE, *command) if self.open else ("cd", f"/data/data/{PACKAGE}", "&&", *command)

    def out_of(self, *command: str, timeout: float = 180) -> "subprocess.CompletedProcess[bytes]":
        """The bytes a command in the app's own folder writes. One argument: `exec-out` quotes every further one, `&&` too."""
        return self.adb("exec-out", " ".join(self.inside(*command)), timeout=timeout)

    def start(self) -> None:
        """The app started the way the harness's Android leg starts it: the mock model, a test identity that expires."""
        for prop, value in host.android_props({"CIRIS_NODE_IDENTITY_TTL_S": str(self.lives_s)}, "qa", mock=True):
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
        r = self.out_of("cat", path, timeout=60)
        return r.stdout if r.returncode == 0 and r.stdout and b"No such file" not in r.stdout else None

    def used(self) -> float:
        """Processor seconds the app has used. Only its own user may read that, so it is asked as the app."""
        pid = self.said("shell", "pidof", PACKAGE).split()
        stat = self.said("shell", *self.inside("cat", f"/proc/{pid[0]}/stat")) if pid else ""
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) < 13:
            raise SystemExit(f"the app is not running, so its processor time cannot be read: {stat[-200:]!r}")
        return (int(fields[11]) + int(fields[12])) / 100

    def network(self) -> str:
        """The network Android is on: its number, `none`, or `not said`."""
        found = re.search(r"Active default network: (\S+)", self.said("shell", "dumpsys", "connectivity"))
        return found.group(1) if found else "not said"

    def off_the_network(self) -> None:
        """Take the phone off every network, or refuse. Asked before and after, so an answer that never changes is no
        proof."""
        before = self.network()
        self.adb("shell", "cmd", "connectivity", "airplane-mode", "enable")
        self.adb("shell", "svc", "wifi", "disable")
        self.adb("shell", "svc", "data", "disable")
        for _ in range(20):
            if self.network() == "none":
                break
            time.sleep(2)
        after = self.network()
        if after != "none" or before in ("none", "not said"):
            raise SystemExit(f"the phone could not be shown to be off the network (before: {before}, after: {after})")

    def add_strangers(self, rows: Path, work: Path) -> Tuple[int, int]:
        """The strangers' rows into the stopped app's store. (statements before, statements after)"""
        if self.network() != "none":
            raise SystemExit("the phone is on a network: the made-up rows could reach other nodes")
        found = self.said("shell", *self.inside("find", "files", "-name", "ciris_engine.db")).split()
        if len(found) != 1:
            raise SystemExit(f"one store was expected on the phone, found: {found}")
        here = work / "ciris_engine.db"
        for suffix in ("", "-wal"):  # what the app wrote last may still be in the -wal
            r = self.out_of("cat", found[0] + suffix, timeout=600)
            if r.returncode == 0 and r.stdout and not r.stdout.startswith(b"cat: "):
                here.with_name(here.name + suffix).write_bytes(r.stdout)
        said = subprocess.run("free -m; df -m .", shell=True, capture_output=True, text=True).stdout  # nosec B602 - fixed
        print(f"the store is {here.stat().st_size >> 20} MB; the machine now:\n{said}", flush=True)
        before, after = full.add_rows(here, rows)
        self.adb("push", str(here), "/data/local/tmp/store", timeout=600)
        self.said("shell", *self.inside("sh", "-c", f"'cat > {found[0]}'"), "< /data/local/tmp/store", timeout=600)
        self.adb("shell", *self.inside("rm", "-f", found[0] + "-wal", found[0] + "-shm"))
        size = self.said("shell", *self.inside("stat", "-c", "%s", found[0]))
        if size != str(here.stat().st_size):
            raise SystemExit(f"the store did not arrive whole on the phone: {size} of {here.stat().st_size} bytes")
        return before, after

    def _store_openings(self) -> Tuple[int, int]:
        """How often the agent's logs say that it began to open its store, and that it had it open."""
        said = self.said("shell", *self.inside("sh", "-c", f"'grep -h DB_INIT {host.ANDROID_LOGS}/ciris_agent_*.log'"))
        return said.count("phase=bootstrap begin"), said.count("phase=bootstrap complete")

    def end_while_opening(self) -> Tuple[bool, str]:
        """End the app while it opens its store for the first time after the update, as an impatient person does.
        (was it ended in the middle, what was seen)"""
        begun, opened = self._store_openings()
        self.start()
        t0 = time.monotonic()
        while time.monotonic() - t0 < START_WITHIN_S:
            if self._store_openings()[0] > begun:
                self.adb("shell", "am", "force-stop", PACKAGE)
                middle = self._store_openings()[1] == opened
                return middle, (f"ended {time.monotonic() - t0:.0f}s after its start, "
                                + ("before the store was open" if middle else "but the store was open already: this shows nothing"))
            time.sleep(0.1)
        raise SystemExit(f"the updated app never began to open its store within {START_WITHIN_S:.0f}s")

    def keep_logs(self, name: str) -> None:
        dest = self.out / name
        dest.mkdir(parents=True, exist_ok=True)
        tar = self.out_of("tar", "-cf", "-", host.ANDROID_LOGS).stdout
        try:
            with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
                for m in (m for m in tf.getmembers() if m.isfile()):
                    src = tf.extractfile(m)
                    if src is not None:
                        (dest / Path(m.name).name).write_bytes(src.read())
        except tarfile.TarError as e:
            print(f"the app's logs could not be read: {e}: {tar[:300]!r}", file=sys.stderr, flush=True)
        (dest / "logcat.txt").write_bytes(self.adb("logcat", "-d", "-v", "time", timeout=180).stdout)


class Outside:
    """The app operated the way a person does, by what is written on the screen (Android's accessibility tree).

    A build made like a release never opens the automation server, whoever asks (CIRISClient#473), and it is the one
    that is shipped.
    """

    def __init__(self, phone: Phone) -> None:
        self.phone = phone

    def seen(self) -> List[Tuple[str, str, int, int]]:
        """(kind, text, x, y) of everything that says something, and of every field."""
        self.phone.adb("shell", "uiautomator", "dump", "/data/local/tmp/screen.xml", timeout=60)
        xml = self.phone.adb("exec-out", "cat", "/data/local/tmp/screen.xml", timeout=60).stdout
        found = []
        for node in re.findall(rb"<node [^>]*>", xml):
            said = {k.decode(): html.unescape(v.decode("utf-8", "replace")) for k, v in re.findall(rb'([a-z-]+)="([^"]*)"', node)}
            box = [int(n) for n in re.findall(r"\d+", said.get("bounds", ""))]
            text, kind = said.get("text") or said.get("content-desc") or "", said.get("class", "").rsplit(".", 1)[-1]
            if len(box) == 4 and (text or kind == "EditText"):
                found.append((kind, text, (box[0] + box[2]) // 2, (box[1] + box[3]) // 2))
        return found

    def texts(self) -> List[str]:
        return [text for _, text, _, _ in self.seen() if text]

    def tap(self, text: str, seconds: float = 40, below: bool = False) -> None:
        """`below`: it may be further down the page than the screen reaches, so the page is moved up to it."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for _, said, x, y in self.seen():
                if said == text:
                    self.phone.adb("shell", "input", "tap", str(x), str(y))
                    return
            if below:
                self.phone.adb("shell", "input", "swipe", "150", "450", "150", "250", "600")
            time.sleep(1)
        raise ScreenError(f"{text!r} is not on the screen: {self.texts()[:25]}")

    def shows(self, seconds: float) -> str:
        """As `app_shows` answers."""
        end, asked = time.monotonic() + seconds, 0
        while time.monotonic() < end:
            texts = self.texts()
            if "New chat" in texts:
                return "shell"
            asked = asked + 1 if any("sign in" in t.lower() for t in texts) else 0
            if asked >= 3:
                return "login"
            time.sleep(3)
        return f"on screen: {self.texts()[:25]}"


def scans_from_outside(phone: Phone, code: str, seconds: float = 60) -> Tuple[bool, str]:
    """As `scans`, with a person's presses."""
    phone.adb("shell", "pm", "grant", PACKAGE, "android.permission.CAMERA")
    app = Outside(phone)
    try:
        for text in ("People", "Add contact", "Scan a code"):
            app.tap(text, below=text == "Scan a code")  # the form opens under the groups
            time.sleep(3)
        phone.picture("scanning")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if any(kind == "EditText" and code in text for kind, text, _, _ in app.seen()):
                return True, f"the field holds what the camera saw, {code!r}"
            time.sleep(1)
        return False, f"nothing was read in {seconds:.0f}s; on screen: {app.texts()[:25]}"
    except ScreenError as e:
        return False, str(e)
    finally:
        phone.picture("after-the-scan")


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


def scans(phone: Phone, drv: AutomationScreen, code: str, seconds: float = 90) -> Tuple[bool, str]:
    """Scanning a contact's code reads what the camera shows into the field. The emulator is started with a picture of
    `code` in front of its camera."""
    phone.adb("shell", "pm", "grant", PACKAGE, "android.permission.CAMERA")
    field, button = "input_contacts_add_key", "btn_scan_contact_code"
    seen: Dict[str, str] = {}
    pressed = ""
    try:
        end = time.monotonic() + seconds
        for tag, then in (("destination_people", "btn_contacts_add_open"), ("btn_contacts_add_open", field), (button, "")):
            pressed = tag
            drv.click(tag)
            while then and then not in seen and time.monotonic() < end:
                time.sleep(1)
                seen = {e.test_tag: e.input_value or e.text or "" for e in drv.tree() if e.test_tag}
        phone.picture("scanning")
        while time.monotonic() < end:
            seen = {e.test_tag: e.input_value or e.text or "" for e in drv.tree() if e.test_tag}
            if code in seen.get(field, ""):
                return True, f"the field holds what the camera saw, {code!r}"
            time.sleep(1)
    except ScreenError as e:
        return False, f"{pressed}: {e}; the scan control says {seen.get(button + '_status', 'nothing')!r}"
    finally:
        phone.picture("after-the-scan")
    return False, f"nothing was read in {seconds:.0f}s; the scan control says {seen.get(button + '_status', 'nothing')!r}"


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


def fill(report: probe.Report, phone: Phone, rows: Path, work: Path, rooms: List[str]) -> full.Reading:
    """The old app's store becomes one that has been in use: many messages, then the strangers' rows. Returns what the
    small store took, which everything after the update is held against."""
    owner = full.Account(phone.used)
    small = owner.read("small", rooms)
    owner.write(rooms[1:], MANY_MESSAGES - MESSAGES)
    try:
        said = full.show(owner.read("messages", rooms))
    except keys.CheckFailed as e:  # 3.1.0 can take longer than a minute for a list here; that is what 3.1.1 repaired
        said = f"the old app gave no answer in time: {e}"
    report.add("old: with 1,000 messages, for comparison (not judged)", True, said)
    phone.off_the_network()
    phone.adb("shell", "am", "force-stop", PACKAGE)
    before, after = phone.add_strangers(rows, work)
    report.add("old: about 14,000 strangers' rows in the store", after - before > 10_000, f"{before} statements, then {after}")
    return small


def quick_and_quiet(report: probe.Report, phone: Phone, small: full.Reading, rooms: List[str]) -> None:
    """The update on the full store: its first start, its second, and the background."""
    owner = full.Account(phone.used)
    first = owner.read("first", rooms, owner.quiet_after(full.FIRST_QUIET_S, ON_SCREEN_CORES))
    wrong = full.judge(small, first, full.FIRST_QUIET_S, times=False)
    report.add("full store, first start: the app goes quiet within 5 minutes", not wrong, "; ".join(wrong) or full.show(first))
    phone.start()
    report.add("full store: the app starts again", True, f"up after {phone.wait_up():.0f}s")
    owner = full.Account(phone.used)
    again = owner.read("again", rooms, owner.quiet_after(full.FIRST_QUIET_S, ON_SCREEN_CORES))
    wrong = full.judge(small, again, full.QUIET_S, more_ms=EMULATOR_MS)
    report.add("full store, second start: every list quick, the app quiet within a minute", not wrong,
               "; ".join(wrong) or full.show(again))
    phone.adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(30)
    cores = owner.cores(60)
    report.add("full store: in the background the app does next to nothing", cores < BACKGROUND_CORES,
               f"{cores:.2f} processors over a minute (ceiling {BACKGROUND_CORES:.2f})")


def run(old: Path, new: Path, out: Path, serial: str, rows: Optional[Path] = None, code: str = "") -> probe.Report:
    """The whole check. When it cannot go on, what it found so far and the phone's logs are kept: an app that does not
    come up is the finding, and its log says why."""
    report = probe.Report()
    phone = Phone(serial, out)
    phone.lives_s = 7200 if rows else phone.lives_s
    try:
        _run(report, phone, old, new, out, rows, code)
    except (SystemExit, keys.CheckFailed) as e:
        report.add("could go on", False, str(e))
        phone.picture("where-it-stopped")
        phone.keep_logs("where-it-stopped-logs")
        ps = phone.said("shell", "ps", "-A", "-o", "PID,ETIME,TIME,RSS,NAME")
        report.add("the app's process then", False, "; ".join(x for x in ps.splitlines() if PACKAGE in x) or "none")
    return report


def _run(report: probe.Report, phone: Phone, old: Path, new: Path, out: Path, rows: Optional[Path], code: str) -> None:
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
        return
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
    small = None
    if rows:
        small = fill(report, phone, rows, work, list(counts))
    phone.keep_logs("old-logs")

    # 2. the update
    phone.adb("shell", "am", "force-stop", PACKAGE)
    report.add("the new app installs over the old one", True, phone.install(new, over=True))
    if small:
        middle, seen_then = phone.end_while_opening()
        report.add("full store: the app is ended during its first start (what follows says whether it goes on)", True,
                   seen_then + ("" if middle else " [not in the middle]"))
    phone.start()
    took = phone.wait_up()
    now = versions()
    report.add("the new app is up on the old data", bool(now.get("agent_version")) and now != was, f"{now} after {took:.0f}s (was {was})")

    # 3. what must still be true
    seen = app_shows(drv, 300) if phone.open else Outside(phone).shows(300)
    phone.picture("after-the-update")
    report.add("the app opens signed in, and asks for no sign-in", seen == "shell",
               "the signed-in shell, with the session the old app stored" if seen == "shell" else
               f"it asks for a sign-in: the old app's session did not survive" if seen == "login" else seen)
    token = session()
    if small:
        quick_and_quiet(report, phone, small, [p.rsplit("/", 1)[-1] for p in paths if p.startswith("/v1/communities/")])
        phone.keep_logs("new-logs")
        return
    look(report, token, before, counts)
    if code:
        report.add("the app scans a contact's code", *(scans(phone, drv, code) if phone.open else scans_from_outside(phone, code)))
    if token:
        report.tests.extend(reads.check(NODE, "", phone.serial or "emulator-5554", session=lambda: token).tests)
    phone.keep_logs("new-logs")
    busy = sum(b"[BUSY]" in p.read_bytes() for p in (out / "new-logs").glob("ciris_agent_*.log"))
    report.add("the new app logs what it is busy with", busy > 0, f"[BUSY] lines in {busy} log file(s)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--old", required=True, help="the released app: a debug APK built from the release's tag")
    ap.add_argument("--new", required=True, help="this checkout's APK (`shrunk` or debug), built on the same machine")
    ap.add_argument("--out", required=True)
    ap.add_argument("--serial", default="")
    ap.add_argument("--rows", type=Path, help="made-up strangers' rows: the phone is one in use since 3.0.1")
    ap.add_argument("--code", default="", help="what the QR code in front of the emulator's camera says")
    args = ap.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print("refused: this uninstalls the app from the device it is pointed at; it runs on a CI emulator", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = run(Path(args.old), Path(args.new), out, args.serial, args.rows, args.code)
    (out / "upgrade.json").write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(out / "work", ignore_errors=True)
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
