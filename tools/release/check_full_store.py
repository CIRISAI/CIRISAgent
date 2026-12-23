#!/usr/bin/env python3
"""Does CIRIS stay quick, and go quiet, on a store the size of a used one?

A new install holds a few dozen rows, and everything is quick on it whatever it costs per row. A phone in use since
3.0.1 holds about 14,000: nearly all of them other people's public identity rows, which releases 3.0.1 to 3.0.8
copied to everybody, and its owner's own messages on top. On 3.1.0 (server 0.7.6) such a phone took 10 to 30 s for a
list and kept more than one processor busy, also in the background. The check that should have said so read a store
of 80 messages.

One account in a home of its own, read four times:

  small     9 rooms with 10 messages each
  messages  the same rooms, 8 of them with 250 messages each
  first     that store with the strangers' rows in it, at its first start with them
  again     the same, at the start after that (what every later start finds)

and, with --old-python, a second home that the RELEASED version made and used, with the strangers' rows in it:

  updated   opened by this version for the first time, which brings the store itself up to date
  after     the start after that

Each list is held against its own time on the small store, so a slow machine does not fail it and a fast one does not
hide a cost that grows with the store. The room that is read has the same 10 messages throughout: a room with 250 takes
longer because its answer is longer, so that one is told and not judged. After a start the node must go quiet.

IT REFUSES TO RUN ON A NETWORK. A node offers other nodes the rows it holds, and these are made up. Run it in a
network namespace of its own or in a container without a network; the workflow (full-store.yml) does the first.

WHAT THIS DOES NOT SHOW: a phone's processor; the background, which a desktop does not have; and the exchange with the
serve nodes, which goes through the store too.

  python tools/release/check_full_store.py --pack <store made by strangers_store.rs> --rows <rows.db>
  python tools/release/check_full_store.py --work <empty dir> --rows <rows.db> --report <json> [--old-python <python>]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import statistics
import sys
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import psutil  # noqa: E402

from tools.qa_runner.harness_reads_check import LISTS, Read, _get, read_six_at_once  # noqa: E402
from tools.release.check_node_key_survives import (  # noqa: E402
    NODE,
    PASSWORD,
    PORT,
    USER,
    Agent,
    CheckFailed,
    _claim_and_set_up,
)

ROOMS = 9  # the first keeps its few messages, and is the one that is read
FEW, MANY = 10, 250  # messages in a room
READS = 7  # of each list, one at a time; the middle one counts
TOGETHER_S = 15.0
#: A read may take twice its time on the small store, or this many ms more.
MORE_MS = 50.0
#: The node is quiet when it uses less than this many processors over a window.
QUIET_CORES = 0.10
WINDOW_S = 10.0
#: Seconds after a start in which it must have gone quiet: at the first start with the rows, and at every later one.
FIRST_QUIET_S, QUIET_S = 300.0, 60.0
#: Where a node keeps other people's public identity rows. NOT `ceg_changes`: the store's own triggers write it, one
#: number for each row that goes in, and a copied one runs ahead of the store's counter. A later update of the store
#: then stops at the same number twice, which no real store has.
TABLES = ("ceg_statements", "federation_keys", "ceg_row_names")


@dataclass
class Reading:
    """What one stage took. Times are the middle one, in ms."""

    stage: str
    rows: int
    lists: Dict[str, float] = field(default_factory=dict)
    six_at_once: float = 0.0
    slowest_of_six: float = 0.0
    write: float = 0.0
    long_room: float = 0.0  # the messages of a room that has many; not judged
    quiet_after_s: Optional[float] = None
    cores: float = 0.0


def allowed(small_ms: float, more_ms: float = MORE_MS) -> float:
    return max(2 * small_ms, small_ms + more_ms)


def judge(
    small: Reading, big: Reading, quiet_s: Optional[float], times: bool = True, more_ms: float = MORE_MS
) -> List[str]:
    """What is wrong with `big`. `quiet_s`: how long after its start it may be busy; None when nothing was started.
    `times`: whether its reads and writes are held against the small store's, with `more_ms` to spare."""
    wrong = []
    if times:
        pairs = [(name, small.lists.get(name), ms) for name, ms in big.lists.items()]
        pairs += [("six at once", small.six_at_once, big.six_at_once), ("a message sent", small.write, big.write)]
        for name, before, after in pairs:
            if not before:
                wrong.append(f"{big.stage}: {name} was not read on the small store, so there is nothing to compare")
            elif after > allowed(before, more_ms):
                wrong.append(
                    f"{big.stage}: {name} took {after:.0f} ms; {before:.0f} ms on the small store, "
                    f"ceiling {allowed(before, more_ms):.0f}"
                )
    if quiet_s is not None and (big.quiet_after_s is None or big.quiet_after_s > quiet_s):
        said = "never" if big.quiet_after_s is None else f"{big.quiet_after_s:.0f} s"
        wrong.append(f"{big.stage}: quiet after: {said} (ceiling {quiet_s:.0f} s; {big.cores:.2f} processors at the end)")
    return wrong


