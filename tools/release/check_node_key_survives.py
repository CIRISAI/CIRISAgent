#!/usr/bin/env python3
"""Does a home keep its keys over a restart and over an update? A changed key makes the person a new device.

One scratch home, four starts:

  1. the published release (--from-version), first start; then claim and set up like the wizard
  2. the same release again              (restart)
  3. this checkout, installed over it    (update)
  4. this checkout again                 (restart)

After each start it reads `GET /v1/identity` on the node and compares every key id with the first reading. It fails
on a changed or missing key id. Public keys that differ are printed as a warning: not all of them promise to be fixed.

It also fails when a start of this checkout does not end by itself within 90 s of being told to, when a thread of the
node panicked on the way, or when the node did not get to the end of its stop, which its own mark in the home says. What
the node does last is lost then, and nothing else says so. This checkout is told to stop as soon as its node answers,
while the agent around it is still starting. And it fails when this system's node was built without the sign-in with
Google: it then answers with a refusal instead of sending the browser to Google.

NOT covered: Android and iOS, and switching AI on or off in an existing home.

The home is a directory of its own with every data-path key pinned to it; the script refuses to start when the ports
are in use. Test identities end by themselves (CIRIS_NODE_IDENTITY_TTL_S, on EVERY start: one start without it makes
the agent's record last a year).

  python tools/release/check_node_key_survives.py --work <empty dir> --from-version 3.0.10
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
import venv
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from tools.qa_runner.node_claim import claim_like_the_wizard  # noqa: E402

NODE_PORT = 4243
PORT = 8080
BASE, NODE = f"http://127.0.0.1:{PORT}", f"http://127.0.0.1:{NODE_PORT}"
USER, PASSWORD = "key-survival-owner", "Key-Survival-12345"  # test values for this scratch home only
KEY_IDS = ("node_key_id", "key_id", "key_material_key_id")
WINDOWS = os.name == "nt"
ASK_TO_STOP = f"from ciris_engine.desktop_server import ask_to_stop; print('asked to stop:', ask_to_stop({PORT}))"


class CheckFailed(RuntimeError):
    """The check says no, or could not run."""


def compare(before: Dict[str, str], after: Dict[str, str]) -> List[str]:
    """What is wrong with `after`; empty when every key id of `before` is still there and the same."""
    if not before.get("node_key_id"):
        return ["the first start gave no node_key_id, so there is nothing to compare"]
    return [
        f"{name} changed: {before[name]} -> {after.get(name) or '(missing)'}"
        for name in KEY_IDS
        if before.get(name) and after.get(name) != before[name]
    ]


def _busy(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _env(home: Path) -> Dict[str, str]:
    data = home / "data"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CIRIS_") and k != "PYTHONPATH"}
    env.update(
        CIRIS_HOME=str(home),
        CIRIS_DATA_DIR=str(data),
        CIRIS_DB_PATH=str(data / "ciris_engine.db"),
        SECRETS_DB_PATH=str(data / "secrets.db"),
        AUDIT_LOG_PATH=str(data / "audit_logs.jsonl"),
        CIRIS_NODE_IDENTITY_TTL_S="7200",
        CIRIS_TRACE_RUN_KIND="qa",
        CIRIS_TESTING_MODE="true",
        PYTHONUNBUFFERED="1",
        PYTHONUTF8="1",
    )
    return env


class Agent:
    def __init__(self, argv: List[str], cwd: Path, home: Path, log: Path, extra: Optional[Dict[str, str]] = None) -> None:
        for port in (PORT, NODE_PORT):
            if _busy(port):
                raise CheckFailed(f":{port} is in use; refusing to clash with another process")
        self.log = log
        self.python = argv[0]
        self.env = {**_env(home), **(extra or {})}
        with log.open("wb") as fh:
            self.proc = subprocess.Popen(
                argv, cwd=str(cwd), env=self.env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                start_new_session=not WINDOWS,
            )

    def identity(self, timeout_s: float = 300) -> Dict[str, str]:
        deadline = time.monotonic() + timeout_s
        said = "nothing"
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise CheckFailed(f"the agent exited with {self.proc.returncode}; see {self.log.name}")
            try:
                r = httpx.get(f"{NODE}/v1/identity", timeout=5)
                said = f"HTTP {r.status_code}"
                if r.status_code == 200:
                    doc = r.json()
                    doc = doc.get("data", doc)
                    return {k: v for k, v in doc.items() if isinstance(v, str) and v}
            except (httpx.HTTPError, ValueError) as exc:
                said = type(exc).__name__
            time.sleep(2)
        raise CheckFailed(f"the node never answered /v1/identity (last: {said}); see {self.log.name}")

    def wait_started(self, timeout_s: float = 180) -> None:
        """The node answers before the agent around it has finished starting. Releases up to 3.0.11 stop themselves
        when setup completes in that gap, so the check waits for the agent's own health, and a little longer."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{BASE}/v1/system/health", timeout=5).status_code == 200:
                    time.sleep(10)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(1)
        raise CheckFailed(f"the agent never answered /v1/system/health; see {self.log.name}")

    def stop(self) -> List[str]:
        """Tell it to stop, as the app does on Windows and a terminal elsewhere. What was wrong with the stop."""
        wrong: List[str] = []
        if self.proc.poll() is None and WINDOWS:
            # As the launcher does when the window closes, by its own code. In the agent's Python: this one has none
            # of its packages. Whether the agent goes is seen below.
            subprocess.run([self.python, "-c", ASK_TO_STOP], cwd=str(ROOT), env=self.env, timeout=120)
        elif self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGINT)
        try:
            self.proc.wait(90)
        except subprocess.TimeoutExpired:
            wrong.append("it was still running 90 s after it was told to stop")
            if WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)
            else:
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(30)
        for _ in range(60):
            if not _busy(NODE_PORT) and not _busy(PORT):
                return wrong
            time.sleep(1)
        raise CheckFailed("the ports are still held a minute after the stop")


