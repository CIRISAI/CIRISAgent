"""The admission gate fails on each defect it exists to catch, and says which (tools/dev/assert_traces_admitted.py).

A gate is not trusted until it has been shown to fail. Each test here injects one defect into an otherwise good
run and requires a nonzero exit whose output names it. The gate is run as CI runs it: a subprocess, a real HTTP
read against a node stand-in.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

GATE = Path(__file__).resolve().parents[3] / "tools" / "dev" / "assert_traces_admitted.py"

SEAL_A = "INFO [SEAL] sealed thought=th_a trace_id=tr_a ✅ TRACE SEALED #1 (10 trace_events, 1 signature(s) verified)"
SEAL_B = "INFO [SEAL] sealed thought=th_b trace_id=tr_b ✅ TRACE SEALED #2 (7 trace_events, 1 signature(s) verified)"
SHARE_A = "INFO [SHARE] thought=th_a trace_id=tr_a shared=shared"
SHARE_B = "INFO [SHARE] thought=th_b trace_id=tr_b shared=shared"
GOOD_LOG = [SEAL_A, SHARE_A, SEAL_B, SHARE_B]
MOCK = "INFO [SEAL] mock-LLM trace teed to the local copy and not persisted, by design (CIRISAgent#1244); further"
SKIPPED = "WARNING [SEAL] SKIPPED thought=th_a reason=no-consent (substrate reason=x): trace capture is off"


def _not_kept(trace: str, reason: str, path: str = "host_declined") -> str:
    return (
        f"INFO [SEAL] NOT KEPT thought=th_{trace} trace_id={trace} path={path} reason={reason} "
        "(local copy only; nothing entered the store)"
    )


def _entry(trace_id: str, count: int) -> Dict[str, Any]:
    return {"trace_id": trace_id, "thought_id": "t", "component_count": count, "trace_schema_version": "4.0.0"}


class _Node:
    """A node stand-in: POST /v1/auth/login, GET /v1/traces, GET /v1/traces/{id}."""

    def __init__(self) -> None:
        self.listed: List[Dict[str, Any]] = [_entry("tr_a", 10), _entry("tr_b", 7)]
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.list_status = 200
        self.list_body: Optional[bytes] = None
        self.by_id_miss: Dict[str, Any] = {"error": "traces.not_held"}
        self.login_status = 200
        self.calls: List[str] = []
        node = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                node.calls.append(f"POST {self.path}")
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._send(node.login_status, json.dumps({"access_token": "sess:owner:mac"}).encode())

            def do_GET(self) -> None:  # noqa: N802
                node.calls.append(f"GET {self.path} auth={self.headers.get('Authorization')}")
                if self.path == "/v1/traces":
                    listing = {"agent_id_hash": None, "traces": node.listed}
                    body = node.list_body if node.list_body is not None else json.dumps(listing).encode()
                    self._send(node.list_status, body)
                elif self.path.startswith("/v1/traces/"):
                    entry = node.by_id.get(self.path.rsplit("/", 1)[1])
                    if entry:
                        self._send(200, json.dumps({"trace": entry}).encode())
                    else:
                        self._send(404, json.dumps(node.by_id_miss).encode())
                else:
                    self._send(404, b"{}")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def node() -> Iterator[_Node]:
    n = _Node()
    yield n
    n.close()


def _run(tmp_path: Path, lines: List[str], url: str, *extra: str) -> "subprocess.CompletedProcess[str]":
    log = tmp_path / "logs"
    log.mkdir(exist_ok=True)
    (log / "agent.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = [sys.executable, "-I", str(GATE), str(log), "--node-url", url, "--username", "owner", "--password", "pw"]
    return subprocess.run(cmd + list(extra), capture_output=True, text=True, timeout=60)


def test_a_good_run_passes_on_what_the_node_holds(tmp_path: Path, node: _Node) -> None:
    out = tmp_path / "verdict.json"
    r = _run(tmp_path, GOOD_LOG, node.url, "--expect-shared", "--raw-out", str(out))
    assert r.returncode == 0, r.stdout
    assert "Node holds 2 of 2 sealed trace(s); 2 shared" in r.stdout
    assert "not_asserted_on_0.6" in r.stdout, "the gate says it does not assert reach"
    verdict = json.loads(out.read_text())
    assert verdict["admitted"] is True and verdict["reach"] == "not_asserted_on_0.6" and verdict["sealed"] == 2
    assert any("GET /v1/traces auth=Bearer sess:owner:mac" == c for c in node.calls), "read with the owner's session"


def test_a_sealed_trace_the_node_does_not_hold_fails(tmp_path: Path, node: _Node) -> None:
    node.listed = [_entry("tr_a", 10)]
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 1
    assert "MISSING: sealed trace tr_b is not held by the node" in r.stdout


def test_a_trace_the_list_omits_is_asked_for_by_id(tmp_path: Path, node: _Node) -> None:
    """The by-id answer carries the components themselves; their number is the count."""
    node.listed = [_entry("tr_a", 10)]
    node.by_id = {"tr_b": {"trace_id": "tr_b", "components": [{"event_type": "X"}] * 7}}
    assert _run(tmp_path, GOOD_LOG, node.url).returncode == 0


def test_a_404_that_is_not_the_nodes_not_held_is_unreadable(tmp_path: Path, node: _Node) -> None:
    """A wrong route also answers 404. Only the node's own `traces.not_held` means the trace is not held."""
    node.listed = [_entry("tr_a", 10)]
    node.by_id_miss = {"detail": "Not Found"}
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 4 and "UNREADABLE" in r.stdout and "MISSING" not in r.stdout


