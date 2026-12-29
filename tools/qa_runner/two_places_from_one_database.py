"""Two occurrences of one agent on one PostgreSQL database move to two homes with a store of their own: the way off
PostgreSQL, told to its end (CIRISAgent#840). The networks and the rest are as in ``two_places.py``.

    sudo -E python -m tools.qa_runner.two_places_from_one_database --out DIR --database postgres://… --before ROOT PYTHON

`--before` is the agent the two are made with, its checkout and its Python: a released one. The database is an empty one
that this run may fill, and the user in its address may create what the agent needs in it.

1. Two processes of the agent from before run on the database, each on a home of its own, as occurrences 001 and 002.
   The second home is a device of the person's too: an agent does not run on a node that nobody owns.
2. Both run this version, still on the database.
3. The second stops, and the first starts once more. The second gets a new home, is added as a device of the person's,
   and joins the agent.
4. The first leaves the database: the person starts its home over, and claims it again on a store of its own.

Exit 0 when every check passed. DIR has both homes, both logs and report.json.
"""

import argparse
import socket
import sys
import threading
from contextlib import closing, suppress
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urlsplit

import psycopg2

from tools.qa_runner.two_places import BRAIN, KEPT_NODES, Failed, Networks, Place, Story, kept, told

#: Where a place finds the database, in its own network.
INSIDE = ("127.0.0.1", 5432)


