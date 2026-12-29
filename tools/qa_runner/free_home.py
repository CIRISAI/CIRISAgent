"""The free tools in a home as a person has it: chosen in the setup, used, switched off, and the same after a restart.

One device without a network. The services on the internet aren't there, which is what this looks at as well: the
assistant gets to work without them, no thought waits long, and the log has no error of them.
"""

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

from tools.qa_runner.private_pair import Hub, Person, Star
from tools.qa_runner.slow import Slow
from tools.qa_runner.two_places import BRAIN, PASSWORD, USER, Failed, Story, told, until

FREE = ("weather", "navigation", "web_search")


class Home(Person):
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

    def looks(self, when: str, wanted: List[str]) -> None:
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
            f"{when}: at home is known",
            ("weather:my_location" in names) == ("weather" in wanted)
            and ("navigation:my_location" in names) == ("navigation" in wanted),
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

        self.again(one)
        self.looks("after a restart", list(FREE))
        planned = one.ask("GET", f"{BRAIN}/v1/scheduler/tasks")["data"]["tasks"]
        self.check(
            "the reminder is still there",
            [t["name"] for t in planned] == ["water the plants"],
            str([t["name"] for t in planned]),
        )

        ident = self.adapters()["weather"][0]
        gone = one.ask("DELETE", f"{BRAIN}/v1/system/adapters/{ident}")["data"]
        self.check("the weather is switched off", bool(gone["success"]), ident)
        until("its tools to go", lambda: not [n for n in self.tools() if n.startswith("weather:")], 30)
        self.looks("after switching it off", ["navigation", "web_search"])
        self.again(one)
        self.looks("after another restart", ["navigation", "web_search"])

        on = one.ask(
            "POST",
            f"{BRAIN}/v1/system/adapters/weather",
            {"config": {"adapter_type": "weather", "enabled": True}, "auto_start": True, "persist": True},
        )["data"]
        self.check("and on again", bool(on.get("success", True)), str(on)[:120])
        self.looks("after switching it on again", list(FREE))
        self.again(one)
        self.looks("and after the next restart", list(FREE))


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--new", required=True, nargs=2, metavar=("AGENT", "SERVER"))
    args = parser.parse_args()
    out = args.out.resolve()
    Slow.prepare()
    one = Home(1, out, (Path(args.new[0]), args.new[1]))
    hub = Hub(out, args.new[1])
    with Star([one]) as networks:  # type: ignore[arg-type]
        try:
            hub.start(dict(os.environ))
            story = FreeHome(one, one, networks)
            return told(story, story.tell, out)
        finally:
            hub.stop()


if __name__ == "__main__":
    sys.exit(main())
