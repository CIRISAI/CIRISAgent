"""One owner's two devices on different versions for a while, and a device added across the versions. As up_and_back.py."""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from tools.qa_runner.two_places import NODE, Failed, Networks, told
from tools.qa_runner.up_and_back import UpAndBack
from tools.qa_runner.versioned import Versioned


class Mixed(UpAndBack):
    def change(self, place: Versioned, version: Tuple[Path, str]) -> None:
        place.stop()
        place.version = version
        place.start()
        place.up()
        place.login()
        place.at_work()

    def devices(self, when: str) -> None:
        """How each device lists the owner's devices."""
        for place in (self.one, self.two):
            status, answer = place.try_ask("GET", f"{NODE}/v1/self/occurrences")
            data = (answer.get("data") or answer) if isinstance(answer, dict) else answer
            listed = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), []) if isinstance(data, dict) else []
            short = [
                {k: (str(v)[-10:] if "key" in k else v) for k, v in d.items() if isinstance(v, (str, bool)) and any(w in k for w in ("key_id", "label", "class", "private", "announce", "listed", "public", "scope", "placement", "state"))}
                for d in listed
                if isinstance(d, dict)
            ]
            self.say(f"   {when}: {place.name} lists {len(listed)} ({status}): {json.dumps(short)[:700]}")

    def start_with(self, first: Tuple[Path, str], second: Tuple[Path, str]) -> None:
        self.first: Dict[str, str] = {}
        self.written: List[str] = []
        one, two = self.one, self.two
        one.version, two.version = first, second  # type: ignore[attr-defined]
        self.the_first_place(first[0], sys.executable)
        self.the_second_device()
        two.keeps("garden-tulips", {"content": "the tulips came in October"})
        made = one.ask("POST", f"{NODE}/v1/communities", {"name": "the garden"}, 90)
        self.room = str((made.get("data") or made).get("community_id"))
        self.crosses("the second device has the owner's room", lambda: not self.reads_room(two).startswith("4"), 240)

    def stay(self, minutes: float) -> None:
        """They stay on different versions, with a message each way every half minute, and each starts again once."""
        one, two = self.one, self.two
        began, n, slowest, restarts = time.monotonic(), 0, 0.0, [one, two]
        while time.monotonic() - began < minutes * 60:
            n += 1
            for writer, reader in ((one, two), (two, one)):
                words = f"while mixed {n} from {writer.name}"
                try:
                    self.says_in_room(writer, words)
                except Failed as exc:
                    self.check(f"message {n} from {writer.name} is taken", False, str(exc)[:240])
                    continue
                self.written.append(words)
                asked = time.monotonic()
                while words not in self.reads_room(reader) and time.monotonic() - asked < 240:
                    time.sleep(0.5)
                took = time.monotonic() - asked
                slowest = max(slowest, took)
                if took >= 240:
                    self.check(f"message {n} from {writer.name} arrives", False, "not within 240 s")
            if restarts and time.monotonic() - began > minutes * 60 * (0.3 if len(restarts) == 2 else 0.65):
                place = restarts.pop(0)
                self.change(place, place.version)  # type: ignore[attr-defined, arg-type]
                self.say(f"   place {place.name} was started again on the version it had")
            time.sleep(25)
        self.check(f"{2 * n} messages in {minutes:.0f} minutes, each device started again once", True, f"the slowest took {slowest:.1f} s")

    def together(self, old: Tuple[Path, str], new: Tuple[Path, str], newer: int, minutes: float) -> None:
        self.start_with(old, old)
        self.holds("both old")
        self.devices("both old")
        places = [self.one, self.two]
        self.change(places[newer], new)  # type: ignore[arg-type]
        self.holds("mixed")
        self.devices("mixed")
        self.new_rooms("mixed")
        self.stay(minutes)
        self.holds("still mixed")
        self.change(places[1 - newer], new)  # type: ignore[arg-type]
        self.holds("both new")
        self.devices("both new")

    def new_rooms(self, name: str) -> None:
        """A room that is made now on one device: when does the other have it? Three on each side."""
        for maker, other in ((self.one, self.two), (self.two, self.one)):
            for n in range(1, 4):
                made = maker.ask("POST", f"{NODE}/v1/communities", {"name": f"{name}, {maker.name}, {n}"}, 90)
                self.room, kept = str((made.get("data") or made).get("community_id")), self.room
                try:
                    self.crosses(f"{name}: new room {n} made on {maker.name} ({maker.version[0].name}) is on {other.name}", lambda: not self.reads_room(other).startswith("4"), 400)  # type: ignore[attr-defined]
                finally:
                    self.room = kept
                time.sleep(3)

    def adding(self, old: Tuple[Path, str], new: Tuple[Path, str], newer: int, minutes: float) -> None:
        self.start_with(new if newer == 0 else old, new if newer == 1 else old)
        self.holds("added across versions")
        self.devices("added across versions")
        self.stay(minutes / 5)
        self.change([self.one, self.two][1 - newer], new)  # type: ignore[list-item]
        self.holds("both new")
        self.devices("both new")


    def just_me(self, name: str) -> None:
        """What is only the person's own reaches the other device, both ways."""
        for writer, reader in ((self.one, self.two), (self.two, self.one)):
            words = f"just me, {name}, from {writer.name}"
            status, answer = writer.try_ask("POST", f"{NODE}/v1/notes", {"body": words}, 90)
            if status >= 300:
                self.check(f"{name}: place {writer.name} writes to Just me", False, f"{status} {str(answer)[:240]}")
                continue
            self.crosses(
                f"{name}: what {writer.name} writes to Just me arrives in {reader.name}",
                lambda: words in str(reader.try_ask("GET", f"{NODE}/v1/notes")[1]),
                150,
            )

    def both_new(self, old: Tuple[Path, str], new: Tuple[Path, str], newer: int, minutes: float) -> None:  # noqa: ARG002
        """The device is added by code first; the room and the notes are made after that. A minute is long enough."""
        self.first, self.written = {}, []
        one, two = self.one, self.two
        one.version = two.version = new  # type: ignore[attr-defined]
        self.the_first_place(new[0], sys.executable)
        self.the_second_device()
        made = one.ask("POST", f"{NODE}/v1/communities", {"name": "the garden"}, 90)
        self.room = str((made.get("data") or made).get("community_id"))
        self.crosses("the owner's new room arrives on the added device", lambda: not self.reads_room(two).startswith("4"), 60)
        for writer, reader in ((one, two), (two, one)):
            words = f"just me, from {writer.name}"
            status, answer = writer.try_ask("POST", f"{NODE}/v1/notes", {"body": words}, 90)
            if status >= 300:
                self.check(f"place {writer.name} writes to Just me", False, f"{status} {str(answer)[:240]}")
                continue
            self.crosses(f"Just me from {writer.name} arrives in {reader.name}", lambda: words in str(reader.try_ask("GET", f"{NODE}/v1/notes")[1]), 60)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--old", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--part", required=True, choices=["together", "adding", "new"])
    parser.add_argument("--newer", required=True, type=int, choices=[1, 2], help="which device is the new one")
    parser.add_argument("--minutes", type=float, default=10)
    args = parser.parse_args()
    out = args.out.resolve()
    one, two = Versioned(1, out), Versioned(2, out, dials="10.77.0.1:4242")
    old: Tuple[Any, str] = (Path(args.old[0]), args.old[1])
    new: Tuple[Any, str] = (Path(args.new[0]), args.new[1])
    with Networks([one, two]) as networks:
        story = Mixed(one, two, networks)
        tell = {"together": story.together, "adding": story.adding, "new": story.both_new}[args.part]
        return told(story, lambda: tell(old, new, args.newer - 1, args.minutes), out)


if __name__ == "__main__":
    sys.exit(main())
