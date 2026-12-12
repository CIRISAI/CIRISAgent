"""What one node's mesh did, read from its ciris-server log: paths, path requests, link dials and their outcomes.

The Cross-NAT pair (cross-nat-pair.yml) runs each node behind its own NAT, reaching the other only through the
canonical. When the contact does not cross, the question is which hop stopped: did the node hold a path to its peer,
did it ask the canonical for one, was the ask answered, did its link request go out routed, did a link establish.
This reads those facts from the node's own DEBUG transport log (leviculum_core) and prints one block a node:

    python3 tools/qa_runner/mesh_dump.py <logs dir or file> [--json out.json]

CIRISServer#944 / #926 (2026-12-07): on 0.6.4 the canonical did not run as a Reticulum transport node, so a NATed
node's path table held only the canonical, its dial went out unrouted (``routed=false`` on ``bcast``) and timed out.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TS = r"(?P<ts>\d{4}-\d\d-\d\dT[\d:.]+Z)"
PATTERNS = {
    "mesh_started": re.compile(_TS + r".*mesh started \(edge \d+\) destination=(?P<dest>[0-9a-f]+)"),
    "path_table": re.compile(_TS + r'.*event="PATH_TABLE" size=(?P<size>\d+)'),
    "path_add": re.compile(
        _TS + r'.*event="PATH_ADD" dst=(?P<dest>[0-9a-f]+) hops=(?P<hops>\d+).*?source="(?P<source>[^"]+)"'
    ),
    "path_request": re.compile(_TS + r".*Path request for <(?P<dest>[0-9a-f]+)>"),
    "link_request": re.compile(
        _TS
        + r".*LINK_REQUEST_TX link=(?P<link>[0-9a-f]+) dest=(?P<dest>[0-9a-f]+)"
        + r".*?hops=(?P<hops>\d+) routed=(?P<routed>\w+)"
    ),
    "link_established": re.compile(_TS + r".*LINK_ESTAB link=(?P<link>[0-9a-f]+).*?hops=(?P<hops>\d+)"),
    "dial_timeout": re.compile(_TS + r".*(?:did not open a link: Link\(DialTimeout\)|token=\"link_dial_timeout\")"),
    "direct_link": re.compile(_TS + r".*direct link(?::)? (?:ESTABLISHED|established)"),
}


def _lines(target: Path) -> Iterable[str]:
    files: List[Path] = sorted(target.glob("ciris-server.log*")) if target.is_dir() else [target]
    for path in files:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield _ANSI.sub("", line)


def dump(target: Path) -> Dict[str, object]:
    found: Dict[str, List[Dict[str, str]]] = {name: [] for name in PATTERNS}
    for line in _lines(target):
        for name, pattern in PATTERNS.items():
            match = pattern.search(line)
            if match:
                found[name].append(match.groupdict())
    own = sorted({m["dest"] for m in found["mesh_started"]})
    links = {m["link"]: m for m in found["link_request"]}
    established = [m for m in found["link_established"] if m["link"] in links]
    sizes = [int(m["size"]) for m in found["path_table"]]
    return {
        "own_destination": own,
        "path_table_size": {"max": max(sizes, default=0), "last": sizes[-1] if sizes else 0},
        "paths_added": [
            {"ts": m["ts"], "dest": m["dest"], "hops": m["hops"], "source": m["source"]} for m in found["path_add"]
        ],
        "path_requests_sent": [{"ts": m["ts"], "dest": m["dest"]} for m in found["path_request"]],
        "link_requests": [
            {
                "ts": m["ts"],
                "dest": m["dest"],
                "hops": m["hops"],
                "routed": m["routed"],
                "established": any(e["link"] == m["link"] for e in established),
            }
            for m in found["link_request"]
        ],
        "dial_timeouts": len(found["dial_timeout"]),
        "direct_links": len(found["direct_link"]),
    }


def render(name: str, facts: Dict[str, object]) -> str:
    own = set(facts["own_destination"])  # type: ignore[arg-type]
    out = [f"### mesh dump: {name}", f"own destination: {', '.join(sorted(own)) or '?'}"]
    table = facts["path_table_size"]
    out.append(f"path table size: max {table['max']}, last {table['last']}")  # type: ignore[index]
    for p in facts["paths_added"]:  # type: ignore[union-attr]
        out.append(f"  path added   {p['ts']} dest={p['dest']} hops={p['hops']} source={p['source']}")
    for r in facts["path_requests_sent"]:  # type: ignore[union-attr]
        added = facts["paths_added"]
        answered = any(p["dest"] == r["dest"] and p["ts"] >= r["ts"] for p in added)  # type: ignore[union-attr]
        out.append(f"  path request {r['ts']} dest={r['dest']} answered={'yes' if answered else 'no'}")
    for link in facts["link_requests"]:  # type: ignore[union-attr]
        out.append(
            f"  link dial    {link['ts']} dest={link['dest']} hops={link['hops']} routed={link['routed']} "
            f"established={'yes' if link['established'] else 'no'}"
        )
    out.append(f"dial timeouts: {facts['dial_timeouts']}; direct links established: {facts['direct_links']}")
    return "\n".join(out)


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", type=Path, help="a node's logs directory or one ciris-server log")
    ap.add_argument("--name", default="")
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args(argv)
    facts = dump(args.target)
    print(render(args.name or args.target.name, facts))
    if args.json:
        args.json.write_text(json.dumps(facts, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
