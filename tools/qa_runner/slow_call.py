"""Two people with slow devices call each other: does the call come about, and after how long?

Each has an agent on a home of its own, in a network of its own; relays stand between them and nothing else is reachable.
Each gets only so much processor (a cgroup). Both start, and one calls the other after a while, with a backlog of messages
from other people still coming in, or while the one who answers stands still for some seconds.

Two people to choose from: `patient` presses once and waits; `impatient` presses "Rejoin" 5 s after the app offers it, and
hangs up and calls again when nothing comes for 20 s. The other one answers 3 s after it rings and calls back when their
own call has ended.
"""

import argparse
import json
import os
import re
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from tools.qa_runner.private_pair import Hub, Pair, Person, Star
from tools.qa_runner.slow import Slow
from tools.qa_runner.two_places import NODE, Failed, told, until

TABLES = ("ceg_statements", "federation_keys", "ceg_row_names")
AUDIO, AV1 = 0xFF, 0x01
#: Counters of the mesh worth a column, by the Edge's own names.
MESH = {
    "calldir": "mesh_advertise_first",
    "mlsput": "mls_row_put",
    "young": "mesh_readvertise_ids_young",
    "passes": "mesh_readvertise_pass",
    "rewind": "mesh_advertise_rewind",
    "first": "mesh_advertise_ids_first_sync",
    "notreq": "mesh_advertise_not_required",
    "busygate": "mesh_driver_walk_gate_busy",
    "admitted": "mesh_row_admitted",
    "received": "mesh_row_received",
    "reask": "mesh_advertise_reask_asked",
    "withheld": "mesh_advertise_withheld",
    "waiting": "mesh_advertise_waiting",
    "idle_fetch": "mesh_disclosure_fetch_no_bulk_link",
}


class Relay(Hub):
    """One of several relays in the hub's network, each on a port of its own."""

    def __init__(self, out: Path, server: str, number: int) -> None:
        super().__init__(out, server)
        self.number, self.port = number, 4242 if number == 1 else 4300 + 10 * number
        self.api = 4243 if number == 1 else self.port + 1
        self.dir = out / f"relay-{number}"
        self.dir.mkdir(parents=True, exist_ok=True)

    def start(self, environ: Dict[str, str]) -> None:
        if self.number == 1:
            super().start(environ)
            return
        env = {**environ, "HOME": str(self.dir), "PYTHONPATH": f"{self.server}:{environ.get('SITE', '')}", "CIRIS_HOME": str(self.dir / "home")}
        command = [sys.executable, "-m", "ciris_server", "--home", str(self.dir / "home"), "--key-id", f"relay{self.number}"]
        command += ["--listen", f"0.0.0.0:{self.port}", "--bootstrap", "10.77.1.3:4242"]
        with open(self.dir / "node.txt", "wb") as output:
            self.process = subprocess.Popen(["ip", "netns", "exec", self.network, *command], env=env, cwd=self.dir, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)


def frame(codec: int, payload: bytes) -> bytes:
    return struct.pack(">BBBBB", 1, codec, 0, 0, 0) + payload


