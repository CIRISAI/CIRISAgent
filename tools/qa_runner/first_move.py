"""What it costs an agent of one place to move what it keeps into signed records, and what each write costs from then on.

A home is made with the released version and given as many memories as somebody collects in a long time. Then the new
version starts on it with so much processor and no more (a cgroup). Asked meanwhile: how long the app waits for an answer,
and how long the assistant needs for one. Afterwards: the same small tasks as before the update, and a second start.
"""

import argparse
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from tools.qa_runner.slow import Slow
from tools.qa_runner.two_places import BRAIN, NODE, Networks, Place, Story, told
from tools.qa_runner.versioned import Versioned

WORDS = ("She said that the garden behind the house wants water on Fridays, and that the pears are ripe in September. "
         "He likes to talk about horses, about the boat his father built, and about how the winters used to be. ")


class Move(Story):
    def sizes(self, place: Place) -> Tuple[float, Dict[str, float]]:
        """The size of the store in MB, and of its tables with their indexes."""
        data = place.home / "data"
        total = sum(f.stat().st_size for f in data.glob("ciris_engine.db*")) / 1e6
        tables: Dict[str, float] = {}
        try:
            with closing(sqlite3.connect(f"file:{data}/ciris_engine.db?mode=ro", uri=True)) as store:
                of = {n: t for n, t in store.execute("SELECT name, tbl_name FROM sqlite_master")}
                for name, size in store.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
                    tables[of.get(name, name)] = tables.get(of.get(name, name), 0.0) + size / 1e6
        except sqlite3.Error as exc:
            self.say(f"   sizes of the tables cannot be read: {exc}")
        return total, tables

    def rows(self, place: Place) -> Dict[str, float]:
        """How many rows each table of the store has."""
        with closing(sqlite3.connect(f"file:{place.home}/data/ciris_engine.db?mode=ro", uri=True)) as store:
            names = [n for (n,) in store.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {n: float(store.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]) for n in names}

    def more(self, before: Dict[str, float], after: Dict[str, float], times: int = 1) -> str:
        diff = sorted(((after.get(t, 0) - before.get(t, 0), t) for t in after), reverse=True)
        return ", ".join(f"{t} +{d / times:.1f}" for d, t in diff[:9] if d > 0) or "none"

    def written_down(self, place: Place) -> str:
        """What the place notes of the agent's records: as which agent everything was put, and who owns it."""
        with closing(sqlite3.connect(f"file:{place.home}/data/ciris_engine.db?mode=ro", uri=True)) as store:
            wanted = "SELECT node_id, attributes FROM cirisgraph_nodes WHERE node_id LIKE 'agent_records/%' OR node_id = 'agent/owned'"
            return "; ".join(f"{i} {str(a)[:200]}" for i, a in store.execute(wanted)) or "nothing"

    def grown(self, before: Dict[str, float], after: Dict[str, float]) -> str:
        diff = sorted(((after.get(t, 0) - before.get(t, 0), t) for t in {*before, *after}), reverse=True)
        return ", ".join(f"{t} +{d:.1f}" for d, t in diff[:7] if d > 0.05) or "nothing"

    def timed(self, call: Callable[[], Any]) -> float:
        began = time.monotonic()
        try:
            call()
        except Exception as exc:  # noqa: BLE001 - how long it took is the answer
            self.say(f"   {type(exc).__name__}: {str(exc)[:200]}")
        return time.monotonic() - began

    def idle(self, seconds: float) -> float:
        before = self.slow.used()
        time.sleep(seconds)
        return (self.slow.used() - before) / seconds

    def work(self, place: Place, name: str, writes: int, talks: int) -> None:
        """Small tasks: so many memories stored over the API, and so many questions answered."""
        rest = self.idle(20)
        size, tables = self.sizes(place)
        rows = self.rows(place)
        began, used = time.monotonic(), self.slow.used()
        for i in range(writes):
            place.keeps(f"{name}-{i}", {"content": f"{i} {WORDS}"})
        took = time.monotonic() - began
        time.sleep(5)
        cpu = self.slow.used() - used - rest * (time.monotonic() - began)
        self.say(f"{name}: a memory stored takes {1000 * took / writes:.0f} ms and {1000 * cpu / writes:.0f} ms of processor; rows for one: {self.more(rows, self.rows(place), writes)}")
        rows = self.rows(place)
        began, used, waits = time.monotonic(), self.slow.used(), []
        for i in range(talks):
            waits.append(self.timed(lambda: place.says(f"good morning number {i}")))
        time.sleep(5)
        cpu = self.slow.used() - used - rest * (time.monotonic() - began)
        waits.sort()
        self.say(f"{name}: an answer takes {waits[len(waits) // 2]:.1f} s (longest {waits[-1]:.1f}) and {cpu / talks:.2f} s of processor; idle {rest:.3f} cores")
        after, tables2 = self.sizes(place)
        self.say(f"{name}: rows for one answer: {self.more(rows, self.rows(place), talks)}")
        self.say(f"{name}: the store grew by {after - size:.1f} MB: {self.grown(tables, tables2)}")

    def counters(self, place: Place) -> Dict[str, float]:
        """Every number of the node's metrics, by its path."""
        found: Dict[str, float] = {}

        def walk(value: Any, path: str) -> None:
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, f"{path}.{k}" if path else str(k))
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                found[path] = float(value)

        answer = place.ask("GET", f"{NODE}/v1/federation/metrics")
        walk(answer.get("data") or answer, "")
        return found

    def at_rest(self, place: Place, when: str) -> None:
        """A minute in which nobody does anything: how much processor, and what the node counted in it."""
        before = self.counters(place)
        cores = self.idle(60)
        after = self.counters(place)
        records = self.rows(place).get("local_agent_records", 0)
        moved = sorted(((after[k] - before.get(k, 0.0), k) for k in after), reverse=True)
        self.say(f"at rest, {when}: {cores:.4f} cores, with {records:.0f} records")
        for d, k in moved[:28]:
            if d > 0:
                print(f"         {d:12.0f}  {k}", flush=True)

    def comes_up(self, place: Place, cores: float) -> float:
        place.start()
        self.slow.holds(place.process.pid)  # type: ignore[union-attr]
        self.slow.cores(cores)
        began = time.monotonic()
        place.up()
        place.login()
        up = time.monotonic() - began
        place.at_work()
        self.say(f"answers {up:.1f} s after its start, at work after {time.monotonic() - began:.1f} s, {self.slow.used() - self.at_start:.1f} s of processor")
        return began

    def put_lines(self, place: Place) -> List[str]:
        return [line[-230:] for line in place.said("the agent's records") + place.said("in its records yet")]

    def follow(self, place: Place, began: float, seconds: float) -> bool:
        """Until everything is put, with what the person notices of it."""
        last_used, last_t, waits_b, waits_n, shown = self.slow.used(), time.monotonic(), [], [], 0
        while time.monotonic() - began < seconds:
            waits_b.append(self.timed(lambda: place.ask("GET", f"{BRAIN}/v1/system/health", seconds=30)))
            waits_n.append(self.timed(lambda: place.ask("GET", f"{NODE}/v1/health", seconds=30)))
            now = time.monotonic()
            if now - last_t >= 10:
                used = self.slow.used()
                self.say(f"   {now - began:5.0f} s: {(used - last_used) / (now - last_t):.2f} cores, {self.sizes(place)[0]:7.1f} MB, brain answers in {1000 * max(waits_b):.0f} ms at most, node in {1000 * max(waits_n):.0f}")
                last_used, last_t, waits_b, waits_n, shown = used, now, [], [], shown + 1
                if shown == 2:
                    self.say(f"   meanwhile an answer takes {self.timed(lambda: place.says('how are you?')):.1f} s")
            if self.put_lines(place):
                return True
            time.sleep(1)
        return False

    def tell_it(self, old: Tuple[Path, str], new: Tuple[Path, str], args: argparse.Namespace) -> None:  # type: ignore[override]
        Slow.prepare()
        one, self.slow, self.at_start = self.one, Slow("one"), 0.0
        one.version = old  # type: ignore[attr-defined]
        self.the_first_place(old[0], sys.executable)
        self.slow.holds(one.process.pid)  # type: ignore[union-attr]
        began = time.monotonic()
        for i in range(args.nodes):
            if i % 10 == 0:
                one.keeps(f"user/person-{i}", {"name": f"Person {i}", "learned": WORDS}, "user")
            else:
                one.keeps(f"memory-{i:05d}", {"content": f"{i} {WORDS * (1 + i % 4)}"})
        self.say(f"{args.nodes} memories stored by the released version in {time.monotonic() - began:.0f} s, {len(one.keeps_in_its_store())} nodes are kept")
        self.slow.cores(args.cores)
        self.work(one, "released", 40, 8)
        self.slow.cores(0)
        one.stop()
        size, tables = self.sizes(one)
        rows = self.rows(one)
        self.say(f"the store: {size:.1f} MB")

        one.version = new  # type: ignore[attr-defined]
        self.at_start = self.slow.used()
        began = self.comes_up(one, args.cores)
        done = self.follow(one, began, args.limit)
        self.check(f"{args.nodes} memories are moved on {args.cores} cores", done, f"after {time.monotonic() - began:.0f} s, {self.slow.used() - self.at_start:.0f} s of processor")
        for line in self.put_lines(one):
            self.say(f"   {line}")
        after, tables2 = self.sizes(one)
        self.say(f"the store: {after:.1f} MB, it grew by {after - size:.1f}: {self.grown(tables, tables2)}")
        self.say(f"rows: {self.more(rows, self.rows(one))}")
        self.say(f"written down: {self.written_down(one)}")
        self.work(one, "new", 40, 8)
        self.slow.cores(0)
        one.stop()

        self.at_start = self.slow.used()
        began = self.comes_up(one, args.cores)
        time.sleep(60)
        self.check("a second start moves nothing again", not self.put_lines(one), str(self.put_lines(one))[:300])
        self.say(f"in the first {time.monotonic() - began:.0f} s of the second start: {self.slow.used() - self.at_start:.1f} s of processor")
        self.at_rest(one, "a minute after the second start")
        time.sleep(args.rest)
        self.at_rest(one, f"{(time.monotonic() - began) / 60:.0f} minutes after it")
        errors = [line for line in one.said("ERROR") if "registry" not in line and "trust-root" not in line]
        self.say(f"{len(errors)} errors in the log of the last start; written down: {self.written_down(one)}")
        for line in errors[:6]:
            print("      ", line[:260], flush=True)
        self.slow.cores(0)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--old", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--nodes", type=int, default=2000)
    parser.add_argument("--cores", type=float, default=1.0)
    parser.add_argument("--limit", type=float, default=1200.0)
    parser.add_argument("--rest", type=float, default=480.0, help="seconds between the two looks at a minute of rest")
    args = parser.parse_args()
    out = args.out.resolve()
    one, two = Versioned(1, out), Versioned(2, out)
    with Networks([one, two]) as networks:
        story = Move(one, two, networks)
        return told(story, lambda: story.tell_it((Path(args.old[0]), args.old[1]), (Path(args.new[0]), args.new[1]), args), out)


if __name__ == "__main__":
    sys.exit(main())
