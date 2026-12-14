"""The bring-up probe: the one suite of the `five_platform_bringup` run spec (tools/qa_runner/harness_runs/).

    python3 -m tools.qa_runner.harness_probe --node-url http://127.0.0.1:8080 --test-url http://127.0.0.1:8091 \
        --report evidence/linux/bringup.json

It proves the leg the agent's PlatformHost brought up is the one a first run would start from, and drives nothing:
no wizard, no login. It reads four facts and writes them in the harness's `format: json` shape
({"tests": [{"name", "status", "why"}]}), so each is a row of the leg's record:

  agent_health    GET <node>/v1/system/health answers 200
  agent_fresh     GET <node>/v1/setup/status says setup is still required (a fresh home: nothing was claimed)
  app_answers     GET <test>/health answers
  app_on_setup    GET <test>/screen is Setup (the first-run screen of a fresh home)

The card first run (mode `run`, target `new_id`) replaces this once the cards reach this repo
(ciris-harness.json, the `cards_bundle` TODO).
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import BaseModel

from tools.qa_runner.harness_screen import AutomationScreen, ScreenError


class ProbeCase(BaseModel):
    name: str
    status: Literal["passed", "failed", "error"]
    why: str = ""


class ProbeReport(BaseModel):
    tests: List[ProbeCase]


def _get_json(url: str, timeout: float = 10.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400]
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, f"no answer: {e}"


def _setup_required(body: str) -> Optional[bool]:
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    data = doc.get("data") if isinstance(doc, dict) else None
    value = data.get("setup_required") if isinstance(data, dict) else None
    return value if isinstance(value, bool) else None


def probe(node_url: str, test_url: str) -> ProbeReport:
    cases: List[ProbeCase] = []
    code, body = _get_json(f"{node_url}/v1/system/health")
    cases.append(ProbeCase(name="agent_health", status="passed" if code == 200 else "failed",
                           why=f"GET /v1/system/health -> {code}" + ("" if code == 200 else f": {body[:200]}")))
    code, body = _get_json(f"{node_url}/v1/setup/status")
    required = _setup_required(body) if code == 200 else None
    cases.append(ProbeCase(
        name="agent_fresh",
        status="passed" if required is True else ("failed" if required is False else "error"),
        why=f"GET /v1/setup/status -> {code}, data.setup_required = {required}"
        + ("" if required is not None else f": {body[:200]}"),
    ))
    drv = AutomationScreen(base_url=test_url)
    try:
        drv.health()
        cases.append(ProbeCase(name="app_answers", status="passed", why=f"GET {test_url}/health answered"))
        landed = drv.screen()
        cases.append(ProbeCase(name="app_on_setup", status="passed" if landed == "Setup" else "failed",
                               why=f"the app shows {landed!r}"))
    except ScreenError as e:
        cases.append(ProbeCase(name="app_answers", status="failed", why=str(e)))
    return ProbeReport(tests=cases)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--node-url", required=True)
    ap.add_argument("--test-url", required=True)
    ap.add_argument("--report", required=True)
    args = ap.parse_args(argv)
    rep = probe(args.node_url.rstrip("/"), args.test_url.rstrip("/"))
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rep.model_dump_json(indent=1) + "\n", encoding="utf-8")
    for c in rep.tests:
        print(f"{c.status.upper():7} {c.name}: {c.why}")
    return 0 if all(c.status == "passed" for c in rep.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
