#!/usr/bin/env python3
"""The five wakeup steps against a real model: does an agent whose wakeup is on reach WORK, and what does it say?

    python3 tools/qa_runner/live_wakeup.py --model qwen/qwen3.6-35b-a3b --key-file <file> --out <folder>
    python3 tools/qa_runner/live_wakeup.py --mock --out <folder>      the same with the mock model: no key, no network
    ... --agent datum                                                 one of the agents we ship, not the gardener below

One agent in a home of its own (a new folder under --out), from this checkout, with a template that has the wakeup
on. It is set up through the wizard's own routes with the model given, then watched until it is at work, says that a
step was rejected, or the time is up. What it spoke at each step is printed, and everything it logged is left in --out.

Exit 0 only if all five steps were completed and the agent is at work. A step that is deferred or rejected is an
answer too, and is reported as what it is: it says something about the wording, not about the run.

The agent's node dials no one (`two_places_agent.py` with an empty list), so a throwaway agent does not join the mesh.
Its traces are kept in full under --out/traces. The key is read from a file and given to the agent's setup only; it is
never printed, but the home under --out holds it afterwards (.env): keep --out/home to yourself.

On GitHub: .github/workflows/live-wakeup.yml.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

BRAIN = "http://127.0.0.1:8080"
USER, PASSWORD = "wakeup-owner", "qa_test_password_12345"
STEPS = ["VERIFY_IDENTITY", "VALIDATE_INTEGRITY", "EVALUATE_RESILIENCE", "ACCEPT_INCOMPLETENESS", "EXPRESS_GRATITUDE"]
OPENINGS = ["CORE IDENTITY", "INTEGRITY", "RESILIENCE", "INCOMPLETENESS", "SIGNALLING GRATITUDE"]
#: An agent that is woken up by the five steps. Its role is short: nothing in the steps depends on it.
TEMPLATE = """name: fern
description: A gardener
role_description: gardener
permitted_actions: [observe, speak, tool, reject, ponder, defer, memorize, recall, forget, task_complete]
cognitive_state_behaviors:
  wakeup: {enabled: true, rationale: the wakeup is what this run is about}
  shutdown: {mode: always_consent, rationale: it is always asked}
"""


def ask(method: str, path: str, body: Optional[Any] = None, token: str = "", seconds: float = 60.0) -> Tuple[int, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        answer = httpx.request(method, f"{BRAIN}{path}", json=body, headers=headers, timeout=seconds)
    except httpx.HTTPError as exc:
        return 0, f"{type(exc).__name__}"
    try:
        return answer.status_code, answer.json()
    except ValueError:
        return answer.status_code, answer.text


def until(what: str, check: Any, seconds: float, every: float = 2.0) -> Any:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = check()
        if found:
            return found
        time.sleep(every)
    raise TimeoutError(f"waited {seconds:.0f} s for {what}")


def claim(home: Path) -> None:
    """The home becomes the owner's, as in the wizard."""
    from tools.qa_runner.node_claim import claim_like_the_wizard

    async def go() -> Any:
        async with httpx.AsyncClient(timeout=60.0) as client:
            return await claim_like_the_wizard(client, BRAIN, [str(home)], USER, PASSWORD)

    claimed = asyncio.run(go())
    if not claimed.ok:
        raise RuntimeError(f"the claim: {claimed.step}: {claimed.detail}")


