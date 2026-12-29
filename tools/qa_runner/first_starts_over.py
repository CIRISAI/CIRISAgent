"""Somebody starts their first device over while their second one goes on, and a contact of theirs notices nothing.

Ada has two devices ("one" and "two"), Cleo has "three". They reach each other through a hub, as through the canonical.
"""

import argparse
import os
import sys
import time
from pathlib import Path
from typing import List

from tools.qa_runner.private_pair import Hub, Person, Star
from tools.qa_runner.slow import Slow
from tools.qa_runner.slow_call import SlowCall
from tools.qa_runner.two_places import NODE, Failed, told


class FirstStartsOver(SlowCall):
    hang, caller_first = 0.0, False

    def talk(self, when: str) -> None:
        """The second device and the contact: known to each other, a message each way, and nothing of before is lost."""
        two, three = self.two, self.three
        for me, who in ((two, three), (three, two)):
            self.crosses(f"{when}: {me.name} has {who.name} as a contact", lambda: self.mutual(me, who.who), 60)  # type: ignore[arg-type]
        for writer, reader in ((two, three), (three, two)):
            words = f"{when}, from {writer.name}"
            try:
                took = self.crossing(writer, reader, words, 180)  # type: ignore[arg-type]
                self.check(f"{when}: a message from {writer.name} arrives in {reader.name}", True, f"after {took:.1f} s")
                self.written.append(words)
            except Failed as exc:
                self.check(f"{when}: a message from {writer.name} arrives in {reader.name}", False, str(exc)[:300])
        for place in (two, three):
            text = str(place.try_ask("GET", self._messages())[1])
            gone = [w for w in self.written if w not in text]
            self.check(f"{when}: {place.name} still has every message", not gone, f"missing {gone}" if gone else "")

    def tell(self) -> None:
        one, two, three = self.one, self.two, self.three
        self.written: List[str] = []
        self.results = []
        for p in (one, three):
            p.start()
            self.settle(p, announced=False, again=True)  # type: ignore[arg-type]
        self._added(two, one)
        self.say("Ada's second device is added, set up and at work")
        for p in (one, three):
            self.takes_code(p, choose=True)  # type: ignore[arg-type]
        two.who = one.who  # type: ignore[attr-defined]
        self.people = [one, three]  # type: ignore[list-item]
        from concurrent.futures import ThreadPoolExecutor

        began = time.monotonic()
        with ThreadPoolExecutor(2) as both:
            seen = list(both.map(lambda p: self.meets(p, False, 120, began), self.people))
        self.check("Ada and Cleo are contacts", all(seen), str(seen))
        self.crosses("the second device knows Cleo", lambda: self.mutual(two, three.who), 180)  # type: ignore[arg-type]
        self.open_chat()
        self.crosses("the second device has the chat", lambda: two.try_ask("GET", self._messages())[0] == 200, 180)
        self.talk("before")
        self._is_emptied(one)
        self.talk("the first one is empty")
        one.start()
        self._made_mine(one, key_is_there=True)
        self.say("the first one is Ada's again, set up as new")
        self.talk("the first one is set up again")
        self.again(two)
        self.talk("the second one started again")
        self.again(three)
        self.talk("Cleo started again")
        self.people, self.t0 = [three, two], time.monotonic()  # type: ignore[list-item]
        self.a_call("Cleo calls Ada", "patient", 90)
        self.people = [two, three]  # type: ignore[list-item]
        self.a_call("Ada calls Cleo", "patient", 90)
        for p in (one, two, three):
            status, answer = p.try_ask("GET", f"{NODE}/v1/self/occurrences")
            self.say(f"   {p.name} lists as the owner's devices ({status}): {str(answer)[:420]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    args = parser.parse_args()
    out = args.out.resolve()
    Slow.prepare()
    places = [Person(n, out, (Path(args.new[0]), args.new[1])) for n in (1, 2, 3)]
    hub = Hub(out, args.new[1])
    with Star(places) as networks:  # type: ignore[arg-type]
        try:
            hub.start(dict(os.environ))
            for p in places:
                p.also["CIRIS_MAIL_FORWARDERS"] = hub.key
            story = FirstStartsOver(places[0], places[1], networks)
            story.three = places[2]  # type: ignore[attr-defined]
            return told(story, story.tell, out)
        finally:
            hub.stop()


if __name__ == "__main__":
    sys.exit(main())
