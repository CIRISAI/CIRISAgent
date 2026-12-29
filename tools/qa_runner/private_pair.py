"""Two people, each with an assistant on a device of their own, add each other by code: both "Only people I add", or both
announced. A hub stands between them and carries, as the canonical does; they cannot reach each other."""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tools.qa_runner.two_places import NODE, Failed, Networks, Story, told, until
from tools.qa_runner.versioned import SITE, Versioned


#: The app sends all four, with the node's own presets for the other three; 0.7.9 refuses fewer.
AS_THE_APP = {"shaping": "off", "relay": True, "anonymous": False}


class Hub:
    """A plain node both dial. It owns nothing and nobody."""

    network = "ciris-hub"

    def __init__(self, out: Path, server: str) -> None:
        self.dir, self.server = out / "hub", server
        self.dir.mkdir(parents=True, exist_ok=True)
        self.process: Optional["subprocess.Popen[bytes]"] = None
        self.key = ""

    def start(self, environ: Dict[str, str]) -> None:
        env = {
            **environ,
            "HOME": str(self.dir),
            "PYTHONPATH": f"{self.server}:{SITE}",
            "CIRIS_HOME": str(self.dir / "home"),
        }
        command = [
            sys.executable,
            "-m",
            "ciris_server",
            "--home",
            str(self.dir / "home"),
            "--key-id",
            "hub",
            "--listen",
            "0.0.0.0:4242",
            "--bootstrap",
            "none",
        ]
        with open(self.dir / "node.txt", "wb") as output:
            self.process = subprocess.Popen(
                ["ip", "netns", "exec", self.network, *command],
                env=env,
                cwd=self.dir,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        def named() -> str:
            got = subprocess.run(
                ["ip", "netns", "exec", self.network, "curl", "-fsS", "-m", "3", f"{NODE}/health"],
                capture_output=True,
                text=True,
                check=False,
            )
            return str(json.loads(got.stdout)["node"]["key_id"]) if got.returncode == 0 else ""

        self.key = until("the hub to answer", named, 90, 0.5)

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()


class Star(Networks):
    """One cable from each place to the hub, none between the places, and the hub passes on nothing by itself."""

    def __enter__(self) -> "Star":
        for name in [p.network for p in self.places] + [Hub.network]:
            subprocess.run(["ip", "netns", "del", name], check=False, capture_output=True)
            self._ip("netns", "add", name)
            self._ip("-n", name, "link", "set", "lo", "up")
        for n, place in enumerate(self.places, 1):
            self._ip(
                "link",
                "add",
                "cable",
                "netns",
                place.network,
                "type",
                "veth",
                "peer",
                "name",
                f"to{n}",
                "netns",
                Hub.network,
            )
            self._ip("-n", place.network, "addr", "add", f"10.77.{n}.1/24", "dev", "cable")
            self._ip("-n", Hub.network, "addr", "add", f"10.77.{n}.3/24", "dev", f"to{n}")
            self._ip("-n", Hub.network, "link", "set", f"to{n}", "up")
        self.cable("up")
        return self


class Person(Versioned):
    """A place with a name and a network of its own; there can be more than two."""

    who = ""
    code = ""

    def __init__(self, number: int, out: Path, version: Tuple[Path, str]) -> None:
        super().__init__(1, out, dials=f"10.77.{number}.3:4242")
        self.name = ("", "one", "two", "three", "four", "five")[number]
        self.address, self.network = f"10.77.{number}.1", f"ciris-{self.name}"
        self.dir = out / self.name
        self.home = self.dir / "home"
        self.version = version
        self.new_home()


class Pair(Story):
    people: List[Person] = []
    codes_backwards = False
    wait_s = 0.0
    one_by_one = False

    def settle(self, place: Person, announced: bool, again: bool) -> None:
        """Claimed and set up as in the wizard. The choice counts from the next start on, so `again` starts it once more."""
        self._made_mine(place, key_is_there=False)
        s, a = place.try_ask("POST", f"{NODE}/v1/setup/options", {**AS_THE_APP, "announce": announced}, 60)
        said = f"options {s}" + (f" {str(a)[:160]}" if s >= 300 else "")
        if announced:
            said += f", announce {place.try_ask('POST', f'{NODE}/v1/federation/announce', {}, 60)[0]}"
        if again:
            self.again(place)
            said += ", started again"
        nodes = place.ask("GET", f"{NODE}/v1/setup/owned-nodes")["nodes"]
        self.say(
            f"{place.name}: claimed, set up, at work; {said}; announced: {[n.get('announced') for n in nodes if n.get('is_self')]}"
        )

    def takes_code(self, place: Person, choose: bool) -> None:
        url = f"{NODE}/v1/self/contact-code"
        a = place.ask("GET", url)
        offered = [n.get("node_key_id") for n in a.get("available_nodes") or []]
        told_by_itself = len(a.get("included_nodes") or [])
        if choose and offered:
            a = place.ask("GET", f"{url}?nodes={','.join(urllib.parse.quote(str(k), safe='') for k in offered)}")
        place.code, place.who = str(a["code"]), str(place.ask("GET", f"{NODE}/v1/self/invites")["invitee_key_id"])
        flags = [n.get("announced") for n in a.get("available_nodes") or []]
        self.say(
            f"   {place.name}'s code: {len(offered)} device(s) offered (announced: {flags}), {told_by_itself} in it unasked, {len(a.get('included_nodes') or [])} in it now; reachable without directory: {a.get('reachable_without_directory')}"
        )

    @staticmethod
    def mutual(place: Person, who: str) -> bool:
        listed = place.ask("GET", f"{NODE}/v1/contacts").get("contacts", [])
        return any(who in json.dumps(c) and c.get("mutual", c.get("relation") == "mutual") is True for c in listed)

    def meets(self, me: Person, both: bool, seconds: float, began: float) -> Dict[str, float]:
        """What one person does: add those after them in the list (or everybody), say yes to those they know, look who is there."""
        mine = self.people.index(me)
        others = [p for p in self.people if p is not me]
        to_add = others if both else self.people[mine + 1 :]
        added, sees, told_why = set(), {}, set()
        while time.monotonic() - began < seconds and len(sees) < len(others):
            for p in to_add:
                if self.one_by_one and any(q.name not in sees for q in to_add if q.name in added):
                    break  # the next one only when the last one is a contact
                if p.name in added:
                    continue
                s, a = me.try_ask("POST", f"{NODE}/v1/contacts", {"key_id": p.code}, 60)
                if s < 300:
                    added.add(p.name)
                    self.say(f"   {me.name} has added {p.name}: {s}")
                elif (p.name, s) not in told_why:
                    told_why.add((p.name, s))
                    self.say(f"   {me.name} can't add {p.name} yet: {s} {json.dumps(a)[:220]}")
            for q in me.ask("GET", f"{NODE}/v1/contacts/requests").get("requests", []):
                known = next((p for p in others if p.who in json.dumps(q)), None)
                if known:
                    s, a = me.try_ask("POST", f"{NODE}/v1/contacts", (q.get("accept") or {}).get("body") or {}, 60)
                    self.say(f"   {me.name} says yes to {known.name}: {s} {'' if s < 300 else str(a)[:200]}")
            for p in others:
                if p.name not in sees and self.mutual(me, p.who):
                    sees[p.name] = time.monotonic() - began
            time.sleep(0.5)
        return sees

    def tell(self, announced: bool, both: bool, seconds: float, again: bool, choose: bool) -> None:
        for place in self.people:
            place.start()
        with ThreadPoolExecutor(len(self.people)) as all_of_them:
            list(all_of_them.map(lambda p: self.settle(p, announced, again), self.people))
            for place in reversed(self.people) if self.codes_backwards else self.people:
                self.takes_code(place, choose)
            if self.wait_s:
                self.say(f"nobody does anything for {self.wait_s:.0f} s")
                time.sleep(self.wait_s)
            began = time.monotonic()
            seen = list(all_of_them.map(lambda p: self.meets(p, both, seconds, began), self.people))
        how = "all add at once" if both else "the earlier adds, the later says yes"
        for me, sees in zip(self.people, seen):
            for p in self.people:
                if p is not me:
                    self.check(
                        f"{how}: {me.name} has {p.name} as a contact, both ways",
                        p.name in sees,
                        f"after {sees[p.name]:.1f} s" if p.name in sees else f"not within {seconds:.0f} s",
                    )


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    parser.add_argument("--announced", action="store_true", help="findable by everybody; without it: only people I add")
    parser.add_argument(
        "--both",
        action="store_true",
        help="everybody adds everybody at the same moment; else the earlier adds and the later says yes",
    )
    parser.add_argument(
        "--again",
        action="store_true",
        help="each starts once more after its choice, as when the app is opened a second time",
    )
    parser.add_argument(
        "--choose", action="store_true", help="the person puts every device they are offered into the code"
    )
    parser.add_argument("--people", type=int, default=2, choices=[2, 3, 4])
    parser.add_argument("--seconds", type=float, default=90)
    parser.add_argument("--codes-backwards", action="store_true", help="the codes are taken from the last person first")
    parser.add_argument("--wait", type=float, default=0, help="seconds between the codes and the first add")
    parser.add_argument("--one-by-one", action="store_true", help="each adds the next one only when the last one is a contact")
    parser.add_argument("--old", nargs=2, metavar=("AGENT", "SERVER"), help="the released version, for --old-is")
    parser.add_argument("--old-is", type=int, default=0, help="which person still has the old version (1, 2, ...)")
    args = parser.parse_args()
    out = args.out.resolve()
    new, old = (Path(args.new[0]), args.new[1]), (Path(args.old[0]), args.old[1]) if args.old else None
    if args.old_is and not old:
        parser.error("--old-is needs --old")
    people = [Person(n, out, old if old and n == args.old_is else new) for n in range(1, args.people + 1)]
    hub = Hub(out, args.new[1])
    with Star(people) as networks:  # type: ignore[arg-type]
        try:
            hub.start(dict(os.environ))
            for p in people:
                p.also["CIRIS_MAIL_FORWARDERS"] = hub.key
            story = Pair(people[0], people[1], networks)
            story.people = people
            story.codes_backwards, story.wait_s, story.one_by_one = args.codes_backwards, args.wait, args.one_by_one
            return told(
                story, lambda: story.tell(args.announced, args.both, args.seconds, args.again, args.choose), out
            )
        finally:
            hub.stop()


if __name__ == "__main__":
    sys.exit(main())