@pytest.mark.parametrize("member", ["error", "reason_id"])
@pytest.mark.parametrize("refusal", ["traces.owner_session_required", "traces.delegated_session"])
def test_a_session_that_is_not_the_owners_is_named(tmp_path: Path, node: _Node, refusal: str, member: str) -> None:
    """The trace routes open only to the node's owner. A setup-created admin on an unclaimed node, or a
    delegate, is refused 403; the gate says so and does not report the traces as missing."""
    node.list_status = 403
    node.list_body = json.dumps({member: refusal, "detail": "x"}).encode()
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 4
    assert f"answered 403 {refusal}: not an owner session: claim the node and use the session the claim returns" in r.stdout
    assert "MISSING" not in r.stdout and "PASS" not in r.stdout


def test_the_owner_may_sign_in_on_another_base(tmp_path: Path, node: _Node) -> None:
    """The agent's API answers the owner's login; the trace list is the node's. Two bases, one session."""
    other = _Node()
    try:
        r = _run(tmp_path, GOOD_LOG, node.url, "--login-url", other.url)
        assert r.returncode == 0, r.stdout
        assert any(c.startswith("POST /v1/auth/login") for c in other.calls)
        assert not any(c.startswith("POST") for c in node.calls)
        assert not any(c.startswith("GET") for c in other.calls)
    finally:
        other.close()


def test_a_count_that_differs_shows_the_nodes_components_by_type(tmp_path: Path, node: _Node) -> None:
    """The first thing to settle on a real wheel: does the node count LLM call records as components?"""
    node.listed = [_entry("tr_a", 10), _entry("tr_b", 5)]
    node.by_id = {"tr_b": {"trace_id": "tr_b", "components": [{"event_type": "LLM_CALL"}] * 2 + [{"event_type": "ACTION_RESULT"}] * 5}}
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 1
    assert "COMPONENT COUNT: trace tr_b was sealed with 7 component(s) and the node holds 5" in r.stdout
    assert "node components for tr_b by event type: {'LLM_CALL': 2, 'ACTION_RESULT': 5}" in r.stdout


def test_a_different_component_count_fails(tmp_path: Path, node: _Node) -> None:
    node.listed = [_entry("tr_a", 10), _entry("tr_b", 6)]
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 1
    assert "COMPONENT COUNT: trace tr_b was sealed with 7 component(s) and the node holds 6" in r.stdout


def test_an_entry_with_no_component_count_fails(tmp_path: Path, node: _Node) -> None:
    node.listed = [_entry("tr_a", 10), {"trace_id": "tr_b"}]
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 1 and "NO COMPONENT COUNT" in r.stdout