def sign_in_with_google() -> List[str]:
    """What is wrong with the start of a sign-in with Google. The browser is not followed there."""
    answer = httpx.get(f"{NODE}/v1/auth/oauth/google/login", timeout=30, follow_redirects=False)
    to = answer.headers.get("location", "")
    if answer.status_code in (302, 303, 307) and to.startswith("https://accounts.google.com/"):
        return []
    return [f"the sign-in with Google answers {answer.status_code}, to {to.split('?')[0] or 'nowhere'}"]


def cut_off(home: Path) -> List[str]:
    """Did the node get to the end of its stop? It lays its mark down when it serves and takes it away as it stops."""
    mark = home / "data" / "serving.json"
    if not mark.exists():
        return []
    mark.unlink()  # the next start is judged by its own
    return ["the node was cut off in the middle of its stop: its mark is still there"]


def panics(*places: Path) -> int:
    """How often a thread of the node panicked, by the log files in these places. No answer of the API says so."""
    files = [f for place in places for f in (place.rglob("*log*") if place.is_dir() else [place]) if f.is_file()]
    return sum(f.read_bytes().count(b"panicked at") for f in files)


async def _claim_and_set_up(home: Path) -> None:
    async with httpx.AsyncClient() as client:
        outcome = await claim_like_the_wizard(client, BASE, [str(home)], USER, PASSWORD, node_url=NODE)
        if not outcome.ok:
            raise CheckFailed(f"the claim failed at {outcome.step}: {outcome.detail}")
        body = {
            "llm_provider": "openai", "llm_api_key": "test-key", "llm_model": "gpt-4", "template_id": "default",
            "enabled_adapters": ["api"], "adapter_config": {}, "admin_username": USER, "admin_password": PASSWORD,
            "agent_port": PORT,
        }  # fmt: skip
        status, text = 0, ""
        for _ in range(10):
            r = await client.post(f"{BASE}/v1/setup/complete", json=body, timeout=120)
            status, text = r.status_code, r.text[:300]
            if status != 409:  # 409: the owner binding is not readable yet
                break
            await asyncio.sleep(2)
        if status != 200:
            raise CheckFailed(f"setup did not complete: HTTP {status}: {text}")


