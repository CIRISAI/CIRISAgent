"""One agent in two places, for real: two agents, each on a home and a store of its own, one person's (CIRISAgent#840).

Each runs in a network of its own, so both can have the fixed ports (8080, 4242, 4243). The two networks are linked to
each other and to nothing else: neither node can reach the production mesh. It does what the app does, over HTTP, and
reads the agents' own logs and, at the end, compares what is in the two stores.

    sudo -E python -m tools.qa_runner.two_places --out DIR

Needs Linux with `ip` (iproute2), root (for the two networks), Python 3.12, and ciris-server 0.7.11 or later (with a
debug build of it, RUST_MIN_STACK=8388608, as in CIRISServer's CI). `--first-with ROOT PYTHON` makes the first home with
another version of the agent (its checkout and its Python), so that the home the second place joins is from before.

Exit 0 when every check passed. DIR has both homes, both logs and report.json.
"""

import argparse
import asyncio
import base64
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import httpx

from tools.qa_runner.modules.interact_outcome import require_reply
from tools.qa_runner.node_claim import claim_like_the_wizard, claim_node, wait_for_claim_pin

REPO = Path(__file__).resolve().parents[2]
BRAIN, NODE = "http://127.0.0.1:8080", "http://127.0.0.1:4243"
USER, PASSWORD = "two-places-user", "qa_test_password_12345"
#: An agent that is woken up by the ritual and is always asked before it stops: the default one does neither. Its role is
#: short because the first step of the ritual quotes the role, and the voice check refuses a prompt in which 32
#: characters of the request stand in the identity too. With Echo's own template the ritual never ends (3.1.3).
TEMPLATE = """name: fern
description: A gardener
role_description: gardener
permitted_actions: [observe, speak, tool, reject, ponder, defer, memorize, recall, forget, task_complete]
cognitive_state_behaviors:
  wakeup: {enabled: true}
  shutdown: {mode: always_consent, rationale: it is always asked}
"""
#: What crosses is asked for every five seconds by the brain, and offered at once by the node.
CROSSES_S = 90.0


#: For `kept`, of the table of nodes.
KEPT_NODES = "SELECT lower(scope) || ' ' || node_id, node_id, node_type, attributes"


class Failed(Exception):
    """The check cannot go on."""


def kept(rows: Iterable[Tuple[str, str, str, Any]]) -> Dict[str, Tuple[str, Any]]:
    """Of the nodes in a store, those the agent keeps in all its places: the type and the attributes of each."""
    from ciris_engine.logic.persistence.models.kept_nodes import is_kept
    from ciris_engine.schemas.services.graph_core import NodeType

    types = {t.value for t in NodeType}  # the node has some of its own in there
    held = ((k, i, t, a if isinstance(a, dict) else json.loads(a)) for k, i, t, a in rows if t in types)
    return {k: (t, a) for k, i, t, a in held if is_kept(NodeType(t), i)}


def until(what: str, ask: Callable[[], Any], seconds: float, every: float = 1.0) -> Any:
    """What `ask` answers once it is something. A connection that fails is "not yet"."""
    deadline, last = time.monotonic() + seconds, ""
    while time.monotonic() < deadline:
        try:
            got = ask()
            if got:
                return got
        except (httpx.HTTPError, Failed) as exc:
            last = f" (last: {exc})"
        time.sleep(every)
    raise Failed(f"waited {seconds:.0f} s for {what}{last}")