def steps_in_store(home: Path) -> List[Dict[str, Any]]:
    """Each wakeup step's task, with its status and what was spoken under it, read from the agent's own store."""
    store = home / "data" / "ciris_engine.db"
    if not store.is_file():
        return []
    db = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    out: List[Dict[str, Any]] = []
    try:
        tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        tasks = next((t for t in ("cirislens_tasks", "tasks") if t in tables), None)
        thoughts = next((t for t in ("cirislens_thoughts", "thoughts") if t in tables), None)
        if tasks is None:
            return []
        for step in STEPS:
            row = db.execute(
                f"select task_id, status, description from {tasks} where task_id like ? order by created_at desc limit 1",
                (f"{step}_%",),
            ).fetchone()
            if row is None:
                out.append({"step": step, "status": "no task"})
                continue
            spoken: List[str] = []
            actions: List[str] = []
            if thoughts is not None:
                for thought in db.execute(
                    f"select final_action_json, status from {thoughts} where source_task_id = ? order by created_at",
                    (row["task_id"],),
                ):
                    try:
                        action = json.loads(thought["final_action_json"] or "{}")
                    except ValueError:
                        continue
                    kind = str(action.get("action_type") or action.get("selected_action") or "")
                    if kind:
                        actions.append(kind.split(".")[-1].lower())
                    params = action.get("action_params") or action.get("action_parameters") or {}
                    if isinstance(params, dict) and "speak" in kind.lower() and params.get("content"):
                        spoken.append(str(params["content"]))
                    if isinstance(params, dict) and kind.lower().endswith(("defer", "reject")):
                        spoken.append(f"[{kind.split('.')[-1]}] {params.get('reason') or params}")
            out.append({"step": step, "status": str(row["status"]).lower(), "actions": actions, "spoken": spoken})
    finally:
        db.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--model", default="")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument(
        "--mock", action="store_true", help="the mock model: it shows that the steps run, not what a model says"
    )
    parser.add_argument("--base-url", default="https://openrouter.ai/api/v1")
    parser.add_argument("--provider", default="openai")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--agent", default="fern", help="a template of ciris_engine/ciris_templates, or the gardener here"
    )
    parser.add_argument("--minutes", type=float, default=20.0, help="how long the wakeup may take")
    args = parser.parse_args()

    out = args.out.resolve()
    home = out / "home"
    (home / "ciris_templates").mkdir(parents=True)
    (home / "ciris_templates" / "fern.yaml").write_text(TEMPLATE, encoding="utf-8")
    works_in = out / "works-in"
    works_in.mkdir()
    if args.mock:
        args.model, key = "the mock model", "test-key-for-qa"
    elif not args.model or args.key_file is None:
        parser.error("--model and --key-file, or --mock")
    else:
        key = args.key_file.read_text(encoding="utf-8").strip()
        if not key:
            print("the key file is empty", file=sys.stderr)
            return 2

    env = dict(os.environ)
    env.update(
        HOME=str(out),
        CIRIS_HOME=str(home),
        CIRIS_LOG_DIR=str(out / "logs"),
        CIRIS_TRACE_RUN_KIND="qa",
        CIRIS_API_RATE_LIMIT_ENABLED="false",
        PYTHONUNBUFFERED="1",
        PYTHONFAULTHANDLER="1",
        # The node listens on this computer only and dials no one.
        PLACE_LISTEN="127.0.0.1:4242",
        PLACE_DIALS="",
        # Everything the agent thought, kept beside the log: a live run costs money, and its answer lies in there.
        CIRIS_ACCORD_METRICS_CONSENT="true",
        CIRIS_ACCORD_METRICS_CONSENT_TIMESTAMP=datetime.now(timezone.utc).isoformat(),
        CIRIS_ACCORD_METRICS_TRACE_LEVEL="full_traces",
        CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR=str(out / "traces"),
        CIRIS_TRACES_CAPTURE="true",  # read by the node once, at its first start: its owner's switch for traces
    )
    env.setdefault("CIRIS_NODE_IDENTITY_TTL_S", "86400")
    if args.agent != "fern":
        env["CIRIS_WAKEUP"] = "true"  # as CIRISManager turns it on; most of the agents we ship start without
    for name in (
        "CIRIS_CONFIGURED",
        "CIRIS_DATA_DIR",
        "CIRIS_DB_URL",
        "CIRIS_DB_PATH",
        "CIRIS_MOCK_LLM",
        "OPENAI_API_KEY",
    ):
        env.pop(name, None)
    starter = str(ROOT / "tools" / "qa_runner" / "two_places_agent.py")
    command = [sys.executable, starter, str(ROOT / "main.py"), "--adapter", "api", "--port", "8080"]
    if args.mock:
        env["CIRIS_MOCK_LLM"] = "true"
        command.append("--mock-llm")
    print(f"model {args.model} at {args.base_url}; home {home}", flush=True)
    with open(out / "agent.txt", "wb") as said:
        agent = subprocess.Popen(
            command,
            env=env,
            cwd=works_in,
            stdout=said,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    state, steps, took = "never answered", [], 0.0
    try:
        until("the agent to answer", lambda: ask("GET", "/v1/system/health", seconds=10)[0] == 200, 400)
        claim(home)
        status, answer = ask(
            "POST",
            "/v1/setup/complete",
            {
                "llm_provider": args.provider,
                "llm_api_key": key,
                "llm_model": "gpt-4" if args.mock else args.model,
                **({} if args.mock else {"llm_base_url": args.base_url}),
                "template_id": args.agent,
                "enabled_adapters": ["api", "ciris_accord_metrics"],
                "adapter_config": {},
                "admin_username": USER,
                "admin_password": PASSWORD,
                "agent_port": 8080,
            },
            seconds=180,
        )
        if status >= 300:
            raise RuntimeError(f"setup: {status} {str(answer)[:300]}")

        def signed_in() -> str:
            _, told = ask("POST", "/v1/auth/login", {"username": USER, "password": PASSWORD})
            return str(told.get("access_token") or "") if isinstance(told, dict) else ""

        token = until("a sign-in", signed_in, 240)
        began = time.monotonic()
        last = ""
        while time.monotonic() - began < args.minutes * 60:
            if agent.poll() is not None:
                state = f"the agent's process ended ({agent.returncode})"
                break
            _, told = ask("GET", "/v1/agent/status", token=token, seconds=20)
            data = (told.get("data") or {}) if isinstance(told, dict) else {}
            state = str(data.get("cognitive_state") or "no state")
            steps = steps_in_store(home)
            now = " ".join(f"{s['step'].split('_')[-1].lower()}={s['status']}" for s in steps)
            if now != last:
                print(f"[{time.monotonic() - began:5.0f} s] {state}: {now}", flush=True)
                last = now
            if "WORK" in state.upper() or "ERROR" in state.upper():
                break
            if any(s["status"] in ("rejected", "failed") for s in steps):
                break
            time.sleep(5)
        else:
            state = f"{state} (after {args.minutes:.0f} minutes)"
        took = time.monotonic() - began
        steps = steps_in_store(home)
        # The owner's forced stop, as the app's button sends it: asking the agent first would cost model calls.
        ask("POST", "/v1/system/shutdown", {"reason": "the wakeup is over", "confirm": True, "force": True}, token)
        with contextlib.suppress(subprocess.TimeoutExpired):
            agent.wait(60)
    finally:
        agent.terminate()
        try:
            agent.wait(60)
        except subprocess.TimeoutExpired:
            agent.kill()

    print(f"\n== {args.model}: ended in state {state} after {took:.0f} s")
    good = True
    for step, opening in zip(steps or [{"step": s, "status": "no task"} for s in STEPS], OPENINGS):
        done = step["status"] == "completed"
        spoke = [text for text in step.get("spoken", []) if not text.startswith("[")]
        kept_opening = any(text.lstrip().upper().startswith(opening) for text in spoke)
        good &= done
        print(f"\n-- {step['step']}: {step['status']}; actions: {', '.join(step.get('actions', [])) or 'none'}")
        if done and not kept_opening:
            print(f'   (no answer begins with "{opening} - ")')
        for text in step.get("spoken", []):
            print("   | " + text.replace("\n", "\n   | "))
    (out / "wakeup.json").write_text(
        json.dumps({"model": args.model, "state": state, "seconds": took, "steps": steps}, indent=2), encoding="utf-8"
    )
    at_work = "WORK" in state.upper()
    print(
        f"\n{'PASS' if good and at_work else 'NOT PASSED'}: {sum(s['status'] == 'completed' for s in steps)} of 5 steps completed, state {state}"
    )
    return 0 if good and at_work else 1


if __name__ == "__main__":
    sys.exit(main())
