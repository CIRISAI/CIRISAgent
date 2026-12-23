"""The reads check: what the app reads when Chats opens stays quick on a store with rooms and messages in it.

Chats took 10 to 30 s to load on a phone that had been in use (3.0.13, server 0.7.5): every list read opened the
owner's key and waited behind the mail pass. Server 0.7.6 takes both out of the reads. A first run leaves an empty
store, where every read is quick whatever it does, so this fills one first and then reads the way the app does:

- ALONE: the lists and each room, one after another;
- SIX AT ONCE: as the app does when Chats opens;
- WHILE WRITING: the same reads while messages are being written, which is when a mail pass runs.

Each has a ceiling on its middle and its slowest read. The ceilings are wide: on a shared CI emulator the middle
read was 21 to 47 ms and the slowest 262 ms (run 51134747815), and the released pair on a computer whose key is in
a TPM was over them (middle 734 ms alone, 2,623 ms six at once). Then the node's own log is read: it writes a line for every
request of a second or more, with how often the owner's key was opened meanwhile, and one for every slow mail pass.

WHAT THIS DOES NOT SHOW: how long a phone's secure chip takes to open a key (an emulator's keystore is software), and
a store aged by weeks of use. Server 0.7.6 has no count of key opens outside its slow-request line.

    python -m tools.qa_runner.harness_reads_check --node-url http://127.0.0.1:4243 --report <json> [--home <home>]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from tools.qa_runner import harness_live_probe as probe

ROOMS = 4
MESSAGES = 20
#: Seconds each of the three ways of reading runs.
WINDOW_S = 40.0
#: The ceilings, ms: the middle read and the slowest, in each way of reading.
MIDDLE_MS = 500
SLOWEST_MS = 5000
#: The lists the app reads when Chats opens. Each room adds its own two (the room, and its messages).
LISTS = ("/v1/communities", "/v1/self/invites", "/v1/notes", "/v1/contacts")
#: The reads server 0.7.6 answers without opening the owner's key (CIRISServer, communities.rs `read_mail_unless_busy`).
NO_KEY = re.compile(r"^/v1/(communities(/[^/]+(/invites)?)?|chat/[^/]+/messages|self/invites|notes)$")
ANDROID_PACKAGE = "ai.ciris.mobile.debug"
ANDROID_LOGS = "files/ciris/logs"
SLOW = re.compile(r"request slow .*?method=(\S+) path=\"([^\"]+)\" status=(\d+) took_ms=(\d+).*?owner_key_opens=(\d+)"
                  r"(?: owner_key_open_ms=(\d+))?")
#: A slow read whose time went on opening the owner's key: that much of it, or more. The node's counts are for the
#: whole process over the request, so an open by something else beside the read is in them too; an open that took a
#: quarter of the read is the fault (734 ms of read, about 650 ms of it the key, on server 0.7.5 with a TPM).
KEY_SHARE = 0.25
MAIL = re.compile(r"a slow mail pass total_ms=(\d+) lock_wait_ms=(\d+)")


@dataclass
class Read:
    path: str
    status: int
    ms: float


def _get(node: str, path: str, token: str) -> Read:
    t0 = time.monotonic()
    status, _ = probe._call("GET", f"{node}{path}", None, token, 60)
    return Read(path, status, (time.monotonic() - t0) * 1000)


def fill(node: str, token: str, rooms: int, messages: int) -> Tuple[List[str], List[float], str]:
    """`rooms` private rooms of the owner's own, `messages` in each. (the rooms, each write's ms, what went wrong)"""
    made: List[str] = []
    writes: List[float] = []
    stamp = time.strftime("%H%M%S")
    for i in range(rooms):
        t0 = time.monotonic()
        status, body = probe._call("POST", f"{node}/v1/communities", {"name": f"reads check {stamp} {i + 1}"}, token, 60)
        writes.append((time.monotonic() - t0) * 1000)
        room = probe._data(body, "community_id")
        if status not in (200, 201) or not isinstance(room, str) or not room:
            return made, writes, f"room {i + 1}: {status} {body[:200]}"
        made.append(room)
        for n in range(messages):
            t0 = time.monotonic()
            status, body = probe._call("POST", f"{node}/v1/chat/{room}/messages", {"body": f"message {n + 1} of {messages}"},
                                       token, 60)
            writes.append((time.monotonic() - t0) * 1000)
            if status not in (200, 201):
                return made, writes, f"message {n + 1} in room {i + 1}: {status} {body[:200]}"
    return made, writes, ""


def read_alone(node: str, token: str, paths: List[str], seconds: float) -> List[Read]:
    out: List[Read] = []
    end = time.monotonic() + seconds
    i = 0
    while time.monotonic() < end:
        out.append(_get(node, paths[i % len(paths)], token))
        i += 1
        time.sleep(0.05)
    return out


def read_six_at_once(node: str, token: str, paths: List[str], seconds: float) -> List[Read]:
    out: List[Read] = []
    end = time.monotonic() + seconds
    i = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        while time.monotonic() < end:
            six = [paths[(i + k) % len(paths)] for k in range(6)]
            out.extend(pool.map(lambda p: _get(node, p, token), six))
            i += 6
            time.sleep(0.3)
    return out


def read_while_writing(node: str, token: str, paths: List[str], rooms: List[str], seconds: float) -> Tuple[List[Read], int]:
    """The reads, while another thread writes messages. (the reads, how many messages were written meanwhile)"""
    stop = threading.Event()
    written = [0]

    def write() -> None:
        n = 0
        while not stop.is_set():
            status, _ = probe._call("POST", f"{node}/v1/chat/{rooms[n % len(rooms)]}/messages",
                                    {"body": f"written during the reads, {n + 1}"}, token, 60)
            written[0] += status in (200, 201)
            n += 1
            stop.wait(0.2)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    try:
        return read_alone(node, token, paths, seconds), written[0]
    finally:
        stop.set()
        writer.join(70)


def judge(name: str, reads: List[Read], extra: str = "") -> Tuple[bool, str]:
    """A way of reading passes when every read was answered and its middle and slowest are under the ceilings."""
    if not reads:
        return False, "no read was made"
    refused = [r for r in reads if r.status == 429]
    failed = [r for r in reads if r.status not in (200, 429)]
    answered = [r.ms for r in reads if r.status == 200]
    if failed:
        return False, f"{len(failed)} of {len(reads)} reads were not answered, first {failed[0].path}: {failed[0].status}"
    if len(refused) * 10 > len(reads) or not answered:
        return False, f"{len(refused)} of {len(reads)} reads were refused as too many (429): the reads did not run as meant"
    middle, slowest = statistics.median(answered), max(answered)
    worst = max((r for r in reads if r.status == 200), key=lambda r: r.ms)
    said = (f"{len(answered)} reads: middle {middle:.0f} ms (ceiling {MIDDLE_MS}), slowest {slowest:.0f} ms "
            f"(ceiling {SLOWEST_MS}, {worst.path.split('/')[2] if worst.path.count('/') > 2 else worst.path}){extra}")
    return middle <= MIDDLE_MS and slowest <= SLOWEST_MS, said


def device_log(home: str, serial: str) -> Optional[str]:
    """The agent's log, which carries the node's lines: from the home, or from the phone through adb. None: not read."""
    if serial:
        sdk = Path(os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or "/usr/local/lib/android/sdk")
        try:
            r = subprocess.run([str(sdk / "platform-tools" / "adb"), "-s", serial, "exec-out", "run-as", ANDROID_PACKAGE,
                                "sh", "-c", f"cat {ANDROID_LOGS}/ciris_agent_*.log"], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 and r.stdout else None
    if not home:
        return None
    logs = sorted((Path(home) / "logs").glob("ciris_agent_*.log"))
    try:
        return "".join(p.read_text(encoding="utf-8", errors="replace") for p in logs) if logs else None
    except OSError:
        return None


def _slow_reads(text: str) -> List[Tuple[str, int, int, int]]:
    """(path, took ms, key opens, ms spent opening) of every slow GET among the reads that should open no key."""
    out = []
    for m in SLOW.finditer(text):
        if m.group(1) == "GET" and NO_KEY.match(m.group(2)):
            out.append((m.group(2), int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)))
    return out


def _new(before: str, after: str) -> str:
    return after[len(before):] if after.startswith(before) else after


def judge_log(report: probe.Report, before: Optional[str], quiet: Optional[str], after: Optional[str]) -> None:
    """What the node wrote while the reads ran: its slow requests, and its slow mail passes.

    `quiet` is the log when the reads alone and six at once had ended and no message had been written yet. The node
    counts key opens for the whole process, so during the writes the writes' own opens are in every slow read's line:
    those are said and not judged. Before them nothing of this check's opens the key.
    """
    if before is None or quiet is None or after is None:
        report.add("node_log_read", False, "the agent's log could not be read, so the node's own account is missing")
        return
    alone, writing = _slow_reads(_new(before, quiet)), _slow_reads(_new(quiet, after))
    from_key = [r for r in alone if r[2] > 0 and r[3] >= KEY_SHARE * r[1]]
    said = (f"with nothing being written, the node logged {len(alone)} of these reads as a second or more"
            + (f" (slowest {max(r[1] for r in alone)} ms; the key was opened {sum(r[2] for r in alone)} time(s) "
               f"meanwhile, {sum(r[3] for r in alone)} ms in all)" if alone else ""))
    said += (f"; while messages were written, {len(writing)} (slowest {max(r[1] for r in writing)} ms; "
             f"{sum(r[2] for r in writing)} opens meanwhile, {sum(r[3] for r in writing)} ms in all, the writes' own "
             "among them: not judged)" if writing else "; while messages were written, none")
    report.add("no_read_was_slow_from_opening_the_key", not from_key,
               f"{len(from_key)} read(s) spent a quarter or more of their time on the owner's key: {from_key[:3]}"
               if from_key else said)
    new = _new(before, after)
    passes = [(int(m.group(1)), int(m.group(2))) for m in MAIL.finditer(new)]
    waited = max((p[1] for p in passes), default=0)
    report.add("mail_pass_waits", waited <= SLOWEST_MS,
               f"{len(passes)} slow mail pass(es)" + (f", longest {max(p[0] for p in passes)} ms, longest wait for its "
                                                      f"lock {waited} ms" if passes else ""))


def check(node: str, home: str, serial: str, rooms: int = ROOMS, messages: int = MESSAGES,
          window_s: float = WINDOW_S, session: Optional[Callable[[], str]] = None) -> probe.Report:
    report = probe.Report()
    token = session() if session else ""
    if not session:
        status, body = probe._call("POST", f"{node}/v1/auth/login",
                                   {"username": probe.USERNAME, "password": probe.PASSWORD}, "", 30)
        got = probe._data(body, "access_token")
        token = got if isinstance(got, str) else ""
        if not report.add("signed_in", status == 200 and bool(token), f"{status} as {probe.USERNAME}"):
            return report
    made, writes, wrong = fill(node, token, rooms, messages)
    filled = not wrong and len(made) == rooms
    report.add("store_filled", filled,
               wrong or f"{len(made)} rooms with {messages} messages each; a write took {statistics.median(writes):.0f} ms "
                        f"in the middle, {max(writes):.0f} ms at most (a write opens the owner's key; not judged)")
    if not filled:
        return report
    paths = list(LISTS) + [p for room in made for p in (f"/v1/communities/{room}", f"/v1/chat/{room}/messages")]
    before = device_log(home, serial)
    report.add("reads_alone", *judge("alone", read_alone(node, token, paths, window_s)))
    report.add("reads_six_at_once", *judge("six at once", read_six_at_once(node, token, paths, window_s)))
    time.sleep(2)  # the node writes a slow request's line when it ends
    quiet = device_log(home, serial)
    reads, written = read_while_writing(node, token, paths, made, window_s)
    report.add("reads_while_writing", *judge("while writing", reads, f"; {written} messages written meanwhile"))
    time.sleep(2)
    judge_log(report, before, quiet, device_log(home, serial))
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--node-url", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--home", default="", help="the agent's home, where this machine can read it (desktop, iOS)")
    ap.add_argument("--serial", default="", help="the Android device, whose log is read through adb")
    args = ap.parse_args(argv)
    report = check(args.node_url.rstrip("/"), args.home, args.serial)
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