def _columns(db: sqlite3.Connection, schema: str, table: str) -> List[str]:
    return [r[1] for r in db.execute(f"pragma {schema}.table_info({table})")]


def _copy(db: sqlite3.Connection, table: str) -> None:
    """`table` from the attached store `s` into the main one, by the columns both have."""
    there = _columns(db, "s", table)
    names = ", ".join(c for c in _columns(db, "main", table) if c in there)
    db.execute(f"insert or ignore into main.{table} ({names}) select {names} from s.{table}")  # nosec B608


def pack(made: Path, rows: Path) -> int:
    """Only the strangers' rows of a whole store, in a file of their own. How many statements it holds."""
    rows.unlink(missing_ok=True)
    with closing(sqlite3.connect(rows)) as db:
        db.execute("attach ? as s", (str(made),))
        for table in TABLES:
            db.execute(db.execute("select sql from s.sqlite_master where type='table' and name=?", (table,)).fetchone()[0])
            _copy(db, table)
        db.commit()
        return int(db.execute("select count(*) from main.ceg_statements").fetchone()[0])


def add_rows(store: Path, rows: Path) -> Tuple[int, int]:
    """The strangers' rows into a stopped agent's store. (statements before, statements after)"""
    count = "select count(*) from main.ceg_statements"
    with closing(sqlite3.connect(store)) as db:
        db.execute("attach ? as s", (str(rows),))
        before = db.execute(count).fetchone()[0]
        for table in TABLES:
            _copy(db, table)
        db.commit()
        after = db.execute(count).fetchone()[0]
        db.execute("pragma wal_checkpoint(truncate)")
    return int(before), int(after)


def on_a_network() -> List[str]:
    """The network interfaces that are up, beside the machine's own loopback."""
    return sorted(name for name, state in psutil.net_if_stats().items() if state.isup and name != "lo")


def processor_seconds(pid: int) -> Callable[[], float]:
    """How to ask a process on this machine for the processor time it has used."""
    process = psutil.Process(pid)

    def used() -> float:
        t = process.cpu_times()
        return float(t.user + t.system)

    return used


