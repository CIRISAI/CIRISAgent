#!/usr/bin/env python3
"""What of a person is left on disk after "Reset account", "Wipe signing key", and "Reset this device"?

An embedded install (node + agent) is set up like the wizard does it, is told four marker words (a provider key, a
chat, a memory, a setting), and is stopped. Then, once for each of the node's two routes, from the same saved state:
press it, wait for the process to end, and look at what is left; start again, ask whether it comes up as a first run,
stop, and search every file again. The home begins with the database of an agent up to 2.8, which the first start has to
set aside (#1447) and a reset has to clear with the rest. The `.env` must go at once. Data may wait for the restart when the answer says so
(Windows does not delete a file in use), and must be gone after it.

"Reset this device" is the sign-in screen's, for somebody who can't sign in: the app asks the node to stop, waits, and
deletes the home's files itself. That works only once the whole process has ended, the agent with the node.

RUNS ONLY WHERE THERE IS NOTHING TO LOSE: a wipe deletes keys, and a node can reach the default home (~/ciris) from
another one. It refuses to start outside CI unless --sealed says that this is a container of its own.

  python tools/release/check_reset_clears.py --work <empty dir> --sealed
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from tools.qa_runner.node_claim import claim_like_the_wizard  # noqa: E402

AGENT, NODE = "http://127.0.0.1:8080", "http://127.0.0.1:4243"
USER, PASSWORD = "reset-owner", "Reset-Owner-12345"  # test values for this throwaway home only
MARKS = {"provider key": "PROBEKEY7731", "chat": "zebraquartz", "memory": "lanternfish", "setting": "mapleorbit",
         "old database": "copperfinch"}  # fmt: skip
NOTE = "reset_pending.json"
FEATURE = "node:reset-clears-assistant-files"
WINDOWS = os.name == "nt"
#: What the app deletes, by name (CIRISClient LocalDataWipe.desktop.kt).
THE_APP_DELETES = (
    ".env", "ceg", "claim_pin", "config", "data", "data_archive", "identity", "keys", "logs", "secrets",
    "startup_python_hashes.json", "databases", "archive", "prior_mesh.json", "owner_last_confirmed.json",
    "calls_over.json", ".device_auth_session.json", "audit_keys", ".secrets", ".ciris_keys",
)  # fmt: skip
SIGN_IN_SCREEN = "reset-this-device"
ROUTES = {
    "reset-account": {"confirm": True},
    "wipe-signing-key": {"confirm": True, "confirm_key_loss": True, "confirm_wallet_loss": True},
}


class Install:
    def __init__(self, work: Path) -> None:
        self.work, self.person = work, work / "person"
        self.home = self.person / "ciris"
        (work / "cwd").mkdir(parents=True)
        self.person.mkdir()
        self._leave_an_old_database()

    def _leave_an_old_database(self) -> None:
        """What an agent up to 2.8 left behind: tables of its own in the file that is Persist's today."""
        (self.home / "data").mkdir(parents=True)
        with closing(sqlite3.connect(self.home / "data" / "ciris_engine.db")) as db, db:
            for table in ("tasks", "thoughts", "graph_nodes"):
                db.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, content TEXT)")
            db.execute("INSERT INTO tasks VALUES ('t1', ?)", (MARKS["old database"],))

    def start(self, name: str) -> "subprocess.Popen[bytes]":
        env = {k: v for k, v in os.environ.items() if not k.startswith("CIRIS_") and k != "PYTHONPATH"}
        env.update(HOME=str(self.person), USERPROFILE=str(self.person), CIRIS_NODE_IDENTITY_TTL_S="7200",
                   CIRIS_TRACE_RUN_KIND="qa", CIRIS_TESTING_MODE="true", PYTHONUNBUFFERED="1", PYTHONUTF8="1",
                   CIRIS_DEVICE_CLASS="laptop")  # fmt: skip
        with (self.work / f"{name}.log").open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "main", "--adapter", "api", "--mock-llm", "--port", "8080"],
                cwd=self.work / "cwd", env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=not WINDOWS,
            )  # fmt: skip
        for _ in range(300):
            if process.poll() is not None:
                raise RuntimeError(f"{name}: the agent exited with {process.returncode}")
            try:
                if all(httpx.get(u, timeout=4).status_code == 200 for u in (f"{NODE}/v1/identity", f"{AGENT}/v1/system/health")):
                    time.sleep(10)
                    return process
            except httpx.HTTPError:
                pass
            time.sleep(1)
        self.stop(process)
        raise RuntimeError(f"{name}: never answered")

    @staticmethod
    def stop(process: "subprocess.Popen[bytes]") -> None:
        if process.poll() is None:
            if WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
            else:
                os.killpg(process.pid, signal.SIGINT)
            try:
                process.wait(60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(30)
        time.sleep(5)

    def left(self) -> Dict[str, List[str]]:
        """Every file under the home, with the markers found in it."""
        out = {}
        for path in sorted(p for p in self.home.rglob("*") if p.is_file()):
            data = path.read_bytes()
            out[path.relative_to(self.home).as_posix()] = [k for k, v in MARKS.items() if v.encode() in data]
        return out


def _sign_in() -> str:
    r = httpx.post(f"{AGENT}/v1/auth/login", json={"username": USER, "password": PASSWORD}, timeout=60)
    return str(r.json().get("access_token") or "") if r.status_code == 200 else ""


async def _set_up(home: Path) -> None:
    async with httpx.AsyncClient() as client:
        claimed = await claim_like_the_wizard(client, AGENT, [str(home)], USER, PASSWORD, node_url=NODE)
        if not claimed.ok:
            raise RuntimeError(f"the claim failed at {claimed.step}: {claimed.detail}")
        body = {"llm_provider": "openai", "llm_api_key": "sk-" + MARKS["provider key"], "llm_model": "gpt-4",
                "template_id": "default", "enabled_adapters": ["api"], "adapter_config": {}, "admin_username": USER,
                "admin_password": PASSWORD, "agent_port": 8080}  # fmt: skip
        for _ in range(10):
            r = await client.post(f"{AGENT}/v1/setup/complete", json=body, timeout=120)
            if r.status_code != 409:
                break
            await asyncio.sleep(2)
        if r.status_code != 200:
            raise RuntimeError(f"setup: HTTP {r.status_code}: {r.text[:300]}")


def _tell_it_things() -> None:
    who = {"Authorization": f"Bearer {_sign_in()}"}
    node = {"id": "m1", "type": "concept", "scope": "local", "attributes": {"created_by": "t", "content": MARKS["memory"]}}
    for method, path, body in (
        ("POST", "/v1/agent/interact", {"message": "remember " + MARKS["chat"]}),
        ("POST", "/v1/memory/store", {"node": node}),
        ("PUT", "/v1/config/probe.word", {"value": MARKS["setting"]}),
    ):
        r = httpx.request(method, AGENT + path, json=body, headers=who, timeout=120)
        if r.status_code != 200:
            raise RuntimeError(f"{path}: HTTP {r.status_code}: {r.text[:200]}")


def _show(install: Install, title: str) -> Dict[str, List[str]]:
    files = install.left()
    print(f"  {title}:", *(f"    {name}{'   <<< ' + ', '.join(m) if m else ''}" for name, m in files.items()), sep="\n")
    return files


def _starts_as_new(install: Install, name: str) -> List[str]:
    problems: List[str] = []
    process = install.start(name)
    try:
        status = httpx.get(f"{AGENT}/v1/setup/status", timeout=30).json()["data"]
        said = {k: status.get(k) for k in ("is_first_run", "config_exists", "setup_required")}
        print(f"  after the restart: {said}")
        if said != {"is_first_run": True, "config_exists": False, "setup_required": True}:
            problems.append(f"not a first run after the restart: {said}")
        if _sign_in():
            problems.append("the old sign-in still works")
    finally:
        install.stop(process)
    return problems


def _press_on_the_sign_in_screen(install: Install) -> List[str]:
    process = install.start(f"{SIGN_IN_SCREEN}-before")
    problems: List[str] = []
    try:
        answer = httpx.post(f"{NODE}/v1/system/local-shutdown", timeout=30)
        print(f"  HTTP {answer.status_code}: {answer.text[:200]}")
        asked = time.monotonic()
        try:
            print(f"  ended by itself with {process.wait(20)}, {time.monotonic() - asked:.1f} s after it was asked")
        except subprocess.TimeoutExpired:
            problems.append("the agent stayed when the app had its node stop")
        for name in THE_APP_DELETES:
            path = install.home / name
            try:
                shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
            except OSError as exc:
                problems.append(f"{name} could not be deleted: {type(exc).__name__}: {exc}")
    finally:
        install.stop(process)
    problems += [f"{name} still holds {', '.join(m)}" for name, m in _show(install, "left").items() if m]
    return problems + _starts_as_new(install, f"{SIGN_IN_SCREEN}-after")


def _press(install: Install, route: str) -> List[str]:
    process, waits = install.start(f"{route}-before"), False
    problems: List[str] = []
    try:
        named = FEATURE in httpx.get(f"{NODE}/v1/federation/conformance", timeout=30).text
        who = {"Authorization": f"Bearer {_sign_in()}"}
        r = httpx.post(f"{NODE}/v1/system/data/{route}", json=ROUTES[route], headers=who, timeout=60)
        data = r.json().get("data", {}) if r.status_code == 200 else {}
        print(f"  HTTP {r.status_code}; feature word: {named}; not_removed: {data.get('not_removed', '(no such member)')}")
        waits = data.get("finishes_on_restart") is True
        print(f"  finishes_on_restart: {data.get('finishes_on_restart', '(no such member)')}")
        print(f"  said: {data.get('message', r.text[:300])}")
        if not named:
            problems.append(f"the node does not name {FEATURE}")
        if r.status_code != 200 or data.get("success") is not True:
            problems.append(f"HTTP {r.status_code}, success {data.get('success')}")
        try:
            print(f"  ended by itself with {process.wait(30)}")
        except subprocess.TimeoutExpired:
            problems.append("the process did not end by itself")
    finally:
        install.stop(process)
    files = _show(install, "left")
    if ".env" in files:
        problems.append(".env is still there")
    if not waits:
        problems += [f"{name} still holds {', '.join(m)}, and nothing waits" for name, m in files.items() if m]
    if waits != (NOTE in files):
        problems.append(f"finishes_on_restart is {waits} but {NOTE} is {'there' if NOTE in files else 'not there'}")
    if route == "wipe-signing-key" and not waits and any(name.startswith("identity/") for name in files):
        problems.append("identity/ is still there")
    problems += _starts_as_new(install, f"{route}-after")
    files = _show(install, "left after the restart")
    problems += [f"after the restart {name} still holds: {', '.join(m)}" for name, m in files.items() if m]
    if NOTE in files:
        problems.append(f"{NOTE} is still there after the restart")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--sealed", action="store_true", help="this is a container with nothing of anyone's in it")
    args = parser.parse_args()
    if not (args.sealed or os.environ.get("GITHUB_ACTIONS") == "true"):
        print("refused: this deletes keys; run it in CI, or in a container of its own with --sealed")
        return 2
    install = Install(args.work.resolve())
    process = install.start("setup")
    try:
        asyncio.run(_set_up(install.home))
        time.sleep(15)
        _tell_it_things()
        time.sleep(5)
    finally:
        install.stop(process)
    found = {m for marks in install.left().values() for m in marks}
    if found != set(MARKS):
        print(f"the search cannot be trusted: before any reset it finds only {sorted(found)}")
        return 1
    saved = install.work / "saved"
    shutil.copytree(install.person, saved, symlinks=True)
    bad = 0
    for route in (SIGN_IN_SCREEN, *ROUTES):
        print(f"== {route}")
        shutil.rmtree(install.person)
        shutil.copytree(saved, install.person, symlinks=True)
        press = _press_on_the_sign_in_screen(install) if route == SIGN_IN_SCREEN else _press(install, route)
        for problem in press:
            bad += 1
            print(f"::error::{route}: {problem}")
    print("nothing of the person is left" if not bad else f"{bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
