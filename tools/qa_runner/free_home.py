"""The free tools in a home as a person has it: chosen in the setup, used, switched off, and the same after a restart.

One device without a network (Linux, root: it gets a network namespace of its own). The services on the internet aren't there, which is what this looks at as well: the
assistant gets to work without them, no thought waits long, and the log has no error of them.
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

from tools.qa_runner.two_places import BRAIN, PASSWORD, USER, Networks, Place, Story, told, until

FREE = ("weather", "navigation", "web_search")


class Alone(Networks):
    """A network of its own for the one device, with nothing in it but the device."""

    def __enter__(self) -> "Alone":
        network = self.places[0].network
        subprocess.run(["ip", "netns", "del", network], check=False, capture_output=True)
        self._ip("netns", "add", network)
        self._ip("-n", network, "link", "set", "lo", "up")
        self._ip("-n", network, "addr", "add", f"{self.places[0].address}/24", "dev", "lo")
        return self


class Home(Place):
    def set_up(self) -> None:
        self.ask(
            "POST",
            f"{BRAIN}/v1/setup/complete",
            {
                "llm_provider": "openai",
                "llm_api_key": "test-key-for-qa",
                "llm_model": "gpt-4",
                "template_id": "fern",
                "enabled_adapters": ["api", *FREE],
                "adapter_config": {"PUBLIC_API_CONTACT_EMAIL": "ana@example.com"},
                "admin_username": USER,
                "admin_password": PASSWORD,
                "agent_port": 8080,
                "location_city": "Nairobi",
                "location_country": "Kenya",
                "location_latitude": -1.2833,
                "location_longitude": 36.8167,
                "timezone": "Africa/Nairobi",
            },
            120,
        )


class FreeHome(Story):
    def adapters(self) -> Dict[str, List[str]]:
        """By their type, the ids under which they are loaded."""
        found: Dict[str, List[str]] = {}
        for adapter in self.one.ask("GET", f"{BRAIN}/v1/system/adapters")["data"]["adapters"]:
            if adapter["adapter_type"] in FREE:
                found.setdefault(adapter["adapter_type"], []).append(adapter["adapter_id"])
        return found

    def tools(self) -> List[str]:
        return [t["name"] for t in self.one.ask("GET", f"{BRAIN}/v1/system/tools")["data"]]

    def errors(self) -> List[str]:
        log = self.one.dir / "logs" / "incidents_latest.log"
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        words = ("weather", "navigation", "web_search", "RESUME", "ENRICHMENT", "open service", "scheduler")
        return [line for line in lines if any(word in line for word in words)]

    def healthy(self) -> str:
        answer = self.one.ask("GET", f"{BRAIN}/v1/system/health")["data"]
        ill = [name for name, s in (answer.get("services") or {}).items() if s.get("available") != s.get("healthy")]
        return f"{answer.get('status')}, not healthy: {ill or 'none'}"

    def around(self, refresh: bool = False) -> Dict[str, Any]:
        """What the app's page "Around you" is told: the readings, and when each was taken."""
        asked = f"{BRAIN}/v1/system/adapters/context-enrichment?refresh={str(refresh).lower()}"
        answer: Dict[str, Any] = self.one.ask("GET", asked, None, 60)["data"]
        return answer

    def nobody_was_asked(self, when: str) -> None:
        """The setup says so: nothing is sent before the person asks."""
        there = list(self.around()["entries"])
        self.check(f"the weather is not looked up {when}", "weather:weather:my_location" not in there, str(there))

    def believed(self) -> Dict[str, str]:
        """Where each part of the assistant takes the person to be; empty where it says nothing."""
        readings = self.around(refresh=True)["entries"]
        about = " ".join(t.get("description") or "" for t in self.one.ask("GET", f"{BRAIN}/v1/system/tools")["data"])
        me = self.one.ask("GET", f"{BRAIN}/v1/auth/me")["user_id"]
        noted = self.one.knows(f"preferences/{me}") or {}
        return {
            "the settings": self.one.ask("GET", f"{BRAIN}/v1/setup/location").get("display_name") or "",
            "the weather": (readings.get("weather:weather:my_location") or {}).get("place", ""),
            "the map": (readings.get("navigation:navigation:my_location") or {}).get("name", ""),
            "what the tools say of themselves": (
                about.split("The person lives in ")[1].split(".")[0] if "The person lives in " in about else ""
            ),
            "what it has noted of the person": noted.get("location") or "",
        }

    def everybody(self, what: str, town: str) -> None:
        said = self.believed()
        right = all(town in where if town else not where for where in said.values())
        self.check(what, right, ", ".join(f"{who}: {where or 'nothing'}" for who, where in said.items()))

    def the_place(self) -> None:
        """Said in the setup, changed, and taken back, while the tools go on that came with the start."""
        one = self.one
        self.everybody("everybody has the place of the setup", "Nairobi")
        lima = {"city": "Lima", "region": "Lima Province", "country": "Peru", "country_code": "PE"}
        where = {"latitude": -12.0432, "longitude": -77.0282, "timezone": "America/Lima"}
        self.check(
            "a new place is kept", bool(one.ask("POST", f"{BRAIN}/v1/setup/location", {**lima, **where})["success"])
        )
        old = [key for key, entry in self.around()["entries"].items() if "Nairobi" in str(entry)]
        self.check("nothing is shown of the old one any more", not old, str(old or ""))
        self.everybody("and everybody has the new one", "Lima")

        first = self.around(refresh=True).get("cached_at") or {}
        time.sleep(1.1)
        kept, anew = self.around().get("cached_at") or {}, self.around(refresh=True).get("cached_at") or {}
        self.check("opening the page asks nobody", bool(first) and kept == first, str(first))
        self.check("Refresh asks again", bool(anew) and all(anew[key] > first[key] for key in first), str(anew))

        self.check("the place is taken back", bool(one.ask("DELETE", f"{BRAIN}/v1/setup/location")["success"]))
        self.everybody("and nobody has one", "")
        self.check("nor is it in the settings file", "Lima" not in (one.home / ".env").read_text(encoding="utf-8"))
        self.again(one)
        self.everybody("nor after a restart", "")

    def looks(self, when: str, wanted: List[str], at_home: bool = True) -> None:
        there = self.adapters()
        self.check(
            f"{when}: each switched-on adapter runs once",
            {k: len(v) for k, v in there.items()} == {w: 1 for w in wanted},
            str(there),
        )
        names = self.tools()
        kinds = {"weather": "weather:", "navigation": "navigation:", "web_search": "web:"}
        right = all(any(n.startswith(kinds[k]) for n in names) == (k in wanted) for k in FREE)
        self.check(
            f"{when}: their tools are there, and no others",
            right and len(names) == len(set(names)),
            f"{len(names)} tools",
        )
        self.check(
            f"{when}: at home is {'known' if at_home else 'not known'}",
            ("weather:my_location" in names) == (at_home and "weather" in wanted)
            and ("navigation:my_location" in names) == (at_home and "navigation" in wanted),
        )
        self.say(f"      health: {self.healthy()}")
        for line in self.errors():
            print("        | " + line[:230], flush=True)

    def tell(self) -> None:
        one = self.one
        one.start()
        self._made_mine(one, key_is_there=False)
        self.say("set up, with the three switched on")
        self.looks("after the setup", list(FREE))
        env = (one.home / ".env").read_text(encoding="utf-8") if (one.home / ".env").exists() else ""
        self.check("the e-mail address of an older app is not kept", "ana@example.com" not in env)

        began = time.monotonic()
        said = one.says('$tool set_reminder text="water the plants" at=09:00 repeat=daily')
        self.check("a question is answered without the internet", bool(said), f"after {time.monotonic() - began:.1f} s")
        self.nobody_was_asked("with a thought")

        self.again(one)
        self.looks("after a restart", list(FREE))
        self.nobody_was_asked("at a start")
        planned = one.ask("GET", f"{BRAIN}/v1/scheduler/tasks")["data"]["tasks"]
        self.check(
            "the reminder is still there",
            [t["name"] for t in planned] == ["water the plants"],
            str([t["name"] for t in planned]),
        )

        self.the_place()
        self.looks("without a place", list(FREE), at_home=False)

        ident = self.adapters()["weather"][0]
        gone = one.ask("DELETE", f"{BRAIN}/v1/system/adapters/{ident}")["data"]
        self.check("the weather is switched off", bool(gone["success"]), ident)
        until("its tools to go", lambda: not [n for n in self.tools() if n.startswith("weather:")], 30)
        self.looks("after switching it off", ["navigation", "web_search"], at_home=False)
        self.again(one)
        self.looks("after another restart", ["navigation", "web_search"], at_home=False)

        on = one.ask(
            "POST",
            f"{BRAIN}/v1/system/adapters/weather",
            {"config": {"adapter_type": "weather", "enabled": True}, "auto_start": True, "persist": True},
        )["data"]
        self.check("and on again", bool(on.get("success", True)), str(on)[:120])
        self.looks("after switching it on again", list(FREE), at_home=False)
        lima = {"city": "Lima", "country": "Peru", "country_code": "PE", "latitude": -12.0432, "longitude": -77.0282}
        one.ask("POST", f"{BRAIN}/v1/setup/location", lima)
        self.everybody("one switched on later hears of the place as well", "Lima")
        self.again(one)
        self.looks("and after the next restart", list(FREE))


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="a new folder for the home, the logs and the report")
    out = parser.parse_known_args()[0].out.resolve()
    one = Home(1, out)
    with Alone([one]) as networks:
        story = FreeHome(one, one, networks)
        return told(story, story.tell, out)


if __name__ == "__main__":
    sys.exit(main())