class Account:
    """The signed-in owner of the agent under test. `used` says how much processor time the agent has used."""

    def __init__(self, used: Callable[[], float]) -> None:
        r = httpx.post(f"{NODE}/v1/auth/login", json={"username": USER, "password": PASSWORD}, timeout=120)
        doc = r.json()
        self.token = str(doc.get("access_token") or doc["data"]["access_token"])
        self.used = used

    def _post(self, path: str, body: Dict[str, str]) -> Tuple[Dict[str, str], float]:
        t0 = time.monotonic()
        try:
            r = httpx.post(NODE + path, json=body, headers={"Authorization": f"Bearer {self.token}"}, timeout=120)
        except httpx.HTTPError as exc:
            raise CheckFailed(f"POST {path}: {type(exc).__name__} after {time.monotonic() - t0:.0f} s") from exc
        ms = (time.monotonic() - t0) * 1000
        if r.status_code not in (200, 201):
            raise CheckFailed(f"POST {path}: HTTP {r.status_code}: {r.text[:200]}")
        doc = r.json()
        return doc.get("data", doc), ms

    def new_room(self, name: str) -> str:
        return self._post("/v1/communities", {"name": name})[0]["community_id"]

    def write(self, rooms: List[str], each: int) -> None:
        for n in range(each):
            for room in rooms:
                self._post(f"/v1/chat/{room}/messages", {"body": f"message {n + 1} " + "word " * 12})

    def rows(self) -> int:
        r = httpx.get(f"{NODE}/v1/federation/metrics", headers={"Authorization": f"Bearer {self.token}"}, timeout=120)
        doc = r.json()
        return int(doc.get("data", doc).get("persist_ask", {}).get("scan_rows") or 0)

    def cores(self, seconds: float) -> float:
        c0, t0 = self.used(), time.monotonic()
        time.sleep(seconds)
        return (self.used() - c0) / (time.monotonic() - t0)

    def quiet_after(self, limit_s: float, quiet: float = QUIET_CORES) -> Tuple[Optional[float], float]:
        """Seconds until the first quiet window begins (None: none in `limit_s`), and what the last window used."""
        t0, cores = time.monotonic(), 0.0
        while time.monotonic() - t0 < limit_s:
            began = time.monotonic() - t0
            cores = self.cores(WINDOW_S)
            if cores < quiet:
                return began, cores
        return None, cores

    def read(self, stage: str, rooms: List[str], quiet: Tuple[Optional[float], float] = (None, 0.0)) -> Reading:
        got = Reading(stage, self.rows(), quiet_after_s=quiet[0], cores=quiet[1])
        named = [(p, [p]) for p in (*LISTS, "/v1/setup/owned-nodes")]
        named += [("a room", [f"/v1/communities/{r}" for r in rooms])]
        named += [("a room's messages", [f"/v1/chat/{rooms[0]}/messages"])]
        for name, paths in named:
            got.lists[name] = _middle([_get(NODE, paths[n % len(paths)], self.token) for n in range(READS)])
        together = read_six_at_once(NODE, self.token, [p for _, paths in named for p in paths], TOGETHER_S)
        got.six_at_once, got.slowest_of_six = _middle(together), max(r.ms for r in together)
        got.long_room = _middle([_get(NODE, f"/v1/chat/{rooms[1]}/messages", self.token) for _ in range(READS)])
        others = rooms[1:]
        got.write = statistics.median(
            self._post(f"/v1/chat/{others[n % len(others)]}/messages", {"body": f"timed {n}"})[1] for n in range(READS)
        )
        print(show(got), flush=True)
        return got


def _middle(reads: List[Read]) -> float:
    bad = [r for r in reads if r.status != 200]
    if bad or not reads:
        raise CheckFailed(f"{len(bad)} of {len(reads)} reads were not answered" + (f", first {bad[0]}" if bad else ""))
    return statistics.median(r.ms for r in reads)


def show(r: Reading) -> str:
    lists = ", ".join(f"{name.rsplit('/', 1)[-1]} {ms:.0f}" for name, ms in r.lists.items())
    quiet = "" if not r.cores else f"; quiet after {'never' if r.quiet_after_s is None else f'{r.quiet_after_s:.0f} s'}"
    return (
        f"{r.stage}: {r.rows} rows | ms: {lists} | six at once {r.six_at_once:.0f}, slowest {r.slowest_of_six:.0f} | "
        f"a message sent {r.write:.0f} | a long room {r.long_room:.0f}{quiet}"
    )


def check(work: Path, rows_db: Path) -> Tuple[List[Reading], List[str]]:
    network = on_a_network()
    if network:
        raise CheckFailed(f"this machine is on a network ({', '.join(network)}): the made-up rows could reach other nodes")
    if work.exists() and any(work.iterdir()):
        raise CheckFailed(f"{work} is not empty; this check only runs in a home of its own")
    home = work / "home"
    home.mkdir(parents=True)
    # Started in `work`: the agent keeps some of its keys in the folder it is started from, not in its home.
    argv = [sys.executable, str(ROOT / "main.py"), "--adapter", "api", "--mock-llm", "--port", str(PORT)]
    limit = {"CIRIS_API_RATE_LIMIT_PER_MINUTE": "100000"}

    agent = Agent(argv, work, home, work / "start1.log", limit)
    try:
        agent.identity()
        agent.wait_started()
        asyncio.run(_claim_and_set_up(home))
        time.sleep(20)
        owner = Account(processor_seconds(agent.proc.pid))
        rooms = [owner.new_room(f"room {n + 1}") for n in range(ROOMS)]
        owner.write(rooms, FEW)
        small = owner.read("small", rooms, owner.quiet_after(QUIET_S))
        owner.write(rooms[1:], MANY - FEW)
        messages = owner.read("messages", rooms, owner.quiet_after(QUIET_S))
    finally:
        agent.stop()
    before, after = add_rows(home / "data" / "ciris_engine.db", rows_db)
    print(f"the strangers' rows are in: {before} statements, now {after}", flush=True)
    if after - before < 10_000:
        raise CheckFailed(f"only {after - before} statements of strangers went in: that is no full store")

    started = []
    for n, (stage, limit_s) in enumerate((("first", FIRST_QUIET_S), ("again", FIRST_QUIET_S)), 2):
        agent = Agent(argv, work, home, work / f"start{n}.log", limit)
        try:
            agent.identity()
            owner = Account(processor_seconds(agent.proc.pid))
            started.append(owner.read(stage, rooms, owner.quiet_after(limit_s)))
        finally:
            agent.stop()
    first, again = started
    wrong = judge(small, messages, None) + judge(small, first, FIRST_QUIET_S, times=False) + judge(small, again, QUIET_S)
    return [small, messages, first, again], wrong


