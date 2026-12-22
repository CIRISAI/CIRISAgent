"""The restart check: a desktop leg's agent is stopped and started again on what the wizard saved.

An agent that lost its saved key still answers from memory until it stops (run 51080430490: `.env` held an empty
OPENAI_API_KEY and the question was answered), and then does not start again. So this stops the leg's agent, starts
it the way the leg did, and asks the live probe's questions of the new process.

- The runner's own provider keys (`*_API_KEY`) are taken out of the new process's environment: a person's computer
  has none, and one of them would hide a home without a key.
- The log gate reads the first agent's logs after the suites. The home's `logs` directory is copied before the stop
  and put back at the end; the second agent's output is `agent-restart.log` in the evidence.

    python -m tools.qa_runner.harness_restart_check --agent-python <venv python> --home <home> --report <json>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Mapping

from tools.qa_runner import harness_adapters as host
from tools.qa_runner import harness_live_probe as probe

START_WITHIN_S = 180.0


def restart_env(base: Mapping[str, str], home: Path) -> Dict[str, str]:
    """The leg's own agent environment, less every provider key of the machine that runs the check."""
    env = {k: v for k, v in base.items() if not k.upper().endswith("_API_KEY")}
    env.update({"PYTHONUNBUFFERED": "1", "CIRIS_HOME": str(home), "CIRIS_TESTING_MODE": "true"})
    return env


def _restart(python: str, home: Path, log: Path, report: probe.Report) -> bool:
    """Stop the leg's agent and start it again; True when the new one serves. The new pid replaces the old one in
    the leg's pidfile, so the leg's teardown stops it if this check does not."""
    pidfile = home.parent / host.AGENT_PID
    if not report.add("was_running", pidfile.is_file(), f"pidfile {pidfile}"):
        return False
    t0 = time.monotonic()
    stopped = f"{host._stop(pidfile)} in {time.monotonic() - t0:.0f}s"
    free, said = host._free_ports(60.0, "harness restart")
    if not report.add("stopped", free, f"{stopped}; ports free: {free}" + ("" if free else f": {said}")):
        return False
    argv: List[str] = [python, "-m", "main", "--adapter", "api", "--port", str(host.AGENT_PORT)]
    t0 = time.monotonic()
    proc = host._start(argv, restart_env(host._agent_env(), home), log, pidfile, home.parent.parent, cwd=home.parent)
    waits = [f"http://127.0.0.1:{host.AGENT_PORT}/v1/system/health", f"http://127.0.0.1:{host.NODE_PORT}/v1/setup/status"]
    while time.monotonic() - t0 < START_WITHIN_S:
        if proc.poll() is not None:
            break
        waits = [u for u in waits if not host._http_ok(u)]
        if not waits:
            return report.add("started_again", True, f"served after {time.monotonic() - t0:.0f}s")
        time.sleep(1)
    how = f"exited ({proc.returncode})" if proc.poll() is not None else f"never served {waits}"
    return report.add("started_again", False,
                      f"{how} after {time.monotonic() - t0:.0f}s{probe._saved_names(str(home))}; {host._tail(log)}")


def check(python: str, home: Path, log: Path, provider: str, model: str) -> probe.Report:
    report = probe.Report()
    logs, kept = home / "logs", home.parent / "logs-first-start"
    shutil.rmtree(kept, ignore_errors=True)
    if logs.is_dir():
        shutil.copytree(logs, kept, symlinks=True)
    try:
        if _restart(python, home, log, report):
            asked = probe.probe(f"http://127.0.0.1:{host.AGENT_PORT}", 120, 180, provider, model, "", bool(provider), str(home))
            report.tests.extend(asked.tests)
    finally:
        t0 = time.monotonic()
        said = host._stop(home.parent / host.AGENT_PID, grace_s=60.0)
        report.add("last_stop", True, f"{said} in {time.monotonic() - t0:.0f}s")  # said, not judged
        if kept.is_dir():
            shutil.rmtree(logs, ignore_errors=True)
            shutil.copytree(kept, logs, symlinks=True, dirs_exist_ok=True)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent-python", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--model", default=os.environ.get("HARNESS_MODEL", ""))
    args = ap.parse_args()
    provider, _, model = args.model.partition(":")
    if provider in ("", "mock"):
        print("the restart check needs a real provider: the mock model is not saved in the home", file=sys.stderr)
        return 2
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    report = check(args.agent_python, Path(args.home), out.parent / "agent-restart.log", provider, model)
    out.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    for case in report.tests:
        print(f"{case.status:7s} {case.name}: {case.why}", flush=True)
    return 0 if report.tests and all(c.status == "passed" for c in report.tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