class Place:
    """One home, and the agent that runs on it."""

    def __init__(self, number: int, out: Path, dials: str = "") -> None:
        self.name = ("", "one", "two")[number]
        self.address = f"10.77.0.{number}"
        self.network = f"ciris-{self.name}"
        self.dir = out / self.name
        self.home = self.dir / "home"
        self.new_home()
        self.dials = dials
        #: What its process has in its environment beside the usual.
        self.also: Dict[str, str] = {}
        self.token = ""
        self.kept: Set[str] = set()
        self.process: Optional["subprocess.Popen[bytes]"] = None
        self.runs = 0
        # A thread is in the network it entered, and so is every connection that it opens.
        self._inside = ThreadPoolExecutor(1, initializer=self._enter)

    def _enter(self) -> None:
        with open(f"/run/netns/{self.network}", encoding="utf-8") as network:
            os.setns(network.fileno(), os.CLONE_NEWNET)

    def inside(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return self._inside.submit(call, *args, **kwargs).result()

    def new_home(self) -> None:
        """An empty home, with the template of the story. What was there is gone."""
        shutil.rmtree(self.home, ignore_errors=True)
        (self.home / "ciris_templates").mkdir(parents=True)
        (self.home / "ciris_templates" / "fern.yaml").write_text(TEMPLATE, encoding="utf-8")

    @property
    def output(self) -> Path:
        return self.dir / f"agent-{self.runs}.txt"

    def said(self, words: str) -> List[str]:
        """The lines with `words` in the log of this run."""
        log = self.dir / "logs" / "latest.log"
        return [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if words in line]

    def start(self, root: Path = REPO, python: str = sys.executable) -> None:
        self.runs += 1
        self.token = ""
        env = dict(os.environ)
        env.update(
            HOME=str(self.dir),
            CIRIS_HOME=str(self.home),
            CIRIS_LOG_DIR=str(self.dir / "logs"),
            CIRIS_TESTING_MODE="true",
            CIRIS_API_RATE_LIMIT_ENABLED="false",
            CIRIS_DISABLE_TASK_APPEND="1",
            CIRIS_TRACE_RUN_KIND="qa",
            PYTHONUNBUFFERED="1",
            PLACE_LISTEN=f"{self.address}:4242",
            PLACE_DIALS=self.dials,
        )
        for name in ("CIRIS_CONFIGURED", "CIRIS_DATA_DIR", "CIRIS_DB_URL"):
            env.pop(name, None)
        env.update(self.also)
        agent = [python, str(REPO / "tools/qa_runner/two_places_agent.py"), str(root / "main.py")]
        with open(self.output, "wb") as output:
            self.process = subprocess.Popen(
                ["ip", "netns", "exec", self.network, *agent, "--adapter", "api", "--mock-llm", "--port", "8080"],
                env=env,
                cwd=root,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self, seconds: float = 90.0) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(seconds)
        except subprocess.TimeoutExpired:
            self.power_cut()

    def power_cut(self) -> None:
        if self.process is not None and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

    @contextmanager
    def store(self, mode: str = "ro") -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(f"file:{self.home}/data/ciris_engine.db?mode={mode}", uri=True)) as store:
            with store:
                yield store

    def keeps_in_its_store(self) -> Dict[str, Tuple[str, Any]]:
        with self.store() as store:
            return kept(store.execute(f"{KEPT_NODES} FROM cirisgraph_nodes").fetchall())

    def sleeps_two_hours(self) -> None:
        """Its last wakeup and its last stop are two hours further back: within the hour neither is asked about again.
        A home that was updated has agreed to a stop, too: since 3.1.5 the agent is asked however it is stopped."""
        with self.store("rw") as store:
            tasks = store.execute("SELECT task_id, created_at FROM cirislens_tasks WHERE task_id LIKE '%_SHARED_%'")
            for task_id, created_at in tasks.fetchall():
                before = datetime.fromisoformat(created_at.replace("Z", "+00:00")) - timedelta(hours=2)
                then = before.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                store.execute("UPDATE cirislens_tasks SET created_at = ? WHERE task_id = ?", (then, task_id))

    def try_ask(self, method: str, url: str, body: Optional[Any] = None, seconds: float = 60.0) -> Tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        answer: httpx.Response = self.inside(httpx.request, method, url, json=body, headers=headers, timeout=seconds)
        try:
            return answer.status_code, answer.json()
        except ValueError:
            return answer.status_code, answer.text

    def ask(self, method: str, url: str, body: Optional[Any] = None, seconds: float = 60.0) -> Any:
        if not self.running():
            raise Failed(f"the agent in place {self.name} is not running: see {self.output}")
        status, answer = self.try_ask(method, url, body, seconds)
        if status >= 300:
            raise Failed(f"{method} {url} in place {self.name}: {status} {str(answer)[:400]}")
        return answer

    # What a person does with it.

    def up(self) -> None:
        """Until the brain answers and its node listens."""
        until("the agent to answer", lambda: self.ask("GET", f"{BRAIN}/v1/system/health", seconds=10), 400)
        until("its node to answer", lambda: self.ask("GET", f"{NODE}/v1/health", seconds=10), 400)

    def login(self) -> None:
        def once() -> str:
            _, answer = self.try_ask("POST", f"{BRAIN}/v1/auth/login", {"username": USER, "password": PASSWORD})
            return str(answer.get("access_token") or "") if isinstance(answer, dict) else ""

        self.token = until(f"a sign-in in place {self.name}", once, 180, 2)

    def set_up(self) -> None:
        self.ask(
            "POST",
            f"{BRAIN}/v1/setup/complete",
            {
                "llm_provider": "openai",
                "llm_api_key": "test-key-for-qa",
                "llm_model": "gpt-4",
                "template_id": "fern",
                "enabled_adapters": ["api"],
                "adapter_config": {},
                "admin_username": USER,
                "admin_password": PASSWORD,
                "agent_port": 8080,
            },
            120,
        )

    def state(self) -> str:
        answer = self.ask("GET", f"{BRAIN}/v1/agent/status")
        return str(answer["data"]["cognitive_state"])

    def at_work(self, seconds: float = 300.0) -> None:
        until(f"place {self.name} to be at work", lambda: "WORK" in self.state().upper(), seconds, 2)

    def says(self, message: str) -> str:
        answer = self.ask("POST", f"{BRAIN}/v1/agent/interact", {"message": message}, 240)
        return require_reply(answer["data"])

    def keeps(self, node_id: str, attributes: Dict[str, Any], node_type: str = "concept") -> None:
        node = {"id": node_id, "type": node_type, "scope": "local", "attributes": attributes}
        self.ask("POST", f"{BRAIN}/v1/memory/store", {"node": node})
        self.kept.add(node_id)

    def knows(self, node_id: str) -> Optional[Dict[str, Any]]:
        status, answer = self.try_ask("GET", f"{BRAIN}/v1/memory/{node_id}")
        if status == 404:
            return None
        if status != 200:
            raise Failed(f"reading {node_id} in place {self.name}: {status} {str(answer)[:300]}")
        attributes = answer["data"]["attributes"]
        return dict(attributes) if isinstance(attributes, dict) else {}

    def finds(self, words: str) -> List[str]:
        """The ids of the memories with these words in them."""
        found = self.ask("POST", f"{BRAIN}/v1/memory/query", {"query": words, "type": "concept", "limit": 10})
        return [str(node["id"]) for node in found["data"]]

    def setting(self, key: str) -> Any:
        status, answer = self.try_ask("GET", f"{BRAIN}/v1/config/{key}")
        if status == 404:
            return None
        value = answer["data"]["value"]
        # The API wraps a value by its kind ({"string_value": …}).
        return next((v for v in value.values() if v is not None), None) if isinstance(value, dict) else value

    def consent(self) -> str:
        return str(self.ask("GET", f"{BRAIN}/v1/consent/status").get("stream"))