class App:
    """What one person's app does around a call."""

    def __init__(self, story: "SlowCall", place: Person, room: str) -> None:
        self.story, self.place, self.room = story, place, room
        self.pool = ThreadPoolExecutor(6, initializer=place._enter)
        self.lock = threading.Lock()
        self.stop_talking = threading.Event()
        self.call = ""
        self.in_call = False
        self.heard: List[float] = []  # when a sound of the other's arrived
        self.pressed: List[float] = []
        self.ended = ""
        self.stranded_at = 0.0
        self.quit = threading.Event()

    def _url(self, tail: str) -> str:
        return f"{NODE}/v1/chat/{urllib.parse.quote(self.room, safe='')}/{tail}"

    def ask(self, method: str, url: str, body: Any = None, seconds: float = 90.0) -> Tuple[int, Any]:
        def go() -> Tuple[int, Any]:
            r = httpx.request(method, url, json=body, headers={"Authorization": f"Bearer {self.place.token}"}, timeout=seconds)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, r.text

        try:
            return self.pool.submit(go).result()
        except httpx.HTTPError as exc:
            return 0, type(exc).__name__

    def note(self, words: str) -> None:
        self.story.note(self.place.name, words)

    # -- the call ---------------------------------------------------------

    def press(self, alert: Optional[str], why: str) -> bool:
        """Join or open the room's call, as the button does."""
        self.pressed.append(time.monotonic())
        self.note(f"presses {why}")
        t0 = time.monotonic()
        body: Dict[str, Any] = {"video": True, "relay": True, "shows": [{"codec": "av1"}]}
        if alert:
            body["alert"] = alert
        status, a = self.ask("POST", self._url("call"), body)
        if status != 200 or not isinstance(a, dict):
            self.note(f"   the call was refused: {status} {str(a)[:160]}")
            return False
        doc = a.get("data") or a
        with self.lock:
            self.call, self.in_call, self.ended, self.stranded_at = str(doc.get("call_id")), True, "", 0.0
        self.note(f"   in call {self.call[4:12]} after {time.monotonic() - t0:.1f} s (opened: {doc.get('opened')}, attendees {len(doc.get('attendees') or [])})")
        path = f"{doc.get('frames_socket') or urllib.parse.urlparse(self._url('call/frames')).path}?ticket={doc.get('frames_ticket')}"
        self.stop_talking = threading.Event()
        self.pool.submit(self._talk, path, self.call, self.stop_talking)
        return True

    def hang_up(self, why: str) -> None:
        self.note(f"hangs up ({why})")
        self.stop_talking.set()
        with self.lock:
            self.in_call = False
        self.ask("DELETE", self._url("call"))

    def _talk(self, path: str, call: str, stop: threading.Event) -> None:
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect

        try:
            ws = connect(f"ws://127.0.0.1:4243{path}", additional_headers={"Authorization": f"Bearer {self.place.token}"}, open_timeout=20, max_size=None)
        except Exception as exc:  # noqa: BLE001
            self.note(f"   the socket did not open: {type(exc).__name__}: {str(exc)[:120]}")
            return
        sound, picture = frame(AUDIO, os.urandom(80)), frame(AV1, os.urandom(2000))
        ready, n, next_at, first = False, 0, time.monotonic(), True
        try:
            while not stop.is_set() and not self.quit.is_set():
                now = time.monotonic()
                if ready and now >= next_at:
                    ws.send(sound)
                    if n % 10 == 0:
                        ws.send(picture)
                    n, next_at = n + 1, max(next_at + 0.04, now)
                try:
                    msg = ws.recv(timeout=0.02)
                except TimeoutError:
                    continue
                if isinstance(msg, (bytes, bytearray)):
                    if msg[1] == AUDIO:
                        if first:
                            self.note(f"   HEARS the other in call {call[4:12]}")
                            first = False
                        self.heard.append(time.monotonic())
                    continue
                ready = self._event(json.loads(msg), call, stop) or ready
        except ConnectionClosed as exc:
            self.note(f"   the socket closed: {str(exc)[:100]}")
        except Exception as exc:  # noqa: BLE001
            self.note(f"   the socket broke: {type(exc).__name__}: {str(exc)[:120]}")
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _event(self, e: Dict[str, Any], call: str, stop: threading.Event) -> bool:
        kind = str(e.get("type"))
        if kind in ("ready", "published", "track_published"):
            return True
        if kind in ("video_limits", "in_call", "connecting", "reach", "relay_state", "ringing", "path", "leg_path_changed"):
            return kind == "in_call"
        extra = {k: v for k, v in e.items() if k in ("cause", "why", "reason_id", "ended", "left", "older", "members")}
        if kind == "call_replaced":
            self.note(f"   event call_replaced: goes to {str(e.get('call_id'))[4:12]} ({e.get('why')})")
            stop.set()
            threading.Thread(target=self.press, args=(None, "nothing; the app follows to the other call"), daemon=True).start()
            return False
        if kind == "member_in_other_call":
            self.story.other_call += 1
            self.note('   event member_in_other_call: the screen says "in another call"')
            return False
        if kind == "stranded":
            self.stranded_at = time.monotonic()
            self.note('   event stranded: the app offers "Rejoin"')
            return False
        if kind == "stranded_over":
            self.stranded_at = 0.0
        if kind in ("call_ended", "ended"):
            with self.lock:
                self.in_call, self.ended = False, json.dumps(extra)
            stop.set()
        self.note(f"   event {kind} {json.dumps(extra) if extra else ''}")
        return kind == "leg_up"

    def rings(self) -> bool:
        status, a = self.ask("GET", f"{NODE}/v1/calls/ringing")
        return status == 200 and self.room in json.dumps(a)

    def hears_now(self) -> bool:
        now = time.monotonic()
        return sum(1 for t in self.heard[-200:] if now - t < 2.0) >= 10


