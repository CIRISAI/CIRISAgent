"""Run the Python agent once on a list of messages, with its mock model, and keep all that each of them did.

    unshare --net -- sh -c 'ip link set lo up && exec python record.py PLAN.json OUT [--agent TREE] [--site DIR]'

`unshare` gives it a network of its own, in which nobody else is: the agent takes port 8080, the mock model 9000. TREE is the checkout whose agent is
run (this one, unless told otherwise); DIR goes before everything else Python imports from, for another `ciris_server`. Needs what the agent needs.

PLAN: {"verbs": [..], "without": [adapters], "setup": {members of POST /v1/setup/complete}, "env": {..},
       "messages": [{"name": .., "message": .., "model": [{"schema": "EthicalDMAResult", "replies": [null, "text", {"status": 503}]}]}]}

`verbs`: the agent is made of the template `default` with these acts alone. `without`: as if these adapters had never been there. `model`: what the mock answers to the n-th question for that form while
the message is worked on; null is its own answer, and `<<own>>` in a text stands for it.

Kept in OUT: `plan.json`, `start/` (the store before the first message), and for each message `<name>/`: `answer.json` (HTTP), `asks.json` (each request
to the model as it came, with its reply), `events.json` (the reasoning stream), `rows.json` (the rows that are new or changed). Last `face.json`: what
the agent says of itself over HTTP after all of them. `cut.py` makes the files of the brain's tests from it.
"""

import argparse
import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx
import yaml
from cut import FACE

AGENT = "http://127.0.0.1:8080"
USER, PASSWORD = "ada", "a-long-test-password-1"
TABLES = {
    "cirislens_tasks": "task_id",
    "cirislens_thoughts": "thought_id",
    "cirislens_service_correlations": "correlation_id",
    "cirislens_audit_log": "entry_id",
    "cirisgraph_nodes": "node_id",
}


def keep(path: Path, what: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(what, indent=1, ensure_ascii=False), encoding="utf-8")


def with_verbs(template: str, verbs: list[str]) -> str:
    """The template without the lines of the other acts; not one other byte of it changes."""
    lines, kept, inside = template.splitlines(keepends=True), [], False
    for line in lines:
        inside = line.startswith("permitted_actions:") or (inside and line.startswith("- "))
        if not (inside and line.startswith("- ")) or line[2:].strip() in verbs:
            kept.append(line)
    made = "".join(kept)
    if sorted(yaml.safe_load(made)["permitted_actions"]) != sorted(verbs):
        raise SystemExit("the template does not permit each of these acts")
    return made


def without(tree: Path, adapters: list[str], here: Path) -> Path:
    """The same agent without these adapters. Every file gets a second name; symbolic links would not do, the agent looks where they lead."""
    unknown = [name for name in adapters if not (tree / "ciris_adapters" / name).is_dir()]
    if unknown:
        raise SystemExit(f"no such adapters: {unknown}")
    if not adapters:
        return tree

    def left_out(folder: str, names: list[str]) -> set[str]:
        not_it = adapters if Path(folder).name == "ciris_adapters" else [".git", "rust", "client", "apps", "tests"]
        return set(names) & {"__pycache__", *not_it}

    def name_again(file: str, second: str) -> None:
        try:
            os.link(file, second)
        except OSError:
            shutil.copy2(file, second)

    shutil.copytree(tree, here, ignore=left_out, copy_function=name_again, symlinks=True)
    return here


