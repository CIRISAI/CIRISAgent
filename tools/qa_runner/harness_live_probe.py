"""The live-model probe: the one suite of the `five_platform_live` run spec (tools/qa_runner/harness_runs/).

    python -m tools.qa_runner.harness_live_probe --agent-url http://127.0.0.1:8080 --report evidence/linux/live.json

It runs after a with-AI card first run on a REAL provider (`model: openrouter:<model id>`): the wizard typed the
provider, the model and the key, and the agent woke up on them. This asks the agent one plain question through its
API, as the app's chat does, and reads back that a real model answered:

  agent_health     GET /v1/system/health answers 200
  signed_in        POST /v1/auth/login with the first run's own account
  not_mock         GET /v1/telemetry/unified lists no mock LLM service (a live run never falls back to mock)
  wizard_saved     with --by-wizard: GET /v1/setup/config names the asked provider and model and holds a key
  llm_set          otherwise: PUT /v1/setup/llm points the agent at the asked provider and model (the cards cannot pick it yet)
  reached_work     the agent left WAKEUP within the limit (its wakeup steps are live LLM calls)
  answered         POST /v1/agent/interact returns a non-empty answer that is not a mock or an error line

Standard library only, on purpose: a phone leg has no agent venv, so this runs on the harness's own interpreter.
The report is the harness's `format: json` shape ({"tests": [{"name", "status", "why"}]}).
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

#: The engine's first-run texts (ciris_harness.first_run.DEFAULT_TEXTS), as in five_platform_modular.yaml.
USERNAME = "qaadmin"
PASSWORD = "QaAdmin!2345"
QUESTION = "In one short sentence, what is the capital of France?"
MOCK_MARKS = ("[mock", "mock llm", "mockllm")
#: What the agent says instead of an answer when its model did not give one. A live probe that takes one of these
#: as an answer is green on a dead model (run 50665923035: "answered" passed on both).
NO_ANSWER_MARKS = ("i encountered an issue processing your request", "i can't answer right now", "rejected the api key")


@dataclass
class Case:
    name: str
    status: str  # passed | failed | error
    why: str = ""


@dataclass
class Report:
    tests: List[Case] = field(default_factory=list)

    def add(self, name: str, ok: bool, why: str) -> bool:
        self.tests.append(Case(name, "passed" if ok else "failed", why[:600]))
        return ok


def _call(method: str, url: str, body: Optional[object], token: str, timeout: float) -> Tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:600]
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, f"no answer: {e}"


def _member(text: str, *path: str) -> object:
    """One member of a JSON answer by path, or None: an answer of another shape is a failed read, not a crash."""
    try:
        node: object = json.loads(text)
    except ValueError:
        return None
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _data(text: str, key: str) -> object:
    """`key` under the API's `data` envelope, else at the top (login answers bare)."""
    inner = _member(text, "data", key)
    return inner if inner is not None else _member(text, key)


#: Where each provider answers, as the wizard has to have saved it.
PROVIDER_HOSTS = {
    "openrouter": "openrouter.ai",
    "deepinfra": "api.deepinfra.com",
    "together": "api.together.xyz",
    "groq": "api.groq.com",
}


def _saved_names(home: str) -> str:
    """Which provider settings the home's .env holds, in file order: `NAME=set` or `NAME=empty`, never a value.
    A name written twice shows twice: the last one is what a reload keeps."""
    if not home:
        return ""
    try:
        lines = (Path(home) / ".env").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        return f"; .env not read ({type(e).__name__})"
    names = []
    for line in lines:
        name, eq, value = line.strip().partition("=")
        if eq and not name.startswith("#") and any(k in name for k in ("OPENAI", "LLM", "API_KEY")):
            names.append(f"{name}={'set' if value.strip().strip(chr(34) + chr(39)) else 'empty'}")
    return f"; .env has {names}"


def _wizard_saved(agent: str, token: str, provider: str, model: str, home: str = "") -> Tuple[bool, str]:
    """The setup the wizard wrote names the asked provider and model, and holds a key (client 0.6.19 and later).

    Read, never written: setting the model here would hide a wizard that saved the wrong one."""
    status, body = _call("GET", f"{agent}/v1/setup/config", None, token, 30)
    url, got, held = (_data(body, k) for k in ("llm_base_url", "llm_model", "llm_api_key_set"))
    said = f"{status} provider={_data(body, 'llm_provider')!r} base_url={url!r} model={got!r} key_set={held!r}"
    host = PROVIDER_HOSTS.get(provider, "")
    right = status == 200 and got == model and held is True and (not host or host in str(url or ""))
    return right, said if right else f"{said}; asked {provider}:{model}{_saved_names(home)}"


def _set_llm(agent: str, token: str, provider: str, model: str, key_env: str) -> Tuple[bool, str]:
    """Point the agent at the asked provider through PUT /v1/setup/llm, the write the app's LLM Settings makes.

    The card first run cannot pick this provider yet: CSD-083's `provider` is on_device | local | openai |
    other_provider and the model does not follow the other-provider chips, so a desktop run picks `local` and a
    phone run types the key under `openai` (run 50665923035: connection errors on the desktops, 401 on the phones).
    Until the cards follow the chip, the live model is set here. The key is read from the environment, never from
    the command line, and never printed."""
    key = os.environ.get(key_env, "")
    if not key:
        return False, f"the environment has no {key_env}"
    status, body = _call("PUT", f"{agent}/v1/setup/llm",
                         {"llm_provider": provider, "llm_api_key": key, "llm_model": model}, token, 60)
    said = f"{status} provider={_data(body, 'provider')!r} base_url={_data(body, 'base_url')!r} model={_data(body, 'model')!r}"
    return status == 200, said if status == 200 else f"{status} {body[:200].replace(key, '[key]')}"