class SlowCall(Pair):
    other_call = 0
    t0 = 0.0
    lines: List[str] = []

    def note(self, who: str, words: str) -> None:
        line = f"{time.monotonic() - self.t0:6.1f} s  {who:4} {words}"
        self.lines.append(line)
        print("      " + line, flush=True)

    # -- before ------------------------------------------------------------

    def open_chat(self) -> str:
        one, two = self.people[:2]

        def named(p: Person, other: Person) -> str:
            s, a = p.try_ask("POST", f"{NODE}/v1/chat", {"key_id": other.who}, 90)
            return str((a.get("data") or a).get("community_id") or "") if isinstance(a, dict) else ""

        self.room = until("the first to open the chat", lambda: named(one, two), 120)

        def same() -> bool:
            theirs, mine = named(two, one), named(one, two)
            self.room = mine or self.room
            return bool(mine) and mine == theirs

        until("both to name the same chat", same, 120)
        until("the chat to be ready on both", lambda: all(p.try_ask("GET", self._messages())[0] == 200 for p in (one, two)), 180)
        self.say(f"   both have the chat {self.room[6:14]}")
        return self.room

    def _messages(self, room: str = "") -> str:
        return f"{NODE}/v1/chat/{urllib.parse.quote(room or self.room, safe='')}/messages"

    def groups(self, n: int) -> List[str]:
        """`n` rooms with everybody in them, founded in turn by the two who will call each other."""
        made: List[str] = []
        for i in range(n):
            founder = self.people[i % 2]
            a = founder.ask("POST", f"{NODE}/v1/communities", {"name": f"group {i + 1}"}, 90)
            room = str((a.get("data") or a)["community_id"])
            others = [p for p in self.people if p is not founder]

            def accepts(p: Person) -> None:
                def once() -> bool:
                    a = p.ask("GET", f"{NODE}/v1/self/invites")
                    for inv in a.get("invites") or []:
                        if room in json.dumps(inv):
                            return bool(p.try_ask("POST", f"{NODE}/v1/self/invites/{inv.get('proposal_id')}/accept", {}, 90)[0] < 300)
                    return False

                until(f"{p.name} to accept", once, 180)
                until(f"{p.name} to read the room", lambda: agreed(p) and p.try_ask("GET", self._messages(room))[0] == 200, 180)

            def agreed(newcomer: Person) -> bool:
                """More than half of those in the room have to agree to somebody new, so each says yes to what waits."""
                there = f"{NODE}/v1/chat/{urllib.parse.quote(room, safe='')}/pending"
                for m in self.people:
                    if m is newcomer:
                        continue
                    status, a = m.try_ask("GET", there)
                    listed = (a.get("data") or a) if status == 200 and isinstance(a, dict) else {}
                    for w in listed.get("pending") or listed.get("rows") or []:
                        row = w.get("row") or w.get("row_id") or w.get("id")
                        if w.get("may_voice") and row:
                            m.try_ask("POST", f"{there}/{row}/voice", {}, 60)
                return True

            for p in others:
                until(f"{founder.name} to invite {p.name}", lambda: founder.try_ask("POST", f"{NODE}/v1/communities/{urllib.parse.quote(room, safe='')}/members", {"key_id": p.who}, 90)[0] < 300, 90)
                accepts(p)
            made.append(room)
        self.say(f"   {n} group rooms with {len(self.people)} people each")
        return made

    def writes(self, p: Person, rooms: List[str], n: int, words: str) -> None:
        for i in range(n):
            s, a = p.try_ask("POST", self._messages(rooms[i % len(rooms)]), {"body": f"{words} {i}"}, 120)
            if s >= 300:
                raise Failed(f"{p.name} could not write: {s} {str(a)[:200]}")

    def crossing(self, writer: Person, reader: Person, words: str, seconds: float = 180) -> float:
        t0 = time.monotonic()
        s, a = writer.try_ask("POST", self._messages(), {"body": words}, 120)
        if s >= 300:
            raise Failed(f"{writer.name} could not write: {s} {str(a)[:200]}")
        until(f"'{words}' to arrive", lambda: words in str(reader.try_ask("GET", self._messages())[1]), seconds, 0.3)
        return time.monotonic() - t0

    def add_strangers(self, place: Person, rows: Path) -> None:
        store = place.home / "data" / "ciris_engine.db"
        count = "select count(*) from main.ceg_statements"
        with closing(sqlite3.connect(store)) as db:
            db.execute("attach ? as s", (str(rows),))
            before = db.execute(count).fetchone()[0]
            for table in TABLES:
                there = [r[1] for r in db.execute(f"pragma s.table_info({table})")]
                names = ", ".join(r[1] for r in db.execute(f"pragma main.table_info({table})") if r[1] in there)
                db.execute(f"insert or ignore into main.{table} ({names}) select {names} from s.{table}")
            db.commit()
            after = db.execute(count).fetchone()[0]
            db.execute("pragma wal_checkpoint(truncate)")
        self.say(f"{place.name}: {before} rows, with the strangers' {after}")

    # -- the counters ------------------------------------------------------

    def sample(self, stop: threading.Event, every: float = 5.0) -> None:
        def one(p: Person, pool: ThreadPoolExecutor) -> Dict[str, float]:
            def go() -> Dict[str, Any]:
                r = httpx.get(f"{NODE}/v1/federation/metrics", headers={"Authorization": f"Bearer {p.token}"}, timeout=60)
                return dict(r.json().get("data") or r.json())

            try:
                d = pool.submit(go).result()
            except (httpx.HTTPError, ValueError, KeyError):
                return {}
            m = d.get("metrics_totals") or {}
            out = {k: float(m.get(v) or 0) for k, v in MESH.items()}
            out["gathers"] = float((d.get("persist_ask") or {}).get("seat_gathers") or 0)
            return out

        pools = {p.name: ThreadPoolExecutor(1, initializer=p._enter) for p in self.people[:2]}
        last: Dict[str, Tuple[float, float, Dict[str, float]]] = {}
        while not stop.wait(every):
            for p in self.people[:2]:
                now, cpu, got = time.monotonic(), self.slow[p.name].used(), one(p, pools[p.name])
                if p.name in last and got and last[p.name][2]:
                    t, c, before = last[p.name]
                    row = {k: round(got[k] - before.get(k, 0)) for k in got}
                    self.samples.append({"t": round(now - self.t0, 1), "who": p.name, "cores": round((cpu - c) / (now - t), 2), "s": round(now - t, 1), **row})
                if got:
                    last[p.name] = (now, cpu, got)

    def table(self, title: str) -> None:
        keys = ["cores", "gathers", *MESH]
        self.say(title)
        print("        t   who  " + " ".join(f"{k:>9}" for k in keys), flush=True)
        for r in self.samples:
            print(f"   {r['t']:7.1f} {r['who']:>4}  " + " ".join(f"{r.get(k, 0):>9}" for k in keys), flush=True)

    # -- the story ---------------------------------------------------------

    def tell_it(self, args: argparse.Namespace) -> None:
        self.lines, self.samples = [], []
        self.caller_first = args.caller_first
        self.slow = {p.name: Slow(p.name) for p in self.people}
        everybody = self.people
        one, two = everybody[:2]
        for p in everybody:
            p.start()
        with ThreadPoolExecutor(len(everybody)) as all_of_them:
            list(all_of_them.map(lambda p: self.settle(p, False, False), everybody))
            for p in everybody:
                self.takes_code(p, True)
            began = time.monotonic()
            seen = list(all_of_them.map(lambda p: self.meets(p, False, 180, began), everybody))
        if not all(len(s) == len(everybody) - 1 for s in seen):
            raise Failed(f"not everybody is everybody's contact: {seen}")
        self.open_chat()
        rooms: List[str] = []
        if args.rooms:
            rooms = self.groups(args.rooms)
            for p in everybody:
                self.writes(p, rooms, 3 * len(rooms), f"from {p.name}")
        if args.second:  # the caller's other device, which takes no part
            spare = self.spare
            self._added(spare, one)
            until("the second device to have the chat", lambda: spare.try_ask("GET", self._messages())[0] == 200, 180)
            for room in rooms:
                until("the second device to have the rooms", lambda: spare.try_ask("GET", self._messages(room))[0] == 200, 300)
            if args.second == "off":
                spare.stop()
            self.say(f"   {one.name} has a second device, and it is {args.second}")
        self.say(f"new and quick: a message crosses in {self.crossing(one, two, 'hello two'):.1f} s, back in {self.crossing(two, one, 'hello one'):.1f} s")
        self.t0 = time.monotonic()
        self.a_call("new stores, quick devices", "patient", 60)
        for p in (one, two):
            p.stop()
        if args.rows:
            for p in (one, two):
                self.add_strangers(p, args.rows)
        if args.settle:  # once quickly, so that the store's own upgrade and first walk are through
            for p in (one, two):
                p.start()
            for p in (one, two):
                p.up()
                p.login()
            time.sleep(args.settle)
            for p in (one, two):
                p.stop()
        for n in range(args.rounds):
            if args.backlog and rooms and len(everybody) > 2:
                others = everybody[2:]
                with ThreadPoolExecutor(len(others)) as all_others:
                    list(all_others.map(lambda p: self.writes(p, rooms, args.backlog // len(others), f"while you were away {n + 1}, {p.name}"), others))
                self.say(f"while the two were away, {args.backlog} messages were written in {len(rooms)} rooms")
            self.a_slow_round(args, n + 1)

    def a_slow_round(self, args: argparse.Namespace, n: int) -> None:
        both_of_them = self.people[:2]
        one, two = both_of_them
        for p in both_of_them:
            p.start()
            self.slow[p.name].holds(p.process.pid)  # type: ignore[union-attr]
            self.slow[p.name].cores(args.cores)
        began = time.monotonic()
        with ThreadPoolExecutor(2) as both:
            list(both.map(lambda p: (p.up(), p.login()), both_of_them))
        self.samples, self.lines, self.other_call = [], [], 0
        self.t0 = time.monotonic()
        self.say(f"both answer {self.t0 - began:.0f} s after their start")
        stop = threading.Event()
        sampler = threading.Thread(target=self.sample, args=(stop,), daemon=True)
        sampler.start()
        self.say(f"round {n}: {args.cores} processors each; the call comes after {args.wait:.0f} s")
        time.sleep(max(args.wait - 1, 1))
        self.hang = args.hang
        what = f"used stores, slow devices, {args.wait:.0f} s after the start" if args.rows else f"{args.wait:.0f} s after the start"
        what += f", standing still for {args.hang:.0f} s after the answer" if args.hang else ""
        connected = self.a_call(f"round {n}: {what} ({args.how})", args.how, args.seconds)
        self.hang = 0.0
        if args.messages:
            for w, r in ((one, two), (two, one)):
                try:
                    self.say(f"a message from {w.name} crosses in {self.crossing(w, r, f'round {n} from {w.name}'):.1f} s")
                except Failed as exc:
                    self.say(f"a message from {w.name}: {exc}")
        stop.set()
        sampler.join(30)
        self.table(f"round {n}, per 5 s (connected: {connected})")
        for p in both_of_them:
            self.slow[p.name].cores(0)
            p.stop()

    hang = 0.0
    caller_first = False

    def stands_still(self, p: Person, seconds: float) -> None:
        """The whole process stops for a while, as a phone does that has too much to do."""
        pid = p.process.pid  # type: ignore[union-attr]

        def go() -> None:
            os.kill(pid, signal.SIGSTOP)
            self.note(p.name, f"stands still for {seconds:.0f} s")
            time.sleep(seconds)
            os.kill(pid, signal.SIGCONT)
            self.note(p.name, "goes on")

        threading.Thread(target=go, daemon=True).start()

    def a_call(self, name: str, how: str, seconds: float) -> bool:
        one, two = self.people[:2]
        a, b = App(self, one, self.room), App(self, two, self.room)
        t0 = time.monotonic()
        base = self.t0
        self.other_call = 0
        a.press("ring", "call")
        answered = 0.0
        good_since = 0.0
        connected_at = 0.0
        rang_at = 0.0
        while time.monotonic() - t0 < seconds:
            time.sleep(0.25)
            now = time.monotonic()
            if a.hears_now() and b.hears_now():
                good_since = good_since or now
                connected_at = connected_at or now
                if now - good_since > 5:
                    break
                continue
            good_since = 0.0
            # The other one: answers what rings, and calls back 5 s after their call has ended.
            if not b.in_call:
                if b.rings():
                    rang_at = rang_at or now
                    if now - rang_at >= 3:
                        b.press(None, "answer")
                        if self.hang and not answered:
                            self.stands_still(two, self.hang)
                        answered, rang_at = answered or now, 0.0
                elif b.ended and now - b.pressed[-1] > 5 and how == "impatient" and "replaced" not in b.ended:
                    b.press("ring", "call back")
            if how == "impatient" and a.in_call:
                if a.stranded_at and now - a.stranded_at >= 4.7:
                    a.hang_up("Rejoin")
                    a.press("ring", "Rejoin")
                elif now - a.pressed[-1] > 20 and answered:
                    a.hang_up("nothing comes")
                    time.sleep(3)
                    a.press("ring", "call again")
            elif how == "impatient" and not a.in_call and now - a.pressed[-1] > 5:
                a.press("ring", "call again")
        for p in self.people:
            how_it_ended = p.process.poll() if p.process is not None else None
            if how_it_ended is not None:
                self.check(f"{name}: the process of {p.name} is alive", False, f"it ended with {how_it_ended}, see {p.output}")
                for line in p.output.read_text(encoding="utf-8", errors="replace").splitlines()[-45:]:
                    print("        | " + re.sub(r"\x1b\[[0-9;]*m", "", line)[:260], flush=True)
        took = connected_at - t0 if connected_at else 0.0
        ok = good_since > 0
        after = f", {connected_at - answered:.1f} s after the answer" if answered and connected_at else ""
        self.check(f"{name}: they hear each other", ok, (f"after {took:.1f} s{after}" if ok else f"not within {seconds:.0f} s") + f"; pressed {len(a.pressed)} and {len(b.pressed)} times; \"in another call\" {self.other_call} times")
        self.results.append({"name": name, "ok": ok, "took": round(took, 1), "after_answer": round(connected_at - answered, 1) if answered and connected_at else None, "pressed": [len(a.pressed), len(b.pressed)], "other_call": self.other_call})
        # The caller last, unless asked: up to 0.7.10 a caller who hung up first, started the app anew and called again
        # within ten minutes sat alone in the old call, and nobody's phone rang .
        for x in (a, b) if self.caller_first else (b, a):
            x.quit.set()
            if x.in_call:
                x.hang_up("the test is over")
                time.sleep(1.5)
            x.pool.shutdown(wait=False)
        _ = base
        return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--rows", type=Path, help="the strangers' rows (a store)")
    parser.add_argument("--cores", type=float, default=1.0, help="processors for each device")
    parser.add_argument("--wait", type=float, default=60.0, help="seconds between the start and the call")
    parser.add_argument("--seconds", type=float, default=180.0, help="how long they try")
    parser.add_argument("--how", choices=["patient", "impatient"], default="patient")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--settle", type=float, default=0.0, help="run once quickly with the rows for so long before the slow rounds")
    parser.add_argument("--hang", type=float, default=0.0, help="the one who answers stands still for so long right after the answer")
    parser.add_argument("--caller-first", action="store_true", help="after each call the caller hangs up first (then both start anew)")
    parser.add_argument("--messages", action="store_true", help="also time a message each way after the call")
    parser.add_argument("--relays", type=int, default=1, choices=[1, 2, 3])
    parser.add_argument("--people", type=int, default=2, choices=[2, 3, 4], help="the two who call each other, and others who are quick")
    parser.add_argument("--rooms", type=int, default=0, help="group rooms with everybody in them")
    parser.add_argument("--second", choices=["on", "off"], default="", help="the caller has another device, which takes no part")
    parser.add_argument("--backlog", type=int, default=0, help="messages the others write in them while the two are away")
    args = parser.parse_args()
    if args.rows and [n for n in os.listdir("/sys/class/net") if n != "lo" and open(f"/sys/class/net/{n}/operstate").read().strip() == "up"]:
        parser.error("this machine is on a network; run it with --network none")
    out = args.out.resolve()
    Slow.prepare()
    new = (Path(args.new[0]), args.new[1])
    places = [Person(n, out, new) for n in range(1, args.people + 1 + bool(args.second))]
    people = places[: args.people]
    relays = [Relay(out, args.new[1], n) for n in range(1, args.relays + 1)]
    with Star(places) as networks:  # type: ignore[arg-type]
        try:
            environ = dict(os.environ)
            for r in relays:
                r.start(environ)
            for n, p in enumerate(places, 1):
                p.also["CIRIS_MAIL_FORWARDERS"] = relays[0].key
                p.dials = ",".join(f"10.77.{n}.3:{r.port}" for r in relays)
            story = SlowCall(people[0], people[1], networks)
            story.people, story.spare, story.results = people, places[-1], []  # type: ignore[attr-defined]
            rc = told(story, lambda: story.tell_it(args), out)
            (out / "results.json").write_text(json.dumps(story.results, indent=1))
            return rc
        finally:
            for r in relays:
                r.stop()


if __name__ == "__main__":
    sys.exit(main())