def _run(argv: List[str]) -> None:
    print("$", " ".join(argv), flush=True)
    subprocess.run(argv, check=True)


def check(work: Path, from_version: str, server_wheel: Optional[Path] = None) -> List[str]:
    if work.exists() and any(work.iterdir()):
        raise CheckFailed(f"{work} is not empty; this check only runs in a home of its own")
    home = work / "home"
    home.mkdir(parents=True)
    venv.create(work / "venv", with_pip=True)
    bin_dir = work / "venv" / ("Scripts" if WINDOWS else "bin")
    python = str(bin_dir / ("python.exe" if WINDOWS else "python"))
    versions = "from importlib.metadata import version as v; print('installed: ciris-server', v('ciris-server'))"
    args = ["--adapter", "api", "--mock-llm", "--port", str(PORT)]
    # Not the `ciris-agent` launcher: on Windows it hands off to another process and exits, so nothing here could
    # stop it. `-m main` is the installed release's own entry, as the five-platform harness starts it.
    old = [python, "-m", "main", *args]
    new = [python, str(ROOT / "main.py"), *args]

    _run([python, "-m", "pip", "install", "-q", f"ciris-agent=={from_version}"])
    _run([python, "-c", versions])
    first: Optional[Dict[str, str]] = None
    problems: List[str] = []
    starts = (("first start", old, work), ("restart", old, work), ("update", new, ROOT), ("restart after update", new, ROOT))
    for n, (name, argv, cwd) in enumerate(starts, 1):
        if name == "update":
            _run([python, "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")])
            if server_wheel is not None:
                _run([python, "-m", "pip", "install", "-q", "--no-deps", "--force-reinstall", str(server_wheel)])
            _run([python, "-c", versions])
        told = panics(home / "logs")
        agent = Agent(argv, cwd, home, work / f"start{n}.log")
        try:
            got = agent.identity()
            print(f"{n}. {name}: " + ", ".join(f"{k}={got.get(k, '(none)')}" for k in KEY_IDS), flush=True)
            if first is None:
                first = got
                agent.wait_started()
                asyncio.run(_claim_and_set_up(home))
                time.sleep(15)  # the agent resumes after setup; a key minted there must be in the next reading
                got = agent.identity()
            problems += [f"{name}: {p}" for p in compare(first, got)]
            if name == "update":
                problems += [f"{name}: {p}" for p in sign_in_with_google()]
            for key in sorted(k for k in first if "pubkey" in k and got.get(k) != first[k]):
                print(f"::warning::{name}: {key} differs from the first start")
        except BaseException:
            try:
                agent.stop()
            except Exception as exc:  # noqa: BLE001 - the first failure is the one to report
                print(f"::warning::{name}: {exc}", flush=True)
            raise
        wrong = agent.stop()
        if fresh := panics(home / "logs", agent.log) - told:
            wrong.append(f"the node panicked, {fresh} time(s) in the logs")
        wrong += cut_off(home)
        for what in wrong:
            if argv is new:
                problems.append(f"{name}: {what}")
            else:  # the published release that is updated from: nothing to be mended here
                print(f"::warning::{name}: {what}")
    return problems


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work", type=Path, required=True, help="an empty or new directory")
    p.add_argument("--from-version", required=True, help="the published ciris-agent to start from")
    p.add_argument("--server-wheel", type=Path, help="update to this ciris-server wheel instead of the pinned one")
    a = p.parse_args()
    try:
        problems = check(a.work.resolve(), a.from_version, a.server_wheel)
    except (CheckFailed, subprocess.CalledProcessError) as exc:
        problems = [str(exc)]
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print("PASS: the key ids are the same after a restart, an update and another restart, it stops cleanly, and a sign-in with Google begins")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
