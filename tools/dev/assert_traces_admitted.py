#!/usr/bin/env python3
"""Fail unless the traces this agent sealed were admitted to its node's store.

WHAT THIS GATE ASSERTS ON SERVER 0.6, AND WHAT IT DOES NOT.

Admission, two facts, kept apart:

  kept    Every trace the agent sealed in the run is held by the node. The agent's seal returns only after
          persist kept the trace, and logs it (`[SEAL] sealed thought=... trace_id=... (N trace_events, ...)`).
          The gate does not take that log line as the proof: it reads the node (`GET /v1/traces`, owner session)
          and requires each sealed trace_id to be listed, with the component count the agent sealed.
  shared  With `--expect-shared` (the owner's consent stands): the node accepted the signed trace:complete row
          for each sealed trace (`[SHARE] ... shared=shared`). `not_consented:<stance>` fails only under
          `--expect-shared`; `refused:<token>` always fails, because a refusal is not a stance.

Reach is NOT asserted. 0.6 has no sender-side fact that another node holds a trace: there is no receipt and no
delivery_status. The only true answer is the receiver's, and the route for it does not exist yet. Until it does,
this gate says so in its output and in its verdict file (`reach: not_asserted_on_0.6`); it does not infer reach
from anything local. The former gate (assert_traces_reached_canonical.py) read a receipt route that 0.6 removed.

A gate that cannot read is not a gate that passed. Every "could not read" path exits nonzero under its own code.

Exit codes:
  0  admitted: every sealed trace is held with the sealed component count (and shared, under --expect-shared)
  1  not admitted: a sealed trace is missing, its component count differs, or its share was refused
  2  none of the log paths exist
  3  mock run: the node refuses a mock trace at the seal by design, so there is nothing to admit
     (0 with --mock-ok, still said by name)
  4  the node's trace list could not be read (no route, no session, bad answer): unknown, not a pass
  5  the agent sealed nothing: no [SEAL] line (or every seal was skipped because capture is off)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: What the gate says about another node holding the trace. One value, on every verdict.
REACH_NOT_ASSERTED = "not_asserted_on_0.6"

EXIT_ADMITTED = 0
EXIT_NOT_ADMITTED = 1
EXIT_NO_LOGS = 2
EXIT_MOCK = 3
EXIT_UNREADABLE = 4
EXIT_SEALED_NOTHING = 5

#: The agent's own lines (ciris_adapters/ciris_accord_metrics/services.py, the seal outcome).
SEALED = re.compile(r"\[SEAL\] sealed thought=(\S+) trace_id=(\S+) .*?\((\d+) trace_events")
SHARE = re.compile(r"\[SHARE\] thought=(\S+) trace_id=(\S+) shared=(\S+)")
SKIPPED_NO_CONSENT = re.compile(r"\[SEAL\] SKIPPED thought=(\S+) reason=no-consent")
MOCK_REFUSED = re.compile(r"\[SEAL\] mock-LLM trace teed to the local copy and not persisted, by design")

SHARED = "shared"


class SealedTrace:
    """One trace the agent says it sealed: its id, the components it sealed, and the node's word on sharing."""

    def __init__(self, thought_id: str, trace_id: str, components: int) -> None:
        self.thought_id = thought_id
        self.trace_id = trace_id
        self.components = components
        self.shared: Optional[str] = None  # None: no [SHARE] line for it

    def as_dict(self) -> Dict[str, Any]:
        return {
            "thought_id": self.thought_id,
            "trace_id": self.trace_id,
            "components_sealed": self.components,
            "shared": self.shared,
        }


class SealLog:
    """What the agent's logs say about sealing in this run."""

    def __init__(self) -> None:
        self.sealed: Dict[str, SealedTrace] = {}
        self.skipped_no_consent = 0
        self.mock_refused = False


class Unreadable(Exception):
    """The node's trace list could not be read. Never a pass, never a zero."""


def read_logs(paths: List[Path]) -> Tuple[str, List[Path]]:
    """Every log we were pointed at, and which of them existed (a directory is searched for *.log)."""
    chunks: List[str] = []
    found: List[Path] = []
    for p in paths:
        try:
            if p.is_dir():
                for f in sorted(p.rglob("*.log")):
                    chunks.append(f.read_text(errors="replace"))
                    found.append(f)
            elif p.exists():
                chunks.append(p.read_text(errors="replace"))
                found.append(p)
        except OSError:
            continue
    return "\n".join(chunks), found


def parse_seal_log(text: str) -> SealLog:
    """The sealed traces, the skipped seals and the mock refusal in ``text``. A trace sealed twice keeps the last."""
    log = SealLog()
    for m in SEALED.finditer(text):
        log.sealed[m.group(2)] = SealedTrace(m.group(1), m.group(2), int(m.group(3)))
    for m in SHARE.finditer(text):
        trace = log.sealed.get(m.group(2))
        if trace is not None:
            trace.shared = m.group(3)
    log.skipped_no_consent = len(SKIPPED_NO_CONSENT.findall(text))
    log.mock_refused = bool(MOCK_REFUSED.search(text))
    return log