def _is_answer(text: str) -> Tuple[bool, str]:
    low = text.lower()
    marks = [m for m in MOCK_MARKS + NO_ANSWER_MARKS if m in low]
    return bool(text) and not marks, f" (not an answer: {marks})" if marks else ""


def probe(agent: str, work_within_s: float, answer_within_s: float, provider: str = "", model: str = "",
          key_env: str = "", by_wizard: bool = False, home: str = "") -> Report:
    report = Report()
    status, body = _call("GET", f"{agent}/v1/system/health", None, "", 15)
    if not report.add("agent_health", status == 200, f"{status} {body[:160]}"):
        return report

    status, body = _call("POST", f"{agent}/v1/auth/login", {"username": USERNAME, "password": PASSWORD}, "", 30)
    token = _data(body, "access_token")
    if not report.add("signed_in", status == 200 and isinstance(token, str) and bool(token),
                      f"{status} as {USERNAME}" if status == 200 else f"{status} {body[:200]}"):
        return report
    assert isinstance(token, str)

    status, body = _call("GET", f"{agent}/v1/telemetry/unified", None, token, 60)
    services = _member(body, "services")
    names = sorted(services) if isinstance(services, dict) else []
    llm = [n for n in names if "llm" in n.lower() or "openai" in n.lower()]
    mocks = [n for n in names if "mock" in n.lower()]
    report.add("not_mock", status == 200 and bool(names) and not mocks,
               f"{len(names)} services; LLM services {llm or 'none named'}; mock services {mocks or 'none'}"
               if status == 200 else f"{status} {body[:200]}")

    if provider and by_wizard:
        # A failure here is recorded and the question is still asked: whether the AI works is the other half.
        report.add("wizard_saved", *_wizard_saved(agent, token, provider, model, home))
    elif provider:
        ok, said = _set_llm(agent, token, provider, model, key_env)
        if not report.add("llm_set", ok, said):
            return report

    deadline = time.monotonic() + work_within_s
    state: object = None
    while time.monotonic() < deadline:
        status, body = _call("GET", f"{agent}/v1/agent/status", None, token, 30)
        state = _data(body, "cognitive_state")
        if isinstance(state, str) and state.upper().endswith("WORK"):  # "WORK" or "AgentState.WORK"
            break
        time.sleep(5)
    report.add("reached_work", isinstance(state, str) and state.upper().endswith("WORK"),
               f"cognitive state {state!r} after up to {work_within_s:.0f}s (the wakeup steps are live LLM calls)")

    # The new settings reach the runtime by a reload signal, so the first question may still meet the old model:
    # ask until a real answer comes or the limit passes, and say how many it took.
    t0 = time.monotonic()
    asked = 0
    ok, said = False, "never asked"
    while time.monotonic() - t0 < answer_within_s:
        asked += 1
        status, body = _call("POST", f"{agent}/v1/agent/interact", {"message": QUESTION}, token, 180)
        answer = _data(body, "response")
        text = answer.strip() if isinstance(answer, str) else ""
        ok, why = _is_answer(text) if status == 200 else (False, "")
        said = (f"{status} on question {asked}, {time.monotonic() - t0:.1f}s in: {text[:300]!r}{why}"
                if status == 200 else f"{status} {body[:300]}")
        if ok:
            break
        time.sleep(10)
    report.add("answered", ok, said)
    if ok and "paris" not in said.lower():
        report.add("answer_is_right", False, f"the answer does not name Paris: {said[:200]}")
    elif ok:
        report.add("answer_is_right", True, "the answer names Paris")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent-url", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--work-within-s", type=float, default=300.0)
    ap.add_argument("--answer-within-s", type=float, default=360.0)
    ap.add_argument("--model", default=os.environ.get("HARNESS_MODEL", ""),
                    help="<provider>:<model id>; set through PUT /v1/setup/llm before the question (default: HARNESS_MODEL)")
    ap.add_argument("--key-env", default="", help="the environment variable holding the key (default: by provider)")
    ap.add_argument("--by-wizard", action="store_true",
                    help="the wizard chose the model: check what it saved and set nothing (client 0.6.19 and later)")
    ap.add_argument("--home", default="", help="the agent's home when this machine can read it (a desktop leg)")
    args = ap.parse_args()
    provider, _, model = args.model.partition(":")
    if provider in ("", "mock"):
        provider = model = ""
    key_env = args.key_env or {"openrouter": "OPENROUTER_API_KEY", "anthropic": "ANTHROPIC_API_KEY",
                               "deepinfra": "DEEPINFRA_API_KEY"}.get(provider, "")
    report = probe(args.agent_url.rstrip("/"), args.work_within_s, args.answer_within_s, provider, model, key_env,
                   by_wizard=args.by_wizard, home=args.home)
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
