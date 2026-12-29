"""Two people end a call, and one of them calls again soon after: does it ring at the other end, and when do they hear each other?

Two devices behind a hub, as through the canonical. The one who calls again hung up first; the other a moment later.
With --second, the first of the two (Ada) has another device, which takes no part: it is off, or on and silent.
"""

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

from tools.qa_runner.private_pair import Hub, Person, Star
from tools.qa_runner.slow import Slow
from tools.qa_runner.slow_call import App, SlowCall
from tools.qa_runner.two_places import Failed, told, until


class CallAgain(SlowCall):
    def talks(self, caller: App, other: App, alert: bool = True) -> None:
        caller.press("ring", "call")
        until("it to ring", other.rings, 60, 0.25)
        other.press(None, "answer")
        until("both to hear each other", lambda: caller.hears_now() and other.hears_now(), 60, 0.25)
        time.sleep(3)

    def once(self, again: Person, other: Person, gap: float, how: str, seconds: float) -> Dict[str, Any]:
        """`again` calls again after `gap` seconds. They hung up first or last, or the other "stays": the app does not leave
        a call because somebody else has, it waits for others to join until the button is pressed."""
        self.t0 = time.monotonic()
        x, y = App(self, again, self.room), App(self, other, self.room)
        self.talks(y, x)
        first, second = (y, x) if how == "last" else (x, y)
        first.hang_up("the talk is over")
        if how != "stays":
            time.sleep(1.5)
            second.hang_up("so is it here")
        time.sleep(gap)
        for app in (x, y):
            app.heard.clear()
        pressed = time.monotonic()
        x.press("ring", "call again")
        rang = heard = 0.0
        rejoins, answered = 0, False
        while time.monotonic() - pressed < seconds:
            now = time.monotonic()
            if not rang and y.rings():
                rang = now - pressed
                y.note("RINGS")
            if rang and not answered and now - pressed - rang > 1.5:
                answered = y.press(None, "answer")
            if x.hears_now() and y.hears_now():
                heard = now - pressed
                break
            if x.stranded_at and now - x.stranded_at >= 2 and x.in_call:
                rejoins += 1
                x.hang_up("Rejoin")
                x.press("ring", "Rejoin")
            time.sleep(0.25)
        for app in (y, x):
            app.quit.set()
            if app.in_call:
                app.hang_up("the test is over")
            app.pool.shutdown(wait=False)
        who = {"last": "who hung up last", "first": "who hung up first", "stays": "while the other is still in the call"}[how]
        name = f"{again.name}, {who}, calls again after {gap:g} s"
        if how != "stays":
            self.check(f"{name}: it rings", bool(rang), f"after {rang:.1f} s" if rang else f"not within {seconds:.0f} s")
        self.check(f"{name}: they hear each other", bool(heard), f"after {heard:.1f} s, {rejoins} times Rejoin")
        time.sleep(25)
        return {"who": "Ada" if again is self.people[0] else "Cleo", "how": how, "gap": gap, "rang": round(rang, 1), "heard": round(heard, 1), "rejoins": rejoins}

    def tell(self, gaps: List[float], seconds: float, second: str) -> None:
        one, two = self.people
        self.results = []
        with ThreadPoolExecutor(2) as both:
            for p in self.people:
                p.start()
            list(both.map(lambda p: self.settle(p, False, False), self.people))
            for p in self.people:
                self.takes_code(p, True)
            began = time.monotonic()
            seen = list(both.map(lambda p: self.meets(p, False, 180, began), self.people))
        if not all(seen):
            raise Failed(f"not each other's contact: {seen}")
        self.open_chat()
        if second:
            spare = self.spare
            self._added(spare, one)
            self.crosses("Ada's second device has the chat", lambda: spare.try_ask("GET", self._messages())[0] == 200, 180)
            if second == "off":
                spare.stop()
            self.say(f"Ada's second device is {second}")
            time.sleep(10)
        for gap in gaps:
            for again, other in ((one, two), (two, one)):
                for how in ("stays", "first", "last"):
                    try:
                        self.results.append(self.once(again, other, gap, how, seconds))
                    except Failed as exc:
                        self.check(f"{again.name}, {how}, {gap:g} s", False, str(exc)[:300])
                        time.sleep(30)
        self.say(f"second device: {second or 'none'}; gap   calls again   and hung up   rings   heard   Rejoin")
        for r in self.results:
            who = f"{r['who']:6} {'the other stays' if r['how'] == 'stays' else r['how']}"
            print(f"      {r['gap']:4g}  {who:24}  {r['rang'] or '-':>6}  {r['heard'] or '-':>6}  {r['rejoins']:>5}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--gaps", default="0.5,2,5,15,40")
    parser.add_argument("--seconds", type=float, default=90)
    parser.add_argument("--second", choices=["on", "off"], default="")
    args = parser.parse_args()
    out = args.out.resolve()
    Slow.prepare()
    places = [Person(n, out, (Path(args.new[0]), args.new[1])) for n in ((1, 2, 3) if args.second else (1, 2))]
    people = places[:2]
    hub = Hub(out, args.new[1])
    with Star(places) as networks:  # type: ignore[arg-type]
        try:
            hub.start(dict(os.environ))
            for p in places:
                p.also["CIRIS_MAIL_FORWARDERS"] = hub.key
            story = CallAgain(people[0], people[1], networks)
            story.people, story.spare = people, places[-1]  # type: ignore[attr-defined]
            gaps = [float(g) for g in args.gaps.split(",")]
            return told(story, lambda: story.tell(gaps, args.seconds, args.second), out)
        finally:
            hub.stop()


if __name__ == "__main__":
    sys.exit(main())