def test_a_refused_share_fails_while_consent_stands(tmp_path: Path, node: _Node) -> None:
    lines = [SEAL_A, SHARE_A, SEAL_B, "INFO [SHARE] thought=th_b trace_id=tr_b shared=refused:trace_signer_not_agent"]
    r = _run(tmp_path, lines, node.url, "--expect-shared")
    assert r.returncode == 1
    assert "SHARE REFUSED: the node refused the signed row for tr_b (refused:trace_signer_not_agent)" in r.stdout


def test_a_refused_share_fails_even_when_sharing_was_not_expected(tmp_path: Path, node: _Node) -> None:
    lines = [SEAL_A, "INFO [SHARE] thought=th_a trace_id=tr_a shared=refused:x", SEAL_B, SHARE_B]
    assert _run(tmp_path, lines, node.url).returncode == 1


def test_not_consented_fails_only_when_consent_stands(tmp_path: Path, node: _Node) -> None:
    lines = [SEAL_A, "INFO [SHARE] thought=th_a trace_id=tr_a shared=not_consented:unspecified", SEAL_B, SHARE_B]
    assert _run(tmp_path, lines, node.url).returncode == 0
    r = _run(tmp_path, lines, node.url, "--expect-shared")
    assert r.returncode == 1 and "NOT SHARED: consent stands and trace tr_a was not shared" in r.stdout


def test_a_missing_share_line_fails_when_consent_stands(tmp_path: Path, node: _Node) -> None:
    r = _run(tmp_path, [SEAL_A, SEAL_B, SHARE_B], node.url, "--expect-shared")
    assert r.returncode == 1 and "no [SHARE] line" in r.stdout


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_an_unreadable_list_is_never_a_pass(tmp_path: Path, node: _Node, status: int) -> None:
    node.list_status = status
    out = tmp_path / "verdict.json"
    r = _run(tmp_path, GOOD_LOG, node.url, "--raw-out", str(out))
    assert r.returncode == 4
    assert f"UNREADABLE, not a pass and not a zero: GET {node.url}/v1/traces answered {status}" in r.stdout
    assert json.loads(out.read_text())["admitted"] is None


def test_an_answer_that_is_not_a_list_is_unreadable(tmp_path: Path, node: _Node) -> None:
    node.list_body = b'{"detail": "nope"}'
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 4 and 'answered no "traces" list' in r.stdout


def test_a_node_that_is_not_there_is_unreadable(tmp_path: Path) -> None:
    r = _run(tmp_path, GOOD_LOG, "http://127.0.0.1:9")
    assert r.returncode == 4 and "UNREADABLE" in r.stdout


def test_a_refused_login_is_unreadable(tmp_path: Path, node: _Node) -> None:
    node.login_status = 401
    r = _run(tmp_path, GOOD_LOG, node.url)
    assert r.returncode == 4 and "login" in r.stdout


def test_a_mock_run_is_said_by_name(tmp_path: Path, node: _Node) -> None:
    r = _run(tmp_path, [MOCK], node.url)
    assert r.returncode == 3
    assert "MOCK RUN: mock traces are kept in the local copy only, by design" in r.stdout
    assert "PASS" not in r.stdout
    ok = _run(tmp_path, [MOCK], node.url, "--mock-ok")
    assert ok.returncode == 0 and "MOCK RUN" in ok.stdout and "PASS" not in ok.stdout


def test_a_run_of_mock_seals_is_a_mock_run_not_sealed_nothing(tmp_path: Path, node: _Node) -> None:
    out = tmp_path / "verdict.json"
    r = _run(tmp_path, [_not_kept("tr_m1", "mock"), _not_kept("tr_m2", "mock")], node.url, "--raw-out", str(out))
    assert r.returncode == 3, r.stdout
    assert "MOCK RUN: mock traces are kept in the local copy only, by design" in r.stdout
    assert "sealed nothing" not in r.stdout and "PASS" not in r.stdout
    assert json.loads(out.read_text())["not_kept"] == {"mock": 2}
    assert not any(c.startswith("GET") for c in node.calls), "a trace the store did not keep is not looked up"
    assert _run(tmp_path, [_not_kept("tr_m1", "mock")], node.url, "--mock-ok").returncode == 0