def rows(home: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Each row of the tables a message writes to, by table and key. Bytes as hex."""
    file = next((home / "data").glob("ciris_engine*.db"))
    store = sqlite3.connect(f"file:{file}?mode=ro", uri=True, timeout=10)
    store.row_factory = sqlite3.Row
    try:
        found: dict[str, dict[str, dict[str, Any]]] = {}
        for table, key in TABLES.items():
            # The names stand above; nothing of a message is in this text.
            for row in store.execute(f"select * from {table}"):  # noqa: S608  # nosec B608
                plain = {c: row[c].hex() if isinstance(row[c], bytes) else row[c] for c in row.keys()}
                found.setdefault(table, {})[row[key]] = plain
        return found
    finally:
        store.close()


def changed(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> dict[str, list[Any]]:
    return {t: [row for key, row in after.get(t, {}).items() if before.get(t, {}).get(key) != row] for t in TABLES}


async def until(what: str, check: Callable[[], Awaitable[Any]], within: float = 180.0, every: float = 0.5) -> Any:
    end, last = time.monotonic() + within, None
    while time.monotonic() < end:
        try:
            last = await check()
            if last:
                return last
        except (httpx.HTTPError, KeyError, ValueError) as e:
            last = repr(e)
        await asyncio.sleep(every)
    raise SystemExit(f"{what}: not within {within:.0f} s (last: {last})")


class Model:
    """The mock model, with some of its answers changed."""

    def __init__(self) -> None:
        self.changes: dict[str, list[Any]] = {}
        self.asked: dict[str, int] = {}
        self.lock = threading.Lock()

    def now(self, changes: Optional[list[dict[str, Any]]]) -> None:
        with self.lock:
            self.changes, self.asked = {c["schema"]: c["replies"] for c in changes or []}, {}

    def __call__(self, question: Any) -> str:
        from ciris_adapters.mock_llm.server import Refused, scripted_answer

        with self.lock:
            n = self.asked[question.schema] = self.asked.get(question.schema, 0) + 1
            replies = self.changes.get(question.schema) or []
            reply = replies[n - 1] if n <= len(replies) else None
        if isinstance(reply, dict):
            raise Refused(HTTPStatus(reply["status"]), "said so by the recorder")
        own = str(scripted_answer(question))
        return own if reply is None else str(reply).replace("<<own>>", own)


class Recording:
    def __init__(self, out: Path, tree: Path, site: Optional[Path], plan: dict[str, Any]) -> None:
        self.out, self.tree, self.site, self.plan = out, tree, site, plan
        self.home, self.wire, self.model = out / "home", out / "all_requests.jsonl", Model()
        self.events: list[dict[str, Any]] = []

    def environment(self, model_url: str, tree: Path) -> dict[str, str]:
        """Nothing of whoever runs this: no proxy, no setting of an agent, a home of its own."""
        ours = ("CIRIS", "MOCK_LLM")
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and not k.startswith(ours)}
        return env | {
            "PYTHONPATH": os.pathsep.join(str(p) for p in (self.site, tree) if p),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(self.out / "user"),
            "CIRIS_HOME": str(self.home),
            "CIRIS_LOG_DIR": str(self.out / "logs"),
            "CIRIS_API_RATE_LIMIT_ENABLED": "false",
            "CIRIS_EDGE_LISTEN_ADDR": "127.0.0.1:4242",
            "MOCK_LLM_URL": model_url,
            **self.plan.get("env", {}),
        }

    def asks(self, since: int) -> list[Any]:
        return [json.loads(line) for line in self.wire.read_text(encoding="utf-8").splitlines()[since:]]

    async def listen(self, client: httpx.AsyncClient) -> None:
        async with client.stream("GET", f"{AGENT}/v1/system/runtime/reasoning-stream", timeout=None) as r:
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    self.events.extend(json.loads(line[6:]).get("events") or [])

    async def sign_in(self, client: httpx.AsyncClient, began: float) -> None:
        """Claims the node, sets the agent up, signs in, and waits until it is at work."""
        from tools.qa_runner.node_claim import claim_like_the_wizard

        async def up() -> bool:
            return (await client.get("/v1/setup/status")).status_code == 200

        await until("the API", up)
        claim = await claim_like_the_wizard(client, AGENT, [str(self.home)], USER, PASSWORD, since=began)
        if not claim.ok:
            raise SystemExit(f"claiming: {claim.step} {claim.detail}")
        setup = {"llm_provider": "openai", "llm_api_key": "test-key-for-qa", "llm_model": "gpt-4", "agent_port": 8080}
        setup |= {"template_id": "default", "enabled_adapters": ["api"], "adapter_config": {}}
        setup |= {"admin_username": USER, "admin_password": PASSWORD, **self.plan.get("setup", {})}
        r = await client.post("/v1/setup/complete", json=setup)
        if r.status_code != 200:
            raise SystemExit(f"setting up: {r.status_code} {r.text[:300]}")

        async def token() -> Any:
            r = await client.post("/v1/auth/login", json={"username": USER, "password": PASSWORD})
            return r.status_code == 200 and r.json()["access_token"]

        client.headers["authorization"] = f"Bearer {await until('signing in', token, every=2.0)}"

        async def at_work() -> bool:
            r = await client.get("/v1/agent/status")
            return "WORK" in str(r.json()["data"]["cognitive_state"]).upper()

        await until("the state WORK", at_work, within=300.0)

    async def message(self, client: httpx.AsyncClient, m: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
        here, heard, began = len(self.asks(0)), len(self.events), time.time()
        self.model.now(m.get("model"))
        r = await client.post("/v1/agent/interact", json={"message": m["message"]})
        seconds, folder = round(time.time() - began, 2), self.out / m["name"]

        async def over() -> bool:
            """No thought waits or is being thought, and nothing more was asked or told for a second: on a busy machine one question takes longer."""
            then = (self.wire.stat().st_size, len(self.events))
            await asyncio.sleep(1.0)
            thoughts = rows(self.home)["cirislens_thoughts"].values()
            at_rest = not any(t["status"] in ("pending", "processing") for t in thoughts)
            return at_rest and then == (self.wire.stat().st_size, len(self.events))

        await until("the end of the work", over, within=90.0, every=0)
        after, asked = rows(self.home), self.asks(here)
        keep(folder / "answer.json", {"sent": m, "status": r.status_code, "body": r.json(), "seconds": seconds})
        keep(folder / "asks.json", asked)
        keep(folder / "events.json", self.events[heard:])
        keep(folder / "rows.json", changed(before, after))
        said = r.json().get("data") or {}
        print(
            f"{m['name']}: {r.status_code} {said.get('outcome')}, {len(asked)} questions to the model, {seconds} s",
            flush=True,
        )
        return after

    async def run(self) -> None:
        from ciris_adapters.mock_llm.schemas import MockLLMConfig
        from ciris_adapters.mock_llm.server import MockLLMServer

        for folder in ("home/ciris_templates", "user", "logs"):
            (self.out / folder).mkdir(parents=True)
        keep(self.out / "plan.json", self.plan)
        tree = without(self.tree, self.plan.get("without", []), self.out / "tree")
        if "verbs" in self.plan:
            template = (tree / "ciris_engine" / "ciris_templates" / "default.yaml").read_text(encoding="utf-8")
            (self.home / "ciris_templates" / "default.yaml").write_text(
                with_verbs(template, self.plan["verbs"]), encoding="utf-8"
            )
        server = MockLLMServer(MockLLMConfig(record_file=self.wire), port=9000, answer=self.model)
        server.start()
        began = time.time()
        command = [sys.executable, str(tree / "main.py"), "--adapter", "api", "--mock-llm", "--port", "8080"]
        with (self.out / "agent.log").open("w", encoding="utf-8") as log:
            agent = subprocess.Popen(
                command,
                env=self.environment(server.base_url, tree),
                cwd=self.home,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        try:
            async with httpx.AsyncClient(base_url=AGENT, timeout=400.0, trust_env=False) as client:
                await self.sign_in(client, began)
                print(f"at work after {time.time() - began:.0f} s", flush=True)
                ear = asyncio.create_task(self.listen(client))
                await asyncio.sleep(2)
                before = rows(self.home)
                keep(self.out / "start" / "rows.json", changed({}, before))
                for m in self.plan["messages"]:
                    before = await self.message(client, m, before)
                said = {path: await client.get(path) for path in FACE}
                keep(
                    self.out / "face.json",
                    {path: {"status": r.status_code, "body": r.json()} for path, r in said.items()},
                )
                ear.cancel()
        finally:
            agent.send_signal(signal.SIGTERM)
            try:
                agent.wait(60)
            except subprocess.TimeoutExpired:
                agent.kill()
            server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--agent", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--site", type=Path)
    given = parser.parse_args()
    if given.out.exists():
        raise SystemExit(f"{given.out} is there already")
    tree, site = given.agent.resolve(), given.site.resolve() if given.site else None
    sys.path[:0] = [str(p) for p in (site, tree) if p]
    plan = json.loads(given.plan.read_text(encoding="utf-8"))
    asyncio.run(Recording(given.out.resolve(), tree, site, plan).run())


if __name__ == "__main__":
    main()
