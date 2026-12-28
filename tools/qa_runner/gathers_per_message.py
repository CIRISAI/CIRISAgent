"""How often a quiet device asks who sits in a room when ONE message arrives, and what that grows with (rooms, people).

As slow_call.py, without a slow processor. The devices are quiet before and after; what the counter moved between is
divided by the number of messages.
"""

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

import httpx

from tools.qa_runner.private_pair import Person, Star
from tools.qa_runner.slow_call import Relay, SlowCall
from tools.qa_runner.two_places import NODE, told


class Gathers(SlowCall):
    def counted(self, p: Person) -> Dict[str, float]:
        d: Dict[str, Any] = p.ask("GET", f"{NODE}/v1/federation/metrics")
        d = d.get("data") or d
        ask, mesh = d.get("persist_ask") or {}, d.get("metrics_totals") or {}
        out = {k: float(ask.get(k) or 0) for k in ("seat_gathers", "sets_concluded", "rows_read", "contexts_built", "standings_read")}
        out["admitted"] = float(mesh.get("mesh_row_admitted") or 0)
        out["cpu"] = sum(float(x) for x in open(f"/proc/{p.process.pid}/stat").read().rsplit(")", 1)[1].split()[11:13]) / os.sysconf("SC_CLK_TCK")  # type: ignore[union-attr]
        return out

    def measure(self, title: str, writer: Person, readers: List[Person], room: str, n: int) -> None:
        time.sleep(25)
        idle0 = {p.name: self.counted(p) for p in [writer, *readers]}
        time.sleep(10)
        before = {p.name: self.counted(p) for p in [writer, *readers]}
        for i in range(n):
            self.writes(writer, [room], 1, f"{title} {i}")
            time.sleep(1.0)
        time.sleep(15)
        after = {p.name: self.counted(p) for p in [writer, *readers]}
        for p in [writer, *readers]:
            idle = {k: (before[p.name][k] - idle0[p.name][k]) / 10 for k in before[p.name]}
            got = {k: after[p.name][k] - before[p.name][k] - idle[k] * (n + 15) for k in before[p.name]}
            who = "writes" if p is writer else "reads "
            self.say(f"{title}: {p.name:5} {who} per message: {got['seat_gathers'] / n:6.1f} gathers, {got['sets_concluded'] / n:6.1f} concluded, {got['rows_read'] / n:6.1f} rows read, {got['contexts_built'] / n:5.1f} contexts, {got['standings_read'] / n:5.1f} standings, {got['admitted'] / n:4.1f} admitted, {1000 * got['cpu'] / n:6.0f} ms cpu | idle {idle['seat_gathers']:.1f} gathers/s")

    def tell_it(self, args: argparse.Namespace) -> None:  # type: ignore[override]
        self.lines, self.samples, everybody = [], [], self.people
        for p in everybody:
            p.start()
        with ThreadPoolExecutor(len(everybody)) as all_of_them:
            list(all_of_them.map(lambda p: self.settle(p, False, False), everybody))
            for p in everybody:
                self.takes_code(p, True)
            began = time.monotonic()
            list(all_of_them.map(lambda p: self.meets(p, False, 180, began), everybody))
        self.open_chat()
        one, two = everybody[:2]
        self.measure("the chat of two", two, [one], self.room, 15)
        rooms: List[str] = []
        for want in args.rooms:
            rooms += self.groups(want - len(rooms))
            self.measure(f"{len(rooms)} group room(s) of {len(everybody)}", everybody[-1], everybody[:2], rooms[0], 15)
        self.check("measured", True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2)
    parser.add_argument("--people", type=int, default=4)
    parser.add_argument("--rooms", type=int, nargs="+", default=[1, 4, 8])
    args = parser.parse_args()
    out, new = args.out.resolve(), (Path(args.new[0]), args.new[1])
    people = [Person(n, out, new) for n in range(1, args.people + 1)]
    relay = Relay(out, args.new[1], 1)
    with Star(people) as networks:  # type: ignore[arg-type]
        try:
            relay.start(dict(os.environ))
            for n, p in enumerate(people, 1):
                p.also["CIRIS_MAIL_FORWARDERS"], p.dials = relay.key, f"10.77.{n}.3:4242"
            story = Gathers(people[0], people[1], networks)
            story.people, story.results = people, []
            return told(story, lambda: story.tell_it(args), out)
        finally:
            relay.stop()


if __name__ == "__main__":
    sys.exit(main())