def test_a_trace_the_store_declined_fails_by_name(tmp_path: Path, node: _Node) -> None:
    """reason=host: the store declined a trace it should have kept. A failure even beside good seals."""
    r = _run(tmp_path, GOOD_LOG + [_not_kept("tr_h", "host")], node.url)
    assert r.returncode == 1
    assert "NOT KEPT BY THE STORE: the store declined trace tr_h (reason=host); it should have been kept" in r.stdout
    assert not any("/v1/traces/tr_h" in c for c in node.calls), "it is not looked up on the node"
    alone = _run(tmp_path, [_not_kept("tr_h", "host")], node.url)
    assert alone.returncode == 1 and "NOT KEPT BY THE STORE" in alone.stdout
    with_mock = _run(tmp_path, [_not_kept("tr_m", "mock"), _not_kept("tr_h", "host")], node.url, "--mock-ok")
    assert with_mock.returncode == 1, "a declined trace is not excused by a mock run"


def test_a_reason_the_gate_does_not_know_is_a_failure(tmp_path: Path, node: _Node) -> None:
    r = _run(tmp_path, GOOD_LOG + [_not_kept("tr_x", "something_new")], node.url)
    assert r.returncode == 1 and "reason=something_new" in r.stdout


def test_full_local_seals_are_reported_and_never_required(tmp_path: Path, node: _Node) -> None:
    out = tmp_path / "verdict.json"
    r = _run(tmp_path, GOOD_LOG + [_not_kept("tr_f", "full_local")], node.url, "--raw-out", str(out))
    assert r.returncode == 0, r.stdout
    assert "Not kept by the store (local copy only, not looked for on the node): {'full_local': 1}" in r.stdout
    assert not any("/v1/traces/tr_f" in c for c in node.calls)
    assert json.loads(out.read_text())["not_kept"] == {"full_local": 1}


def test_only_full_local_seals_is_nothing_in_the_store(tmp_path: Path, node: _Node) -> None:
    r = _run(tmp_path, [_not_kept("tr_f", "full_local")], node.url)
    assert r.returncode == 5 and "the only seals were 1 full_local trace(s)" in r.stdout


def test_sealing_nothing_fails(tmp_path: Path, node: _Node) -> None:
    r = _run(tmp_path, ["INFO something else"], node.url)
    assert r.returncode == 5 and "the agent sealed nothing: no [SEAL] sealed line" in r.stdout
    off = _run(tmp_path, [SKIPPED], node.url)
    assert off.returncode == 5 and "capture is off on the node (traces.capture)" in off.stdout


def test_no_log_paths_fails(tmp_path: Path, node: _Node) -> None:
    cmd = [sys.executable, "-I", str(GATE), str(tmp_path / "absent"), "--node-url", node.url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "none of the log paths exist" in r.stdout


def test_the_agent_still_writes_the_lines_the_gate_reads() -> None:
    """The gate parses two of the adapter's log lines. If either is reworded, this fails here, not in a release."""
    source = (GATE.parents[2] / "ciris_adapters" / "ciris_accord_metrics" / "services.py").read_text(encoding="utf-8")
    assert '[SEAL] sealed thought={thought_id} trace_id={outcome.get(\'trace_id\')} "' in source
    assert "({inserted} trace_events, " in source
    assert "[SHARE] thought={thought_id} trace_id={outcome.get('trace_id')} shared={outcome.get('shared')}" in source
    assert "[SEAL] SKIPPED thought={thought_id} reason=no-consent" in source
    assert "[SEAL] mock-LLM trace teed to the local copy and not persisted, by design" in source
    assert "[SEAL] NOT KEPT thought={thought_id} trace_id={outcome.get('trace_id')} \"" in source
    assert "path={outcome.get('path')} reason={why} (local copy only; nothing entered the store)" in source
    for reason in ('why = "mock"', 'why = "full_local"', 'why = "host"'):
        assert reason in source, reason
