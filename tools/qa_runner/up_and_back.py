"""One owner with two devices on the released version: both take the new version, both go back once, and both go forward again.

Two agents, each on a home and a store of its own, in networks that are linked to each other and to nothing else.
"""

import argparse
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Tuple

from tools.qa_runner.two_places import BRAIN, NODE, Failed, Networks, Place, Story, told
from tools.qa_runner.versioned import Versioned

class UpAndBack(Story):
    room = ""

    def token_of(self, place: Place) -> Dict[str, str]:
        return {"Authorization": f"Bearer {place.token}"}

    def says_in_room(self, place: Place, words: str) -> None:
        there = urllib.parse.quote(self.room, safe="")
        place.ask("POST", f"{NODE}/v1/chat/{there}/messages", {"body": words}, 90)

    def reads_room(self, place: Place) -> str:
        status, answer = place.try_ask("GET", f"{NODE}/v1/chat/{urllib.parse.quote(self.room, safe='')}/messages")
        return str(answer) if status == 200 else f"{status} {str(answer)[:200]}"

    def ids(self, place: Place) -> Dict[str, Any]:
        def named(value: Any, wanted: Tuple[str, ...], path: str = "") -> Dict[str, str]:
            if not isinstance(value, dict):
                return {}
            found = {f"{path}{k}": str(v)[-12:] for k, v in value.items() if k in wanted and isinstance(v, str)}
            for k, v in value.items():
                found.update(named(v, wanted, f"{path}{k}."))
            return found

        health = place.try_ask("GET", f"{NODE}/v1/health")[1]
        version = place.try_ask("GET", f"{BRAIN}/v1/system/health")[1]
        return {
            "node": named(health, ("key_id", "node_key_id", "federation_key_id", "node_id")),
            "server": named(health, ("version", "server_version", "crate_version")),
            "says": str((version.get("data") or version).get("version"))[:20] if isinstance(version, dict) else "?",
        }

    def owner_of(self, place: Place) -> str:
        status, answer = place.try_ask("GET", f"{NODE}/v1/node/state")
        data = (answer.get("data") or answer) if isinstance(answer, dict) else {}
        found = [f"{k}={str(v)[-12:]}" for k, v in data.items() if "owner" in k.lower() or "claim" in k.lower()]
        return f"{status} {' '.join(found)[:240]}"

    def both(self, version: Tuple[Path, str], name: str) -> None:
        """Both stop, and both start with this version. Everything somebody has is still there and works."""
        places: List[Place] = [self.one, self.two]
        for place in places:
            place.stop()
        for place in places:
            place.version = version  # type: ignore[attr-defined]
            place.start()
        for place in places:
            place.up()
            place.login()
            place.at_work()
        self.say(f"== {name}: both are at work again")
        self.holds(name)

    def holds(self, name: str) -> None:
        one, two = self.one, self.two
        for place in (one, two):
            now = self.ids(place)
            self.say(f"   {place.name}: {now} owner {self.owner_of(place)}")
            if place.name not in self.first:
                self.first[place.name] = str(now["node"])
            self.check(f"{name}: place {place.name} is the same node", str(now["node"]) == self.first[place.name], str(now))
            known = [i for i in sorted(place.kept) if place.knows(i) is None]
            self.check(f"{name}: place {place.name} knows what it knew", not known, f"missing {known}")
            try:
                self.check(f"{name}: the assistant in place {place.name} answers", bool(place.says(f"hello, {name}")))
            except (Failed, AssertionError, Exception) as exc:  # noqa: BLE001
                self.check(f"{name}: the assistant in place {place.name} answers", False, str(exc)[:300])
        for writer, reader in ((one, two), (two, one)):
            words = f"{name}, from {writer.name}"
            try:
                self.says_in_room(writer, words)
                self.written.append(words)
            except Failed as exc:
                self.check(f"{name}: place {writer.name} can write in the room", False, str(exc)[:300])
                continue
            self.crosses(f"{name}: what {writer.name} writes in the room arrives in {reader.name}", lambda: words in self.reads_room(reader), 240)
        for place in (one, two):
            text = self.reads_room(place)
            gone = [w for w in self.written if w not in text]
            self.check(f"{name}: place {place.name} still has every message", not gone, f"missing {gone} {text[:200] if gone else ''}")

    def tell_it(self, old: Tuple[Path, str], new: Tuple[Path, str]) -> None:
        self.first: Dict[str, str] = {}
        self.written: List[str] = []
        one, two = self.one, self.two
        for place in (one, two):
            place.version = old  # type: ignore[attr-defined]
        self.the_first_place(old[0], sys.executable)
        self.the_second_device()
        two.keeps("garden-tulips", {"content": "the tulips came in October"})
        made = one.ask("POST", f"{NODE}/v1/communities", {"name": "the garden"}, 90)
        self.room = str((made.get("data") or made).get("community_id"))
        self.crosses("the second device has the owner's room", lambda: not self.reads_room(two).startswith("4"), 240)
        self.holds("on the old version")
        self.both(new, "on the new version")
        if os.environ.get("ONE_WAY"):
            self.both(new, "started once more")
            for place in (one, two):
                errors = [line for line in place.said("ERROR") if "registry" not in line and "trust-root" not in line]
                self.say(f"   {place.name}: {len(errors)} errors in the log of the last start")
                for line in errors[:8]:
                    print("      ", line[:260], flush=True)
            one.stop()
            one.version = old  # type: ignore[attr-defined]
            one.start()
            began = time.time()
            while time.time() - began < 90 and one.process.poll() is None:  # type: ignore[union-attr]
                time.sleep(1)
            self.say(f"== back on the old version: ended with {one.process.poll()} after {time.time() - began:.0f} s")  # type: ignore[union-attr]
            text = one.output.read_text(errors="replace").splitlines()
            wanted = [l for l in text if any(w in l.lower() for w in ("migration", "schema", "newer", "newest", "refus", "failed", "error"))]
            for line in (wanted[:14] or text[-14:]):
                print("      ", line[:300], flush=True)
            return
        self.both(old, "back on the old version")
        self.both(new, "on the new version again")
        for place in (one, two):
            errors = [line for line in place.said("ERROR") if "registry" not in line and "trust-root" not in line]
            self.say(f"   {place.name}: {len(errors)} errors in the log of the last start")
            for line in errors[:6]:
                print("      ", line[:260], flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--old", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    args = parser.parse_args()
    out = args.out.resolve()
    one, two = Versioned(1, out), Versioned(2, out, dials="10.77.0.1:4242")
    with Networks([one, two]) as networks:
        story = UpAndBack(one, two, networks)
        return told(story, lambda: story.tell_it((Path(args.old[0]), args.old[1]), (Path(args.new[0]), args.new[1])), out)


if __name__ == "__main__":
    sys.exit(main())