def _get_json(url: str, token: Optional[str], timeout: float) -> Any:
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - the caller names the node
        return json.loads(resp.read().decode("utf-8"))


def login(base: str, username: str, password: str, timeout: float) -> str:
    """A session on the node. Raises Unreadable when the node gives none."""
    body = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = urllib.request.Request(f"{base}/v1/auth/login", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreadable(f"login at {base}/v1/auth/login failed: {type(exc).__name__}: {exc}") from exc
    token = data.get("access_token") or (data.get("data") or {}).get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise Unreadable(f"login at {base}/v1/auth/login answered no access_token")
    return token


def _entries(payload: Any) -> List[Dict[str, Any]]:
    """The list of trace entries in the node's answer, whichever envelope it uses. Raises Unreadable on no list."""
    seen = payload
    for _ in range(3):
        if isinstance(seen, list):
            return [e for e in seen if isinstance(e, dict)]
        if not isinstance(seen, dict):
            break
        for key in ("traces", "entries", "items", "data"):
            if key in seen:
                seen = seen[key]
                break
        else:
            break
    raise Unreadable("the trace list answer holds no list of entries")


def held_traces(base: str, token: Optional[str], timeout: float) -> Dict[str, Dict[str, Any]]:
    """trace_id -> entry, from the node's ``GET /v1/traces``. Raises Unreadable."""
    try:
        payload = _get_json(f"{base}/v1/traces", token, timeout)
    except urllib.error.HTTPError as exc:
        raise Unreadable(f"GET {base}/v1/traces answered {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreadable(f"GET {base}/v1/traces failed: {type(exc).__name__}: {exc}") from exc
    return {str(e["trace_id"]): e for e in _entries(payload) if e.get("trace_id")}


def held_trace(base: str, token: Optional[str], trace_id: str, timeout: float) -> Optional[Dict[str, Any]]:
    """One trace by id: its entry, or None when the node says it holds none (404). Raises Unreadable otherwise.

    Asked only for a trace the list did not show, so a paged list does not read as a missing trace.
    """
    try:
        payload = _get_json(f"{base}/v1/traces/{trace_id}", token, timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise Unreadable(f"GET {base}/v1/traces/{trace_id} answered {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreadable(f"GET {base}/v1/traces/{trace_id} failed: {type(exc).__name__}: {exc}") from exc
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    return payload if isinstance(payload, dict) else {}


def _component_count(entry: Dict[str, Any]) -> Optional[int]:
    count = entry.get("component_count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    components = entry.get("components")
    return len(components) if isinstance(components, list) else None


def judge(
    log: SealLog, held: Dict[str, Dict[str, Any]], *, expect_shared: bool
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """The defects, each named, and one record per sealed trace. No defects: admitted."""
    defects: List[str] = []
    records: List[Dict[str, Any]] = []
    for trace in log.sealed.values():
        record = trace.as_dict()
        entry = held.get(trace.trace_id)
        record["held"] = entry is not None
        if entry is None:
            defects.append(f"MISSING: sealed trace {trace.trace_id} is not held by the node")
        else:
            count = _component_count(entry)
            record["components_held"] = count
            if count is None:
                defects.append(f"NO COMPONENT COUNT: the node's entry for {trace.trace_id} carries no component_count")
            elif count != trace.components:
                defects.append(
                    f"COMPONENT COUNT: trace {trace.trace_id} was sealed with {trace.components} component(s) "
                    f"and the node holds {count}"
                )
        share = trace.shared
        if share is not None and share.startswith("refused:"):
            defects.append(f"SHARE REFUSED: the node refused the signed row for {trace.trace_id} ({share})")
        elif expect_shared and share != SHARED:
            said = share if share is not None else "no [SHARE] line"
            defects.append(f"NOT SHARED: consent stands and trace {trace.trace_id} was not shared ({said})")
        records.append(record)
    return defects, records


def _write_raw(path: Optional[str], verdict: Dict[str, Any]) -> None:
    if not path:
        return
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(verdict, indent=1, sort_keys=True), encoding="utf-8")
    except OSError as exc:
        print(f"WARNING: could not write the verdict to {path}: {exc}")


def _token(args: argparse.Namespace) -> Optional[str]:
    if args.token_file:
        try:
            return Path(args.token_file).read_text(encoding="utf-8").strip() or None
        except OSError as exc:
            raise Unreadable(f"the token file {args.token_file} could not be read: {exc}") from exc
    if args.username and args.password:
        return login(args.node_url.rstrip("/"), args.username, args.password, args.http_timeout)
    return None


def evaluate(args: argparse.Namespace) -> int:
    """One reading. Prints the verdict and returns the exit code."""
    text, found = read_logs([Path(p) for p in args.logs])
    verdict: Dict[str, Any] = {"reach": REACH_NOT_ASSERTED, "expect_shared": bool(args.expect_shared)}
    if not found:
        print(f"FAIL (2): none of the log paths exist: {', '.join(args.logs)}")
        verdict.update(admitted=None, reason="no_logs")
        _write_raw(args.raw_out, verdict)
        return EXIT_NO_LOGS

    log = parse_seal_log(text)
    verdict.update(sealed=len(log.sealed), skipped_no_consent=log.skipped_no_consent, mock_refused=log.mock_refused)
    print(f"Scanned {len(found)} log file(s): {len(log.sealed)} sealed trace(s).")

    if not log.sealed:
        if log.mock_refused:
            print(
                "MOCK RUN: the node refuses a mock trace at the seal by design, so no trace was admitted and "
                "none was expected. This is not an admission result."
            )
            verdict.update(admitted=None, reason="mock_refused_by_design")
            _write_raw(args.raw_out, verdict)
            return EXIT_ADMITTED if args.mock_ok else EXIT_MOCK
        if log.skipped_no_consent:
            print(
                f"FAIL (5): the agent sealed nothing: {log.skipped_no_consent} seal(s) were skipped because trace "
                "capture is off on the node (traces.capture)."
            )
            verdict.update(admitted=False, reason="capture_off")
        else:
            print("FAIL (5): the agent sealed nothing: no [SEAL] sealed line in the logs.")
            verdict.update(admitted=False, reason="sealed_nothing")
        _write_raw(args.raw_out, verdict)
        return EXIT_SEALED_NOTHING

    base = args.node_url.rstrip("/")
    try:
        token = _token(args)
        held = held_traces(base, token, args.http_timeout)
        for trace_id in [t for t in log.sealed if t not in held]:
            entry = held_trace(base, token, trace_id, args.http_timeout)
            if entry is not None:
                held[trace_id] = entry
    except Unreadable as exc:
        print(f"FAIL (4): UNREADABLE, not a pass and not a zero: {exc}")
        verdict.update(admitted=None, reason="unreadable", detail=str(exc))
        _write_raw(args.raw_out, verdict)
        return EXIT_UNREADABLE

    defects, records = judge(log, held, expect_shared=bool(args.expect_shared))
    verdict.update(traces=records, defects=defects, admitted=not defects)
    shared = sum(1 for t in log.sealed.values() if t.shared == SHARED)
    print(f"Node holds {sum(1 for r in records if r['held'])} of {len(records)} sealed trace(s); {shared} shared.")
    print(f"Reach: {REACH_NOT_ASSERTED}. No 0.6 read says another node holds a trace; this gate asserts admission only.")
    _write_raw(args.raw_out, verdict)
    if defects:
        for line in defects:
            print(f"  {line}")
        print(f"FAIL (1): NOT ADMITTED: {len(defects)} defect(s).")
        return EXIT_NOT_ADMITTED
    print("PASS: every sealed trace is held by the node with the sealed component count.")
    return EXIT_ADMITTED


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+", help="Agent log files or directories (searched for *.log)")
    ap.add_argument("--node-url", required=True, help="The node's base URL (GET /v1/traces is the node's route)")
    ap.add_argument("--username", default=None, help="Owner's user for a node session (POST /v1/auth/login)")
    ap.add_argument("--password", default=None, help="Password for --username")
    ap.add_argument("--token-file", default=None, help="A file holding an owner session token (instead of a login)")
    ap.add_argument(
        "--expect-shared",
        action="store_true",
        help="The owner's consent stands: every sealed trace must be shared (the node accepted its signed row)",
    )
    ap.add_argument("--mock-ok", action="store_true", help="A mock run exits 0 (still reported as a mock run)")
    ap.add_argument("--raw-out", default=None, help="Write the verdict as JSON to this path")
    ap.add_argument("--wait-secs", type=float, default=0.0, help="Keep reading for this long while NOT a pass")
    ap.add_argument("--poll-secs", type=float, default=10.0, help="Seconds between reads under --wait-secs")
    ap.add_argument("--http-timeout", type=float, default=15.0, help="Seconds for each HTTP read")
    args = ap.parse_args(argv)

    deadline = time.monotonic() + max(args.wait_secs, 0.0)
    while True:
        rc = evaluate(args)
        # A mock run and missing log paths do not change by waiting.
        if rc in (EXIT_ADMITTED, EXIT_MOCK, EXIT_NO_LOGS) or time.monotonic() >= deadline:
            return rc
        time.sleep(max(args.poll_secs, 0.1))


if __name__ == "__main__":
    sys.exit(main())
