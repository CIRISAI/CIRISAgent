"""Switch the node's trace capture on as its owner, and read it back.

On server 0.6 the agent seals a trace only where the node's ``traces.capture`` row says so (CC 2026-12-04), and a
fresh node starts with it off. The API QA runner arms it through ``CIRIS_TRACES_CAPTURE`` at the node's start
(tools/qa_runner/server.py); the five-platform gate cannot, because on Android and iOS the node starts inside the
app. So the gate does what an owner does: after the owner signs in, PUT ``/v1/config/traces.capture`` on the node's
read API, then GET it back. Without this the trace check fails every leg with "sealed nothing" (run 47692311696).

    python3 tools/dev/set_traces_capture.py --node-url http://localhost:4243 --login-url http://localhost:8080 \\
        --username qaadmin --password ...

Exit 0: the row reads true. Exit 1: the PUT or the read-back failed (the body is printed).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Optional, Tuple

sys.path.insert(0, __file__.rsplit("/", 1)[0] if "/" in __file__ else ".")
from assert_traces_admitted import Unreadable, login  # noqa: E402


def _call(method: str, url: str, token: str, body: Optional[dict], timeout: float) -> Tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text


def _value(body: Any) -> Any:
    entry = body.get("data", body) if isinstance(body, dict) else None
    return entry.get("value") if isinstance(entry, dict) else None


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--node-url", required=True, help="The node's read API (primary port + 1)")
    ap.add_argument("--login-url", required=True, help="Where the owner signs in (the agent's API)")
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--wait-secs", type=float, default=60.0, help="Retry a login or read that does not answer")
    ap.add_argument("--http-timeout", type=float, default=15.0)
    args = ap.parse_args(argv)

    url = args.node_url.rstrip("/") + "/v1/config/traces.capture"
    deadline = time.monotonic() + args.wait_secs
    last = "no attempt"
    while True:
        try:
            token = login(args.login_url.rstrip("/"), args.username, args.password, args.http_timeout)
            status, body = _call("PUT", url, token, {"value": True}, args.http_timeout)
            if status in (200, 201, 204):
                status, body = _call("GET", url, token, None, args.http_timeout)
                if status == 200 and _value(body) is True:
                    print(f"traces.capture is on ({url})")
                    return 0
                last = f"read back {status}: {json.dumps(body)[:400]}"
            else:
                last = f"PUT {status}: {json.dumps(body)[:400]}"
        except (Unreadable, OSError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        if time.monotonic() >= deadline:
            print(f"FAIL: could not switch traces.capture on at {url}: {last}", file=sys.stderr)
            return 1
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