def door(place: Place, database: Tuple[str, int]) -> None:
    """The database is outside the place's network, which reaches nothing but the other place: a port in there that
    leads to it. A socket belongs to the network of the thread that opened it, whoever uses it afterwards."""
    listens = place.inside(socket.create_server, INSIDE)

    def carry(source: socket.socket, target: socket.socket) -> None:
        with suppress(OSError):
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)

    def serve() -> None:
        while True:
            inside, _ = listens.accept()
            outside = socket.create_connection(database)
            for source, target in ((inside, outside), (outside, inside)):
                threading.Thread(target=carry, args=(source, target), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


class FromOneDatabase(Story):
    def __init__(self, one: Place, two: Place, networks: Networks, database: str) -> None:
        super().__init__(one, two, networks)
        self.database = database
        parts = urlsplit(database)
        account = parts.netloc.rpartition("@")[0]
        inside = parts._replace(netloc=f"{account}@{INSIDE[0]}:{INSIDE[1]}").geturl()
        for place, occurrence in ((one, "001"), (two, "002")):
            door(place, (parts.hostname or "localhost", parts.port or 5432))
            place.also = {
                "CIRIS_DB_URL": inside,
                "CIRIS_OCCURRENCE_ID": occurrence,
                "AGENT_OCCURRENCE_ID": occurrence,
                "AGENT_OCCURRENCE_COUNT": "2",
            }

    def in_the_database(self) -> Dict[str, Tuple[str, Any]]:
        with closing(psycopg2.connect(self.database)) as database, database.cursor() as rows:
            rows.execute(f"{KEPT_NODES} FROM cirisgraph.nodes")
            return kept(rows.fetchall())

    # The chapters.

    def two_occurrences(self, root: Path, python: str) -> None:
        one, two = self.one, self.two
        one.start(root, python)
        self._made_mine(one, key_is_there=False)
        settings = (one.home / ".env").read_text(encoding="utf-8")
        (two.home / ".env").write_text(settings.replace(str(one.home), str(two.home)), encoding="utf-8")
        two.start(root, python)
        two.up()
        # Its node has a key of its own, and an agent is held until the node it runs on has an owner.
        self._joins(two, one)
        two.login()
        two.at_work()
        self.say("two occurrences of the agent from before are at work on one database")
        one.keeps("garden-roses", {"content": "the roses want water on Fridays"})
        two.keeps("garden-tulips", {"content": "the tulips came in October"})
        two.keeps("garden-moles", {"content": "the moles are gone"})
        one.ask("PUT", f"{BRAIN}/v1/config/qa.two_places.tone", {"value": "calm", "reason": "from before"})
        grant = {"user_id": "", "stream": "temporary", "categories": [], "reason": "from before"}
        one.ask("POST", f"{BRAIN}/v1/consent/grant", grant)
        self.the_same("the two occurrences read one database")

    def on_this_version(self) -> None:
        one, two = self.one, self.two
        for place in (one, two):
            place.stop()
        before = self.in_the_database()
        for place in (one, two):
            place.start()
        for place in (one, two):
            place.up()
            place.login()
            place.at_work()
        now = self.in_the_database()
        self.check(
            "after the update nothing the agent kept is missing", not set(before) - set(now), f"{len(now)} nodes"
        )
        self.say(f"written again by the start: {sorted(k for k in before if now.get(k) != before[k])}")
        for place in (one, two):
            as_before = all(place.knows(i) == before[f"local {i}"][1] for i in one.kept | two.kept)
            self.check(f"place {place.name} knows what it knew", as_before)
            self.check(f"and wants what it wanted in place {place.name}", place.setting("qa.two_places.tone") == "calm")
            self.check(f"and what a person agreed to holds in place {place.name}", place.consent() == "temporary")
        one.ask("DELETE", f"{BRAIN}/v1/memory/garden-moles?scope=local")
        self.crosses("what one occurrence forgets is gone for the other", lambda: two.knows("garden-moles") is None)
        two.stop()
        two.start()
        two.up()
        two.login()
        two.at_work()
        self.check("and does not come back when that one starts again", one.knows("garden-moles") is None)

    def has_what_the_database_has(self, place: Place) -> bool:
        there, here = self.in_the_database(), place.keeps_in_its_store()
        differ = [k for k in sorted(set(there) | set(here)) if there.get(k) != here.get(k)]
        if differ:
            raise Failed("; ".join(f"{k}: {there.get(k)} / {here.get(k)}" for k in differ[:3])[:1500])
        return True

    def the_second_moves_out(self) -> None:
        """Each occurrence records what it writes under a key of its own. So the first starts once more when the second
        has stopped for good: at its start it puts into its records what it finds, the last words of the second too."""
        two = self.two
        two.stop()
        self.again(self.one)
        two.new_home()
        two.also = {}
        self.the_second_device()
        self.one_agent()
        self.crosses(
            "the store of the second home holds what the database holds",
            lambda: self.has_what_the_database_has(two),
            600,
        )

    def the_first_moves_out(self) -> None:
        """Its home has more than the database: stores of the node's own, sealed with a key that is in there. So the
        person starts the home over, which leaves the keys and nothing else.

        With ciris-server 0.7.11 the two homes do not find each other after that (CIRISServer#1161)."""
        one, two = self.one, self.two
        held = self.in_the_database()
        self._is_emptied(one)
        one.also = {}
        one.start()
        self._made_mine(one, key_is_there=True)
        self.crosses("the first home knows in its own store what the agent knew", lambda: self._knows(one, held), 300)
        self.check("the second home has lost nothing", self._knows(two, held))
        self.the_stores("the two stores hold the same of the agent")
        self.check(
            "what a person agreed to on the database holds in both", one.consent() == two.consent() == "temporary"
        )
        one.keeps("garden-hedge", {"content": "the hedge is cut"})
        self.crosses("what the first learns now is known in the second", lambda: two.knows("garden-hedge"))
        two.ask("DELETE", f"{BRAIN}/v1/memory/garden-tulips?scope=local")
        self.crosses("what the second forgets is gone in the first", lambda: one.knows("garden-tulips") is None)

    def _knows(self, place: Place, held: Dict[str, Tuple[str, Any]]) -> bool:
        for node_id in sorted(self.one.kept | self.two.kept):
            known, was = place.knows(node_id), held.get(f"local {node_id}", ("", None))[1]
            if known != was:
                raise Failed(f"{node_id} is {known} in place {place.name} and was {was} in the database")
        if place.setting("qa.two_places.tone") != "calm":
            raise Failed(f"the setting is {place.setting('qa.two_places.tone')} in place {place.name}")
        return True

    def tell_it(self, root: Path, python: str) -> None:
        self.two_occurrences(root, python)
        self.on_this_version()
        self.the_second_moves_out()
        self.the_first_moves_out()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="a new folder for the homes, the logs and the report")
    parser.add_argument("--database", required=True, help="the address of an empty PostgreSQL database")
    parser.add_argument("--before", required=True, nargs=2, metavar=("ROOT", "PYTHON"), help="the agent from before")
    args = parser.parse_args()
    out = args.out.resolve()
    one, two = Place(1, out), Place(2, out, dials="10.77.0.1:4242")
    with Networks([one, two]) as networks:
        story = FromOneDatabase(one, two, networks, args.database)
        return told(story, lambda: story.tell_it(Path(args.before[0]).resolve(), args.before[1]), out)


if __name__ == "__main__":
    sys.exit(main())
