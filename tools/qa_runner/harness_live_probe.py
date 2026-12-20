"""The live-model probe: the one suite of the `five_platform_live` run spec (tools/qa_runner/harness_runs/).

    python -m tools.qa_runner.harness_live_probe --agent-url http://127.0.0.1:8080 --report evidence/linux/live.json

It runs after a with-AI card first run on a REAL provider (`model: openrouter:<model id>`): the wizard typed the
provider, the model and the key, and the agent woke up on them. This asks the agent one plain question through its
API, as the app's chat does, and reads back that a real model answered:

  agent_health     GET /v1/system/health answers 200
  signed_in        POST /v1/auth/login with the first run's own account
  not_mock         GET /v1/telemetry/unified lists no mock LLM service (a live run never falls back to mock)
  reached_work     the agent left WAKEUP within the limit (its wakeup steps are live LLM calls)
  answered         POST /v1/agent/interact returns a non-empty answer that is not a mock or an error line

Standard library only, on purpose: a phone leg has no agent venv, so this runs on the harness's own interpreter.
The report is the harness's `format: json` shape ({"tests": [{"name", "status", "why"}]}).
"""

from __future__ import annotations

import argparse
import json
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
MOCK_MARKS = ("[MOCK", "mock llm", "mockllm")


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


def probe(agent: str, work_within_s: float, answer_within_s: float) -> Report:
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

    deadline = time.monotonic() + work_within_s
    state: object = None
    while time.monotonic() < deadline:
        status, body = _call("GET", f"{agent}/v1/agent/status", None, token, 30)
        state = _data(body, "cognitive_state")
        if isinstance(state, str) and state.upper() == "WORK":
            break
        time.sleep(5)
    report.add("reached_work", isinstance(state, str) and state.upper() == "WORK",
               f"cognitive state {state!r} after up to {work_within_s:.0f}s (the wakeup steps are live LLM calls)")

    t0 = time.monotonic()
    status, body = _call("POST", f"{agent}/v1/agent/interact", {"message": QUESTION}, token, answer_within_s)
    answer = _data(body, "response")
    text = answer.strip() if isinstance(answer, str) else ""
    marked = [m for m in MOCK_MARKS if m in text.lower()]
    ok = status == 200 and bool(text) and not marked
    report.add("answered", ok, f"{status} in {time.monotonic() - t0:.1f}s: {text[:300]!r}"
               + (f" (mock marks {marked})" if marked else "") if status == 200 else f"{status} {body[:300]}")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent-url", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--work-within-s", type=float, default=300.0)
    ap.add_argument("--answer-within-s", type=float, default=240.0)
    args = ap.parse_args()
    report = probe(args.agent_url.rstrip("/"), args.work_within_s, args.answer_within_s)
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