def check_update(work: Path, rows_db: Path, old_python: Path, small: Reading) -> Tuple[List[Reading], List[str]]:
    """A full store that the released version made, opened by this one: does it come up, and is it as quick?"""
    home = work / "home"
    home.mkdir(parents=True)
    args = ["--adapter", "api", "--mock-llm", "--port", str(PORT)]
    limit = {"CIRIS_API_RATE_LIMIT_PER_MINUTE": "100000"}
    agent = Agent([str(old_python), "-m", "main", *args], work, home, work / "start1.log", limit)
    try:
        agent.identity()
        agent.wait_started()
        asyncio.run(_claim_and_set_up(home))
        time.sleep(20)
        owner = Account(processor_seconds(agent.proc.pid))
        rooms = [owner.new_room(f"room {n + 1}") for n in range(ROOMS)]
        owner.write(rooms, FEW)
    finally:
        agent.stop()
    before, after = add_rows(home / "data" / "ciris_engine.db", rows_db)
    print(f"the released version's store: {before} statements, now {after}", flush=True)

    new = [sys.executable, str(ROOT / "main.py"), *args]
    readings: List[Reading] = []
    wrong: List[str] = []
    for n, (stage, quiet_s) in enumerate((("updated", FIRST_QUIET_S), ("after", QUIET_S)), 2):
        t0 = time.monotonic()
        agent = Agent(new, work, home, work / f"start{n}.log", limit)
        try:
            agent.identity()
            print(f"{stage}: the node answered after {time.monotonic() - t0:.0f} s", flush=True)
            owner = Account(processor_seconds(agent.proc.pid))
            readings.append(owner.read(stage, rooms, owner.quiet_after(FIRST_QUIET_S)))
        except CheckFailed as exc:
            return readings, wrong + [f"{stage}: the released version's full store does not open: {exc}"]
        finally:
            agent.stop()
        wrong += judge(small, readings[-1], quiet_s, times=stage == "after")
    return readings, wrong


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rows", type=Path, required=True, help="the strangers' rows: written with --pack, read without")
    p.add_argument("--pack", type=Path, help="a store made by strangers_store.rs; write its rows to --rows and stop")
    p.add_argument("--work", type=Path, help="an empty or new directory")
    p.add_argument("--report", type=Path, help="where the readings go, as JSON")
    p.add_argument("--old-python", type=Path, help="a python that has the released ciris-agent: its full store is updated too")
    a = p.parse_args()
    if a.pack:
        print(f"{pack(a.pack, a.rows)} statements in {a.rows}")
        return 0
    if not a.work:
        p.error("--work is needed")
    readings: List[Reading] = []
    try:
        readings, wrong = check(a.work.resolve(), a.rows.resolve())
        if a.old_python:
            more, bad = check_update(a.work.resolve() / "updated", a.rows.resolve(), a.old_python.absolute(), readings[0])
            readings, wrong = readings + more, wrong + bad
    except CheckFailed as exc:
        wrong = [str(exc)]
    if a.report:
        a.report.write_text(json.dumps({"readings": [asdict(r) for r in readings], "wrong": wrong}, indent=2) + "\n")
    for w in wrong:
        print(f"::error::{w}")
    if not wrong:
        print("PASS: the lists stay quick and the node goes quiet on a full store")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
