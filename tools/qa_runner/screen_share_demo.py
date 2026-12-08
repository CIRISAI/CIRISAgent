"""A recorded demo of screen sharing from the Android app, in a call with a Linux node (CI only).

Runs after the five-platform gate's cross-platform chat stage, which leaves the two nodes as mutual contacts with a
pair room, the Android emulator's app logged in, and the Linux node on :8080. This script then:

1. starts ``adb shell screenrecord`` on the emulator;
2. rings the pair room's call from the Linux node (``POST /v1/chat/{room}/call``, video on);
3. answers the ring in the Android UI, through the app's test-automation server (testTags, ``/tree`` + ``/click``);
4. taps Share (``btn_call_share``) and accepts Android's screen-capture consent prompt through uiautomator;
5. while sharing, shows the app, then the system Settings, then the app again;
6. stops the share (``btn_call_share_stop``), leaves, and stops the recording.

Meanwhile the Linux node's frames socket records every frame it receives. AV1 video is written per stream to an IVF
file and, when ffmpeg is on the runner, decoded to MP4: what the other side actually received.

Output (``--out``): ``android-screen.mp4`` (the emulator's own screen), ``received-<stream>.ivf`` / ``.mp4`` (what
Linux received), ``side-by-side.mp4`` when both exist, ``trees/`` (each UI tree read, for debugging), ``summary.json``
and ``summary.md``. Exit 0 when the Android recording exists and Linux received at least one video frame from the
share; otherwise 1. Nothing here gates a release: it is a demo.

    python -m tools.qa_runner.screen_share_demo --linux http://127.0.0.1:8080 \\
        --room <community_id> --adb "$ADB" --out artifacts/screen-share-demo
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from tools.qa_runner.cross_platform_chat import (
    CALL_CODEC_AUDIO,
    CALL_CODEC_AV1,
    HttpxTransport,
    WebsocketsCallTransport,
    _http_to_ws,
    _payload,
    decode_incoming_call_frame,
)

DEVICE_VIDEO = "/sdcard/ciris-share-demo.mp4"
#: The app's test-automation server, on-device port 9091 (debug builds), forwarded here.
TEST_SERVER_LOCAL_PORT = 19091
#: Words on Android's screen-capture consent prompt (API 33-35), clicked in this order when present.
CONSENT_PICK = ("Entire screen", "Share entire screen")
CONSENT_GO = ("Start now", "Start", "Share screen", "Next")
#: Android's runtime-permission prompt (camera / microphone / notifications), for a grant pm did not cover.
PERMISSION_ALLOW = ("While using the app", "Only this time", "Allow")
#: What a call needs before its controls show (run 48170842617: the call screen sat on call_asking).
CALL_PERMISSIONS = ("android.permission.CAMERA", "android.permission.RECORD_AUDIO", "android.permission.POST_NOTIFICATIONS")


@dataclass
class StreamRecord:
    publisher: str
    stream: str
    codec: int
    frames: int = 0
    bytes: int = 0
    first_at: float = 0.0
    last_at: float = 0.0
    payloads: List[Tuple[int, bytes]] = field(default_factory=list)


class Demo:
    def __init__(self, args: argparse.Namespace) -> None:
        self.a = args
        self.out = Path(args.out)
        (self.out / "trees").mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.events: List[str] = []
        self.tree_n = 0
        self.linux = HttpxTransport(args.linux, 30.0)
        self.token = ""
        self.streams: Dict[Tuple[str, str, int], StreamRecord] = {}
        self.text_events: List[str] = []
        self.stop_reader = threading.Event()

    # -- log --

    def log(self, msg: str) -> None:
        line = f"[share-demo +{time.time() - self.t0:5.1f}s] {msg}"
        print(line, flush=True)
        self.events.append(line)

    # -- adb --

    def adb(self, *argv: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
        return subprocess.run([self.a.adb, *argv], capture_output=True, text=True, timeout=timeout)

    def ui_dump(self) -> Optional[ET.Element]:
        """The current screen as uiautomator sees it (the system consent prompt is not in the app's tree)."""
        self.adb("shell", "uiautomator", "dump", "/sdcard/ui.xml", timeout=30)
        xml = self.adb("exec-out", "cat", "/sdcard/ui.xml", timeout=30).stdout
        self.tree_n += 1
        (self.out / "trees" / f"{self.tree_n:02d}-uiautomator.xml").write_text(xml)
        try:
            return ET.fromstring(xml)
        except ET.ParseError:
            return None

    def tap_text(self, root: ET.Element, words: Tuple[str, ...]) -> Optional[str]:
        for word in words:
            for node in root.iter("node"):
                if node.get("text", "").strip().lower() == word.lower() and node.get("enabled") != "false":
                    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
                    if m:
                        x1, y1, x2, y2 = map(int, m.groups())
                        self.adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))
                        return word
        return None

    # -- the app's test server --

    def app(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 10.0) -> Tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{TEST_SERVER_LOCAL_PORT}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}

    def visible_tags(self, label: str) -> List[str]:
        status, body = self.app("GET", "/tree")
        self.tree_n += 1
        (self.out / "trees" / f"{self.tree_n:02d}-app-{label}.json").write_text(json.dumps(body, indent=1))
        if status != 200:
            return []
        return [str(e.get("testTag", "")) for e in body.get("elements", []) if e.get("visible", True)]

    def wait_tag(self, label: str, match: Callable[[str], bool], timeout: float) -> Optional[str]:
        end = time.time() + timeout
        while time.time() < end:
            for tag in self.visible_tags(label):
                if match(tag):
                    return tag
            time.sleep(2)
        return None

    def click(self, tag: str) -> bool:
        status, body = self.app("POST", "/click", {"testTag": tag})
        ok = status == 200 and bool(body.get("success"))
        if not ok and body.get("coordinates"):
            x, _, y = str(body["coordinates"]).partition(",")
            self.adb("shell", "input", "tap", str(int(float(x))), str(int(float(y))))
            ok = True
        self.log(f"click {tag}: {'ok' if ok else f'FAILED ({status} {body})'}")
        return ok

    def tag_present(self, tag: str, visible: Optional[bool] = None) -> bool:
        status, body = self.app("GET", "/tree")
        if status != 200:
            return False
        for e in body.get("elements", []):
            if e.get("testTag") == tag and (visible is None or bool(e.get("visible", True)) == visible):
                return True
        return False

    def screen_px(self) -> Tuple[int, int]:
        out = self.adb("shell", "wm", "size").stdout or ""
        size = out.strip().rsplit(" ", 1)[-1]
        w, _, h = size.partition("x")
        try:
            return int(w), int(h)
        except ValueError:
            return 1080, 2400

    def screen(self) -> str:
        status, body = self.app("GET", "/screen")
        return str(body.get("screen") or "") if status == 200 else ""

    def app_login(self) -> bool:
        """Sign the Android UI in with the local owner account when it sits on Login.

        The five-platform leg ends with Stop everything and the cross-chat stage relaunches the app, which then opens
        on Login (run 48164574143: 37 ring polls, every one "screen": "Login"). A logged-out app has no call to answer.
        """
        for _ in range(3):
            screen = self.screen()
            self.log(f"app screen: {screen or '(unknown)'}")
            if screen and screen != "Login":
                return True
            tags = self.visible_tags("login")
            if "input_username" not in tags and "btn_local_login" in tags:
                self.click("btn_local_login")
                time.sleep(2)
            if not self.wait_tag("login-form", lambda t: t == "input_username", 15):
                continue
            # KMP text fields commit through a StateFlow: give each field a moment (apps/ios/CLAUDE.md).
            self.app("POST", "/input", {"testTag": "input_username", "text": self.a.username, "clearFirst": True})
            time.sleep(2)
            self.app("POST", "/input", {"testTag": "input_password", "text": self.a.password, "clearFirst": True})
            time.sleep(2)
            self.click("btn_login_submit")
            end = time.time() + 45
            while time.time() < end:
                time.sleep(3)
                screen = self.screen()
                if screen and screen != "Login":
                    self.log(f"app signed in, on {screen}")
                    time.sleep(5)
                    return True
        self.log("the app is still on Login after three sign-in attempts (see trees/)")
        return False

    # -- the Linux side --

    def linux_call(self, method: str, path: str, body: Optional[dict] = None):  # type: ignore[no-untyped-def]
        return self.linux.request(method, path, body, self.token)

    def login(self) -> None:
        r = self.linux.request("POST", "/v1/auth/login", {"username": self.a.username, "password": self.a.password}, None)
        p = _payload(r.body)
        self.token = str(p.get("access_token") or "") if isinstance(p, dict) else ""
        if not self.token:
            raise SystemExit(f"linux login failed: {r.brief()}")

    def read_frames(self, path_and_query: str) -> None:
        sock = WebsocketsCallTransport(_http_to_ws(self.a.linux)).connect(path_and_query, self.token)
        self.log(f"linux frames socket open ({path_and_query.split('?')[0]})")
        try:
            while not self.stop_reader.is_set():
                msg = sock.recv(0.5)
                if msg is None:
                    continue
                if isinstance(msg, str):
                    self.text_events.append(msg[:400])
                    continue
                try:
                    f = decode_incoming_call_frame(msg)
                except ValueError:
                    continue
                key = (f.publisher, f.stream_id.hex()[:12], f.codec_id)
                rec = self.streams.get(key)
                now = time.time() - self.t0
                if rec is None:
                    rec = self.streams[key] = StreamRecord(f.publisher, key[1], f.codec_id, first_at=now)
                    self.log(f"linux receives a new stream: codec 0x{f.codec_id:02x} stream {key[1]} from {f.publisher[:16]}")
                rec.frames += 1
                rec.bytes += len(f.payload)
                rec.last_at = now
                if f.codec_id != CALL_CODEC_AUDIO:
                    rec.payloads.append((f.source_ts_ms, f.payload))
        finally:
            sock.close()

    # -- the run --

    def run(self) -> int:
        a = self.a
        self.adb("forward", f"tcp:{TEST_SERVER_LOCAL_PORT}", "tcp:9091")
        status, _ = self.app("GET", "/health")
        self.log(f"app test server /health -> {status}")
        self.login()
        self.adb("shell", "rm", "-f", DEVICE_VIDEO)
        rec = subprocess.Popen(
            [a.adb, "shell", "screenrecord", "--time-limit", "175", "--bit-rate", "6000000", DEVICE_VIDEO],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        self.log("emulator screen recording started")
        reader: Optional[threading.Thread] = None
        shared = False
        try:
            time.sleep(3)
            for perm in CALL_PERMISSIONS:
                r = self.adb("shell", "pm", "grant", a.package, perm)
                self.log(f"pm grant {perm.rsplit('.', 1)[-1]}: {'ok' if r.returncode == 0 else (r.stderr or r.stdout).strip()[:120]}")
            if not self.app_login():
                return 1
            r = self.linux_call("POST", f"/v1/chat/{a.room}/call", {"video": True})
            p = _payload(r.body)
            if not (r.ok and isinstance(p, dict) and p.get("frames_ticket")):
                self.log(f"linux could not ring the call: {r.brief()}")
                return 1
            self.log(f"linux rang the pair room's call (call_id={p.get('call_id')})")
            path = f"{p.get('frames_socket') or f'/v1/chat/{a.room}/call/frames'}?ticket={p['frames_ticket']}"
            reader = threading.Thread(target=self.read_frames, args=(path,), daemon=True)
            reader.start()

            answer = self.wait_tag("ring", lambda t: "answer" in t or ("accept" in t and "call" in t), 75)
            if answer is None:
                self.log("the ring never showed an answer control in the app (see trees/)")
                return 1
            self.click(answer)
            share = None
            end = time.time() + 60
            while share is None and time.time() < end:
                share = self.wait_tag("in-call", lambda t: t == "btn_call_share", 6)
                if share is None and self.tag_present("btn_call_share"):
                    # Run 48175688797: the control is in the tree but scrolled out of view, below the call's
                    # chat panel (card_call_chat) -- close that panel and scroll the call card up.
                    if self.tag_present("card_call_chat", visible=True):
                        self.click("btn_call_chat")
                        time.sleep(2)
                    w, h = self.screen_px()
                    self.adb("shell", "input", "swipe", str(w // 2), str(h * 6 // 10), str(w // 2), str(h * 3 // 10), "400")
                    time.sleep(2)
                    continue
                if share is None:
                    root = self.ui_dump()
                    allowed = self.tap_text(root, PERMISSION_ALLOW) if root is not None else None
                    if allowed:
                        self.log(f"permission prompt: tapped '{allowed}'")
            if share is None:
                self.log("btn_call_share never appeared in the call (see trees/)")
                return 1
            time.sleep(4)  # a moment of the plain call on the recording
            self.click(share)
            picked_whole = False
            for _ in range(12):
                time.sleep(2)
                root = self.ui_dump()
                if root is None:
                    continue
                if not picked_whole:
                    # Android 14+ opens on "Share one app"; Next there leads to an app picker, not a share
                    # (local run 2026-12-08). Open the dropdown, choose the entire screen, then start.
                    whole = self.tap_text(root, CONSENT_PICK)
                    if whole:
                        picked_whole = True
                        self.log(f"consent prompt: picked '{whole}'")
                        continue
                    if self.tap_text(root, ("Share one app",)):
                        self.log("consent prompt: opened the share-mode menu")
                        continue
                    if self.tap_text(root, ("CIRIS DEBUG", "CIRIS")):
                        self.log("consent prompt: app picker -- chose the CIRIS app")
                        shared = True
                        break
                went = self.tap_text(root, CONSENT_GO)
                if went:
                    self.log(f"consent prompt: tapped '{went}'")
                    if not picked_whole:
                        continue
                    shared = True
                    break
            if not shared:
                self.log("never saw Android's screen-capture consent prompt (see trees/)")
            time.sleep(a.seconds / 3)
            self.log("while sharing: open the system Settings")
            self.adb("shell", "am", "start", "-a", "android.settings.SETTINGS")
            time.sleep(a.seconds / 3)
            self.log("while sharing: back to the app")
            self.adb("shell", "am", "start", "-n", f"{a.package}/ai.ciris.mobile.MainActivity")
            time.sleep(a.seconds / 3)
            stop = self.wait_tag("sharing", lambda t: t == "btn_call_share_stop", 10)
            if stop:
                self.click(stop)
                time.sleep(3)
            leave = self.wait_tag("leave", lambda t: "leave" in t or "hang" in t or t == "btn_call_end", 10)
            if leave:
                self.click(leave)
            time.sleep(3)
        finally:
            self.linux_call("DELETE", f"/v1/chat/{a.room}/call")
            self.stop_reader.set()
            if reader is not None:
                reader.join(timeout=10)
            self.adb("shell", "pkill", "-INT", "screenrecord")
            try:
                rec.wait(timeout=15)
            except subprocess.TimeoutExpired:
                rec.kill()
            time.sleep(2)
            self.adb("pull", DEVICE_VIDEO, str(self.out / "android-screen.mp4"), timeout=120)
        return self.finish(shared)

    # -- output --

    def finish(self, shared: bool) -> int:
        video_streams = [s for s in self.streams.values() if s.codec != CALL_CODEC_AUDIO]
        for s in video_streams:
            if s.codec == CALL_CODEC_AV1:
                ivf = self.out / f"received-{s.stream}.ivf"
                write_ivf(ivf, s.payloads)
                if shutil.which("ffmpeg"):
                    mp4 = ivf.with_suffix(".mp4")
                    r = subprocess.run(
                        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(ivf), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4)],
                        capture_output=True,
                        text=True,
                    )
                    self.log(f"decode {ivf.name} -> {mp4.name}: {'ok' if r.returncode == 0 else r.stderr.strip()[:300]}")
            else:
                raw = self.out / f"received-{s.stream}-codec{s.codec:02x}.bin"
                raw.write_bytes(b"".join(p for _, p in s.payloads))
        android = self.out / "android-screen.mp4"
        received = sorted(self.out.glob("received-*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
        if android.exists() and received and shutil.which("ffmpeg"):
            r = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error", "-i", str(android), "-i", str(received[0]),
                    "-filter_complex", "[0:v]scale=-2:720[a];[1:v]scale=-2:720[b];[a][b]hstack=inputs=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(self.out / "side-by-side.mp4"),
                ],
                capture_output=True,
                text=True,
            )
            self.log(f"side-by-side.mp4: {'ok' if r.returncode == 0 else r.stderr.strip()[:300]}")
        summary = {
            "android_recording": android.exists() and android.stat().st_size > 0,
            "android_recording_bytes": android.stat().st_size if android.exists() else 0,
            "consent_accepted": shared,
            "streams_received_by_linux": [
                {
                    "publisher": s.publisher, "stream": s.stream, "codec": f"0x{s.codec:02x}", "frames": s.frames,
                    "bytes": s.bytes, "first_at_s": round(s.first_at, 1), "last_at_s": round(s.last_at, 1),
                }
                for s in self.streams.values()
            ],
            "socket_text_events": self.text_events[:40],
            "events": self.events,
        }
        (self.out / "summary.json").write_text(json.dumps(summary, indent=2))
        ok = summary["android_recording"] and any(s.frames > 0 for s in video_streams)
        md = ["### Android screen-share demo", "", f"- emulator recording: {summary['android_recording_bytes']} bytes",
              f"- consent prompt accepted: {shared}"]
        for s in summary["streams_received_by_linux"]:
            md.append(f"- linux received codec {s['codec']} stream {s['stream']}: {s['frames']} frames, {s['bytes']} bytes "
                      f"(+{s['first_at_s']}s to +{s['last_at_s']}s)")
        md += ["", "```", *self.events[-40:], "```"]
        (self.out / "summary.md").write_text("\n".join(md) + "\n")
        self.log(f"demo {'OK' if ok else 'INCOMPLETE'}")
        return 0 if ok else 1


def write_ivf(path: Path, frames: List[Tuple[int, bytes]], width: int = 1280, height: int = 720) -> None:
    """AV1 temporal units in an IVF container (ffmpeg reads the real size from the sequence header)."""
    with path.open("wb") as fh:
        fh.write(struct.pack("<4sHH4sHHIIII", b"DKIF", 0, 32, b"AV01", width, height, 1000, 1, len(frames), 0))
        base = frames[0][0] if frames else 0
        for i, (ts, payload) in enumerate(frames):
            pts = ts - base if ts >= base else i
            fh.write(struct.pack("<IQ", len(payload), pts))
            fh.write(payload)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--linux", default="http://127.0.0.1:8080")
    ap.add_argument("--room", required=True, help="the pair room's community_id (cross-chat result.json)")
    ap.add_argument("--adb", default="adb")
    ap.add_argument("--package", default="ai.ciris.mobile.debug")
    ap.add_argument("--username", default="qaadmin")
    ap.add_argument("--password", default="qa_test_password_12345")
    ap.add_argument("--seconds", type=float, default=45.0, help="how long the share runs (app, Settings, app)")
    ap.add_argument("--out", default="artifacts/screen-share-demo")
    return Demo(ap.parse_args(argv)).run()


if __name__ == "__main__":
    raise SystemExit(main())