class Networks:
    """Two networks with one cable between them."""

    def __init__(self, places: List[Place]) -> None:
        self.places = places

    @staticmethod
    def _ip(*args: str) -> None:
        subprocess.run(["ip", *args], check=True, capture_output=True, text=True)

    def __enter__(self) -> "Networks":
        one, two = self.places
        for place in self.places:
            subprocess.run(["ip", "netns", "del", place.network], check=False, capture_output=True)
            self._ip("netns", "add", place.network)
        cable = ("link", "add", "cable", "netns", one.network, "type", "veth")
        self._ip(*cable, "peer", "name", "cable", "netns", two.network)
        for place in self.places:
            self._ip("-n", place.network, "addr", "add", f"{place.address}/24", "dev", "cable")
            self._ip("-n", place.network, "link", "set", "lo", "up")
        self.cable("up")
        return self

    def cable(self, state: str) -> None:
        for place in self.places:
            self._ip("-n", place.network, "link", "set", "cable", state)

    def __exit__(self, *_: Any) -> None:
        for place in self.places:
            place.stop(20)
            subprocess.run(["ip", "netns", "del", place.network], check=False, capture_output=True)


class Story:
    def __init__(self, one: Place, two: Place, networks: Networks) -> None:
        self.one, self.two, self.networks = one, two, networks
        self.checks: List[Dict[str, str]] = []
        self.began = time.monotonic()

    def say(self, words: str) -> None:
        print(f"[{time.monotonic() - self.began:6.0f} s] {words}", flush=True)

    def check(self, name: str, passed: bool, why: str = "") -> None:
        self.checks.append({"name": name, "status": "pass" if passed else "fail", "why": why})
        self.say(f"{'PASS' if passed else 'FAIL'}  {name}{': ' + why if why else ''}")

    def crosses(self, name: str, ask: Callable[[], Any], seconds: float = CROSSES_S) -> None:
        began = time.monotonic()
        try:
            until(name, ask, seconds, 0.5)
            self.check(name, True, f"after {time.monotonic() - began:.1f} s")
        except Failed as exc:
            self.check(name, False, str(exc))

    # The chapters.

    def the_first_place(self, root: Path, python: str) -> None:
        one = self.one
        one.start(root, python)
        self._made_mine(one, key_is_there=False)
        self.say("place one is claimed, set up and at work")
        one.keeps("garden-roses", {"content": "the roses want water on Fridays"})
        one.ask("PUT", f"{BRAIN}/v1/config/qa.two_places.tone", {"value": "calm", "reason": "from before"})

    def _made_mine(self, place: Place, key_is_there: bool) -> None:
        """A home nobody owns becomes the person's, as in the wizard: claimed, set up, at work."""
        place.up()
        claimed = place.inside(self._claim, place, key_is_there)
        if not claimed.ok:
            raise Failed(f"the claim: {claimed.step}: {claimed.detail}")
        place.set_up()
        place.login()
        place.at_work()

    @staticmethod
    def _claim(place: Place, key_is_there: bool) -> Any:
        """The person's key is made in the wizard's first step. It stays on a home that starts over."""
        homes = [str(place.home)]

        async def claim() -> Any:
            async with httpx.AsyncClient(timeout=60.0) as client:
                if not key_is_there:
                    return await claim_like_the_wizard(client, BRAIN, homes, USER, PASSWORD)
                pin, _ = await wait_for_claim_pin(homes, 120.0)
                return await claim_node(client, BRAIN, pin or "", USER, PASSWORD)

        return asyncio.run(claim())

    def again(self, place: Place) -> None:
        """The same home, on this version."""
        place.stop()
        place.start()
        place.up()
        place.login()
        place.at_work()

    def the_second_device(self) -> None:
        self._added(self.two, self.one)
        self.say("place two is the same person's second device, set up and at work")

    def _added(self, new: Place, known: Place) -> None:
        """A home nobody owns becomes the person's by the code of a device they have, as "Add this device" does."""
        new.start()
        new.up()
        self._joins(new, known)
        new.ask("POST", f"{NODE}/v1/auth/owner/password", {"username": USER, "password": PASSWORD})
        new.set_up()
        new.at_work()

    def _joins(self, two: Place, one: Place) -> None:
        """Add a device: the code from the first, the join on the second, the yes on the first."""
        code = one.ask("POST", f"{NODE}/v1/self/add-device", {})["code"]
        asked = two.ask("POST", f"{NODE}/v1/setup/add-device", {"code": code, "label": "the second home"})
        held = until(
            "the join to be shown on the first device",
            lambda: next(
                (r for r in one.ask("GET", f"{NODE}/v1/self/add-device")["requests"] if r["state"] == "held"), None
            ),
            120,
        )
        one.ask("POST", f"{NODE}/v1/self/add-device/{held['link']}/confirm", {})
        joined = until(
            "the second device to be the person's",
            lambda: self._joined(two.ask("GET", f"{NODE}/v1/setup/add-device")),
            180,
        )
        pickup = {"pickup": asked.get("session_pickup") or joined.get("session_pickup")}
        two.token = two.ask("POST", f"{NODE}/v1/setup/add-device/session", pickup)["access_token"]

    @staticmethod
    def _joined(status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if status.get("state") in ("denied", "failed", "expired"):
            raise Failed(f"the join ended: {json.dumps(status)[:400]}")
        return status if status.get("session") == "waiting" else None

    def agents(self, place: Place) -> List[Dict[str, Any]]:
        return list(place.ask("GET", f"{NODE}/v1/self/agents")["agents"])

    def one_agent(self) -> None:
        """The second home becomes a place of the agent on the first."""
        self.two.keeps("garden-tulips", {"content": "the tulips came in October"})
        self.check("one agent runs in two places", True, self._becomes_a_place())

    def _becomes_a_place(self) -> str:
        """Of the agent on the first home, the second."""
        one, two = self.one, self.two
        mine = until("the agent of place one", lambda: self._here(one), 120)
        until("place two to know it", lambda: any(a["agent"] == mine for a in self.agents(two)), 180, 2)
        two.ask("POST", f"{NODE}/v1/self/agents/{mine}/places", {}, 120)
        places = until(
            "the agent to run in two places",
            lambda: next(
                (a for a in self.agents(one) if a["agent"] == mine and self._lives_in_two(a["places"])),
                None,
            ),
            120,
        )
        return f"{len(places['places'])} places of {mine[-12:]}"

    def _here(self, place: Place) -> Optional[str]:
        """The agent that runs on this home."""
        return next((str(a["agent"]) for a in self.agents(place) if a["here"]), None)

    def _lists(self, place: Place, key: str) -> List[str]:
        """Where a home still counts this key among what is the owner's: as a live place, or as an agent of its own."""
        found = [
            f"place of {a['agent'][-12:]}"
            for a in self.agents(place)
            for p in a["places"]
            if p["key"] == key and p["live"]
        ]
        return found + ["an agent"] * sum(a["agent"] == key for a in self.agents(place))

    @staticmethod
    def _lives_in_two(places: List[Dict[str, Any]]) -> bool:
        return len(places) == 2 and all(p["live"] and p["reads"] for p in places)

    def what_one_knows_the_other_knows(self) -> None:
        one, two = self.one, self.two
        self.crosses("what the agent knew in place one is known in place two", lambda: two.knows("garden-roses"), 240)
        self.crosses("what it knew in place two is known in place one", lambda: one.knows("garden-tulips"), 240)
        self.crosses(
            "a setting made in place one is in force in two", lambda: two.setting("qa.two_places.tone") == "calm"
        )
        two.keeps("garden-apples", {"content": "the apple tree needs pruning"})
        self.crosses("a memory made in place two is recalled in one", lambda: one.knows("garden-apples"))
        one.ask("PUT", f"{BRAIN}/v1/config/qa.two_places.tone", {"value": "cheerful", "reason": "a change"})
        self.crosses(
            "a setting changed in place one is changed in two", lambda: two.setting("qa.two_places.tone") == "cheerful"
        )
        one.ask("DELETE", f"{BRAIN}/v1/memory/garden-apples?scope=local")
        self.crosses("a memory forgotten in place one is gone in two", lambda: two.knows("garden-apples") is None)

    def told_and_recalled(self) -> None:
        """The agent itself does it, not the API: it is told in one place and asked in the other."""
        words = "ripe in September"
        self.one.says(f"$memorize pears CONCEPT LOCAL {words}")
        node_id = until("the agent to have memorized it", lambda: self.one.finds(words), 30)[0]
        self.one.kept.add(node_id)
        self.crosses("what the agent memorized in place one is in two", lambda: self.two.knows(node_id))
        answer = self.two.says(f"$recall {words}")
        packed = answer.partition(":")[2]
        answer = base64.b64decode(packed).decode() if answer.startswith("CIRIS_MOCK_") else answer
        self.check("and it recalls it in place two", answer.count(words) > 1, answer[:300])

    def consent_is_one(self) -> None:
        one, two = self.one, self.two
        grant = {"user_id": "", "stream": "temporary", "categories": [], "reason": "two places"}
        one.ask("POST", f"{BRAIN}/v1/consent/grant", grant)
        self.crosses("what a person agreed to in place one holds in two", lambda: two.consent() == "temporary")
        two.ask("POST", f"{BRAIN}/v1/consent/revoke?reason=enough")
        self.crosses("what they withdrew in place two is withdrawn in one", lambda: one.consent() != "temporary")

    def apart(self, seconds: float) -> None:
        """The cable is out, and both go on."""
        one, two = self.one, self.two
        one.keeps("garden-shed", {"content": "the shed is green", "key": "under the pot"})
        self.crosses("both know the shed", lambda: two.knows("garden-shed"))
        self.networks.cable("down")
        self.say(f"the cable is out for {seconds:.0f} s")
        out = time.monotonic()
        one.keeps("garden-bees", {"content": "the bees are back"})
        two.keeps("garden-frogs", {"content": "the frogs are back"})
        one.keeps("garden-shed", {"content": "the shed is blue", "key": "under the pot"})
        time.sleep(3)
        two.keeps("garden-shed", {"content": "the shed is green", "key": "on the hook"})
        two.ask("DELETE", f"{BRAIN}/v1/memory/garden-roses?scope=local")
        for number in range(20):
            (one if number % 2 else two).keeps(f"garden-row-{number}", {"content": f"row {number}"})
        time.sleep(max(0.0, seconds - (time.monotonic() - out)))
        self.check(
            "apart, neither has what the other wrote",
            two.knows("garden-bees") is None and one.knows("garden-frogs") is None,
        )
        self.networks.cable("up")
        self.say("the cable is in again")
        self.crosses("what place one wrote alone is in two", lambda: two.knows("garden-bees"), 660)
        self.crosses("what place two wrote alone is in one", lambda: one.knows("garden-frogs"), 660)
        self.crosses("what place two forgot alone is gone in one", lambda: one.knows("garden-roses") is None, 660)

        def shed(place: Place) -> Tuple[Any, Any]:
            known = place.knows("garden-shed") or {}
            return known.get("content"), known.get("key")

        self.crosses(
            "both changes made to one memory at the same time stand",
            lambda: shed(one) == shed(two) == ("the shed is blue", "on the hook"),
            660,
        )

    def the_same(self, name: str) -> None:
        """Every memory of the story and the setting, asked for in both."""
        ids = sorted(self.one.kept | self.two.kept)

        def alike() -> bool:
            for node_id in ids:
                one, two = self.one.knows(node_id), self.two.knows(node_id)
                if one != two:
                    raise Failed(f"{node_id} is {one} in one and {two} in two")
            one, two = self.one.setting("qa.two_places.tone"), self.two.setting("qa.two_places.tone")
            if one != two:
                raise Failed(f"the setting is {one} in one and {two} in two")
            return True

        self.crosses(name, alike, 240)

    def _is_emptied(self, place: Place) -> None:
        """Start over, as in the app: what the home holds is gone but for its keys, and its process ends."""
        place.ask("POST", f"{NODE}/v1/system/data/reset-account", {"confirm": True, "reason": "two places"}, 120)
        until(f"place {place.name} to have stopped", lambda: not place.running(), 120)
        left = sorted(p.name for p in (place.home / "data").glob("*.db"))
        self.check(f"the stores of place {place.name} are gone", not left, ", ".join(left))

    def started_over(self) -> None:
        """The person starts the second home over, while the agent goes on in the first: a new store, the old keys.

        They add it again as they added it before. The first home cannot be started over so: the person's own key is
        there. Claimed with it, it is theirs again, but the two devices do not find each other, with or without an agent
        (ciris-server 0.7.10 and 0.7.11)."""
        one, two = self.one, self.two
        ids = sorted(i for i in one.kept | two.kept if one.knows(i) is not None)
        knew = {i: one.knows(i) for i in ids}
        gone = next(p["key"] for a in self.agents(two) if a["here"] for p in a["places"] if p["key"] != a["agent"])
        self._is_emptied(two)
        self.crosses(
            "the place that started over is gone from the first one's list", lambda: not self._lists(one, gone)
        )
        one.power_cut()  # asked to stop, it would have agreed, and `asleep_once` would find that
        one.start()
        one.up()
        one.login()
        one.at_work()
        self.check("and stays gone when that one starts again", not self._lists(one, gone))
        one.keeps("garden-snails", {"content": "the snails came out"})
        self._added(two, one)
        self.say(f"place two is the person's again, set up as new and at work: {self._becomes_a_place()}")

        def as_before(place: Place) -> bool:
            for node_id, attributes in knew.items():
                now = place.knows(node_id)
                if now != attributes:
                    raise Failed(f"in place {place.name} {node_id} is {now} and was {attributes}")
            return True

        self.crosses("started over, place two knows again what the agent knew", lambda: as_before(two), 300)
        self.crosses("and what it learned meanwhile", lambda: two.knows("garden-snails"))
        self.crosses(
            "and the setting it had is in force again", lambda: two.setting("qa.two_places.tone") == "cheerful"
        )
        self.check("place one has lost nothing", as_before(one))
        two.keeps("garden-hedge", {"content": "the hedge is cut"})
        self.crosses("what place two learns now is known in one", lambda: one.knows("garden-hedge"))

    def awake_once(self) -> None:
        """The power goes in both, and comes back in both at once. Nobody was asked whether to stop: once the agent has
        agreed to that, it is not asked again for an hour, and `asleep_once` would find the question answered."""
        places = [self.one, self.two]
        for place in places:
            place.power_cut()
            place.sleeps_two_hours()
        for place in places:
            place.start()
        for place in places:
            place.up()
            place.login()
            place.at_work()
        woke = [
            p.name for p in places if p.said("laimed shared wakeup task") or p.said("claiming existing wakeup task")
        ]
        took = [p.name for p in places if p.said("The agent was woken up in another place it runs in")]
        self.check(
            "started together, the agent is woken up once",
            (len(woke), len(took)) == (1, 1),
            f"woken up in {woke}, taken over in {took}",
        )

    def asleep_once(self) -> None:
        """Both are asked to stop at once."""
        places = [self.one, self.two]
        body = {"reason": "the two places are moved", "confirm": True, "force": False}
        for place in places:
            place.ask("POST", f"{BRAIN}/v1/system/shutdown", body)
        until("both to have stopped", lambda: not any(p.running() for p in places), 240)
        asked = [p.name for p in places if p.said("Created normal shutdown task")]
        took = [p.name for p in places if p.said("The agent decided on its shutdown in another place it runs in")]
        self.check(
            "asked to stop together, the agent decides once",
            (len(asked), len(took)) == (1, 1),
            f"decided in {asked}, taken over in {took}",
        )

    def the_stores(self, name: str) -> None:
        """Every node that the agent keeps in all its places, as each has it in its store."""

        def alike() -> bool:
            one, two = self.one.keeps_in_its_store(), self.two.keeps_in_its_store()
            differ = [k for k in sorted(set(one) | set(two)) if one.get(k) != two.get(k)]
            if differ or not one:
                raise Failed("; ".join(f"{k}: {one.get(k)} / {two.get(k)}" for k in differ[:3])[:1500])
            return True

        self.crosses(name, alike)

    def tell(self, first_with: Optional[Tuple[Path, str]], apart: float) -> None:
        self.the_first_place(*(first_with or (REPO, sys.executable)))
        if first_with:
            self.again(self.one)
            self.say("the home from before runs on this version")
        self.the_second_device()
        self.one_agent()
        self.what_one_knows_the_other_knows()
        self.told_and_recalled()
        self.consent_is_one()
        self.apart(apart)
        self.the_same("both places know and want the same")
        self.started_over()
        self.awake_once()
        self.the_same("and still do after a start")
        self.the_stores("the two stores hold the same of the agent")
        self.asleep_once()


def told(story: Story, tell: Callable[[], None], out: Path) -> int:
    """The story to its end, or to where it cannot go on, with a report.json in `out`. 0 when every check passed."""
    ended = "finished"
    try:
        tell()
    except (Failed, httpx.HTTPError, KeyError, AssertionError) as exc:
        ended = f"{type(exc).__name__}: {exc}"
        story.check("the story was told to its end", False, ended)
    report = {"at": datetime.now(timezone.utc).isoformat(), "ended": ended, "checks": story.checks}
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    failed = [c for c in story.checks if c["status"] != "pass"]
    story.say(f"{len(story.checks) - len(failed)} of {len(story.checks)} checks passed")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="a new folder for the homes, the logs and the report")
    parser.add_argument("--first-with", nargs=2, metavar=("ROOT", "PYTHON"), help="make the first home with this agent")
    parser.add_argument("--apart", type=float, default=60.0, help="how long the cable is out, in seconds")
    args = parser.parse_args()
    out = args.out.resolve()
    first_with = (Path(args.first_with[0]).resolve(), args.first_with[1]) if args.first_with else None
    one, two = Place(1, out), Place(2, out, dials="10.77.0.1:4242")
    with Networks([one, two]) as networks:
        story = Story(one, two, networks)
        return told(story, lambda: story.tell(first_with, args.apart), out)


if __name__ == "__main__":
    sys.exit(main())
