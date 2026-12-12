"""Did two nodes go direct, both ways, and only after they accepted each other?

    python -m tools.qa_runner.check_direct_links <logs-a> <logs-b>     # exit 1 on failure

Reads each node's log directory after a cross-NAT run (cross-nat-pair.yml) and
requires one link that BOTH sides report as punched, established after that side's
contact was accepted, with no ChannelExhausted and no stall-guard close. One side
ESTABLISHED and the other not is the one-sided move that stranded a live chat.

How the two sides are matched. Server 0.6.6 logs ``direct link ESTABLISHED link=<n> peer=<node key id>``, and
``link`` there is each node's own table number, so the two ends log different numbers for one link (Edge,
2026-12-08). Each side is matched by ``peer``: node a must report a link toward node b's node key and node b one
toward node a's (each node's own key is its ``node key registered … node_key_id=`` line). Older logs carry no
``peer`` and one shared link id, and are matched by that id as before.

A punch that was tried and failed is its own outcome, not a missing one: edge logs ``direct link not
established … failure=…`` and (for two symmetric NATs) does not retry for an hour.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Sequence

ESTABLISHED = re.compile(r"direct link ESTABLISHED|direct link: established, link moved onto the direct interface")
LINK = re.compile(r"\blink=\"?([0-9a-f]{16,})")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
#: The requester logs mutual; the side that accepts logs accept.
ACCEPTED = re.compile(r"CONTACT (?:accept|mutual)\b")
PEER = re.compile(r"\bpeer=\"?([^\s\",]+)")
OWN_NODE_KEY = re.compile(r"node key registered.*?node_key_id=\"?([^\s\",]+)")
NOT_ESTABLISHED = re.compile(r"direct link not established.*?failure=\"?([^\s\",]+)")
LOST = "direct link LOST"
STALL = "CIRISEdge#926"
EXHAUSTED = re.compile(r"ChannelExhausted|channel-exhausted")


@dataclass
class NodeView:
    established: Dict[str, str] = field(default_factory=dict)
    #: By the peer's node key, where the line names one (server 0.6.6): the first time a link toward it came up.
    toward: Dict[str, str] = field(default_factory=dict)
    node_key: str = ""
    #: ``failure=`` of each "direct link not established" line, in order.
    not_established: List[str] = field(default_factory=list)
    first_accepted: str = ""
    lost: List[str] = field(default_factory=list)
    stalls: List[str] = field(default_factory=list)
    exhausted: List[str] = field(default_factory=list)
    last_seen: str = ""


def read_node(lines: Iterable[str]) -> NodeView:
    view = NodeView()
    for raw in lines:
        line = ANSI.sub("", raw)
        when = TIME.search(line)
        stamp = when.group(0) if when else ""
        # The line's own time: a line can also quote a later one, such as an expiry.
        own = TIME.match(line)
        view.last_seen = max(view.last_seen, own.group(0) if own else "")
        if ACCEPTED.search(line) and not view.first_accepted:
            view.first_accepted = stamp
        own_key = OWN_NODE_KEY.search(line)
        if own_key and not view.node_key:
            view.node_key = own_key.group(1)
        if ESTABLISHED.search(line):
            peer = PEER.search(line)
            found = LINK.search(line)
            if peer:
                view.toward.setdefault(peer.group(1), stamp)
            elif found:
                view.established.setdefault(found.group(1), stamp)
        failed = NOT_ESTABLISHED.search(line)
        if failed:
            view.not_established.append(failed.group(1))
        if LOST in line:
            view.lost.append(line.strip()[:200])
        if STALL in line:
            view.stalls.append(line.strip()[:200])
        if EXHAUSTED.search(line):
            view.exhausted.append(line.strip()[:200])
    return view


def verdict(a: NodeView, b: NodeView) -> List[str]:
    """What's wrong; empty means the direct link is proven."""
    problems: List[str] = []
    if a.toward or b.toward:
        problems += _by_peer(a, b)
    else:
        problems += _by_link_id(a, b)
    for name, view, other in (("a", a, b), ("b", b, a)):
        # A link does go down when its peer's job ends and the node stops. Only a loss
        # while the other side was still running counts.
        live = [x for x in view.lost + view.exhausted + view.stalls if _while_running(x, other)]
        problems += [f"node {name} ChannelExhausted: {x}" for x in view.exhausted[:3] if x in live]
        problems += [f"node {name} stall-guard close: {x}" for x in view.stalls[:3] if x in live]
        problems += [f"node {name} lost the direct link: {x}" for x in view.lost[:3] if x in live]
    return problems


def _by_link_id(a: NodeView, b: NodeView) -> List[str]:
    """Logs that name one shared link id on both ends (before server 0.6.6)."""
    problems: List[str] = []
    shared = sorted(set(a.established) & set(b.established))
    # A good retry doesn't excuse an earlier attempt: while one side is direct and the
    # other relayed, the link can strand a live chat.
    one_sided = sorted(set(a.established) ^ set(b.established))
    if one_sided:
        problems.append(f"one-sided move: {one_sided} established on one side only")
    elif not shared:
        problems.append(_none_established(a, b))
    for link in shared:
        for name, view in (("a", a), ("b", b)):
            if not view.first_accepted or view.established[link] < view.first_accepted:
                problems.append(f"node {name} went direct on {link} before the contact was accepted")
    return problems


def _by_peer(a: NodeView, b: NodeView) -> List[str]:
    """Logs that name the peer's node key (server 0.6.6): each side must report a link toward the other's key."""
    problems: List[str] = []
    sides = (("a", a, b), ("b", b, a))
    for name, view, other in sides:
        if not view.node_key:
            problems.append(f"node {name}'s own node key is not in its log, so its peer's link cannot be matched")
    if problems:
        return problems
    up = {name: view.toward.get(other.node_key, "") for name, view, other in sides}
    if not up["a"] and not up["b"]:
        return [_none_established(a, b)]
    for name, view, other in sides:
        if not up[name]:
            problems.append(f"one-sided move: node {name} reports no direct link toward its peer {other.node_key}")
        elif not view.first_accepted or up[name] < view.first_accepted:
            problems.append(f"node {name} went direct toward {other.node_key} before the contact was accepted")
    return problems


def _none_established(a: NodeView, b: NodeView) -> str:
    """Nothing came up: say whether a punch was tried and failed, or none was reported at all."""
    failures = [f"node {name}: {', '.join(view.not_established[-3:])}" for name, view in (("a", a), ("b", b))
                if view.not_established]
    if failures:
        return "the punch was tried and failed (direct link not established; " + "; ".join(failures) + ")"
    return "no direct link established"


def _while_running(line: str, other: NodeView) -> bool:
    found = TIME.search(line)
    return not found or not other.last_seen or found.group(0) <= other.last_seen


def log_lines(directory: Path) -> Iterable[str]:
    for path in sorted(directory.glob("ciris-server.log.*")) + sorted(directory.glob("ciris_agent_*.log")):
        yield from path.read_text(encoding="utf-8", errors="replace").splitlines()


def main(argv: Sequence[str]) -> int:
    a, b = (read_node(log_lines(Path(d))) for d in argv[:2])
    for name, view in (("a", a), ("b", b)):
        links = view.toward or view.established or "none"
        print(f"node {name} ({view.node_key or 'node key unknown'}): accepted {view.first_accepted or 'never'}; "
              f"established {links}; not established: {view.not_established or 'none'}")
    problems = verdict(a, b)
    for problem in problems:
        print(f"FAIL: {problem}")
    if not problems:
        print("PASS: both sides on one punched link, after acceptance, no exhaustion or stall")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
