#!/usr/bin/env python3
"""Register an agent build's file tree on the registry nodes, in the form they take since 2026-12-22.

The old registry (one backend, an admin token) is retired. Its names now reach the ciris-server nodes, where a build
stands as a row signed by this repo's PIPELINE key. An installed agent asks `GET /v1/builds/<version>` for the hash of
every file it runs; without a row that answers 404 and the agent cannot check its files.

    register_builds.py --version 3.1.5 --server 0.7.11 --only-ask       may this version be registered at all?
    register_builds.py --version 3.1.7 --tree STAGED --same-as WHEEL    is the tree what this package installs?
    register_builds.py --version 3.1.7 --tree STAGED [--send]

A release does all three by itself: the jobs `register-tree` and `register` of a tag's run (build.yml), once PyPI has the
package, with no trial before it and no approval (Eric, 2027-01-01).

The last one signs the row and then asks EACH node, with --send or without (blobs do not travel between nodes until
CIRISServer#1074):

  1. refuse a node older than 0.7.6. It serves hashes without their `sha256:` prefix, every released agent compares
     the prefixed text, and so a correct tree would read as every file changed;
  2. leave a build that already stands there with the same files alone; refuse one that stands with others;
  3. ask it for its own draft of the row, and refuse if that names another trust root or acceptance than ours.

Without --send it ends there and has sent no row: a dry run is stopped by whatever would stop the real one. With --send
it goes on to

  4. register the same signed row on all of them: one time, in whole seconds, taken from a node that already holds the
     build when there is one, so a run after a half-finished one makes the same row and not a second;
  5. read it back and compare every file's hash with the tree.

Only `python-source-tree` unless told otherwise: a node before 0.7.6 answers a request that names no target with the
newest tree, and an iOS tree registered later would be handed to desktops.

The keys are read from files named by CIRIS_PIPELINE_ED25519_SEED_FILE and CIRIS_PIPELINE_MLDSA_SEED_FILE. They are the
PIPELINE's keys, which the trust root's grant names, not the old registry's (the CIRIS_BUILD_* secrets of May 2026): a
row signed with those stands on no grant. The signer is read out of every signed statement, and another is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT = "ciris-agent"
TARGET = "python-source-tree"
MIN_SERVER = (0, 7, 6)

#: The file check of the server an install carries reads a registered hash right from here on (CIRISVerify 857af3f). Before,
#: it held `sha256:<hex>` against the bare hex, so a row makes every file of that version's installs read as changed, on
#: every one of them, and a row can't be taken back (CIRISAgent#1290). 3.0.11 stands since before this was known.
READS_ROWS = (0, 7, 11)
STANDS_ALREADY = (3, 0, 11)
LAST_THAT_CANNOT = (3, 1, 4)

#: One address per node. `registry.` and `api.registry.` spread over several and must not be used to write.
NODES = (
    "https://us.registry.ciris-services-1.ai",
    "https://eu.registry.ciris-services-1.ai",
    "http://108.61.242.236:4243",
)

#: What the row stands on: the trust-root bundle in force, and the owner's acceptance of this pipeline's grant.
#: Public row ids. HEAD changes when a successor comes into force; every node's own draft is compared with both before
#: anything is sent (`check_draft`), in a dry run too.
#:
#: HEAD is the trust root's version 2. The nodes' drafts name it since they hold it; ciris-server 0.7.11 and 0.7.12
#: name it as "version 2, shipped in this release", next to version 1, their baked genesis. Version 1 was
#: cb9ada31fbce34103a8b01acecc67bbb8cb0e96c1210bb83e40c5f34d8e6deb5 (the Bridge's recipe of 2026-12-22): 3.0.11 was
#: registered on it and stands. Found on 2026-12-31, when the approved run for 3.1.5 stopped at the first node's draft.
HEAD = "90da03f1032cec66636a55488ddd578258901444a808bd3d6493f5185641042b"
STANDS_ON = "9a2f78cf280536fce00fb01a7b3b56c43306de22739676a4cb8aafe41e4b7b00"


#: The pipeline key the grant names (December 2026 ceremony).
PIPELINE_KEY = "fE2ngZUsFNfE2bkmOwhrPZhK11qa2H7He9bqi1qm14Q"
KEY_PREFIX = "urn:ietf:params:oauth:ckt:sha-256:"


#: The trees the old registry held for the versions released before it was retired, from its backup: the SHA-256 of
#: the compact JSON `{"files":{path:"sha256:<hex>"}}`, paths sorted. A -stable tag that was moved stages another tree,
#: and could forge what its job prints; it cannot match these. A later release has no entry: there the package on PyPI
#: is the check (`check_package`), which nobody can change once it is there.
KNOWN_TREES = {
    "2.18.0": "bc3131846042972d4d515e1c2b9f692fb646c22c3c710a8864d86cc28b234555",
    "3.0.1": "eed989370bcfa44d320ecb4e740784d9630ae8b8bc9e1ce774f3d74f6c69b4e0",
    "3.0.2": "5df9a884fab5e2192f3cbb3a74dd22cc2a46fedc16702053bd034a791ae4faf9",
    "3.0.3": "c693c6442e52de9bfd950f3f23b1e26615ac84a228da79606b7eee775bb230fc",
    "3.0.6": "9666e9398012675ba752d6447ba32b30f1bb662528173a7ffba59a07b1f8167f",
    "3.0.7": "1604e7a3da68b282919e311457134b03b41f04f59d96f510ac9a87df9121ba89",
    "3.0.8": "06673ead57fca25452331a362d7c4734a7011779dc838193906e5fdd50de87dc",
    "3.0.9": "e128fb05742ada5c482b4d51cc344f4d3272bb0e06540c0bd51e40d646270077",
    "3.0.10": "739c9b50ebf6ee1952ee474d0baeb0006c5c672e1bc0a525ea887ea68bf06e81",
    "3.0.11": "b05084928e7adbbb5e3902a0446e21ed78cf3cb564e9239e0ebe7e22477112be",
    "3.0.12": "29adcd907e531b04b5d40a2e1d6196b5cf8a7106dc16212c14b631839eb4f83e",
    "3.0.13": "2e9ee953a5afb0521e1812ca80b761c8f55c4d3409a8feccb61732f74f5d1a28",
}


#: What a package holds besides the tree: its own papers, and the file it starts from, which lies above the folders that an
#: install checks.
BESIDE_THE_TREE = re.compile(r"[^/]+\.dist-info/.+|main\.py")


class RegisterError(RuntimeError):
    """The build was not registered; the message says where and why."""


def _call(url: str, body: Optional[Dict[str, object]] = None) -> Tuple[int, object]:
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "ciris-agent-release"}
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as r:  # noqa: S310 - the fixed nodes above
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise RegisterError(f"{url}: {e}") from None


def tree_hashes(tree: Path) -> Dict[str, str]:
    files = [p for p in tree.rglob("*") if p.is_file()]
    if not files:
        raise RegisterError(f"{tree} has no files")
    return {p.relative_to(tree).as_posix(): "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def tree_hash(files: Dict[str, str]) -> str:
    said = json.dumps({"files": dict(sorted(files.items()))}, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


def check_installs(version: str, server: Optional[str] = None) -> None:
    """Refuse a version whose installs would read their own row as a change of every file. `server`: what it pins."""
    this = tuple(int(n) for n in version.split("."))
    if this <= STANDS_ALREADY:
        return
    if this <= LAST_THAT_CANNOT or (server is not None and tuple(int(n) for n in server.split(".")) < READS_ROWS):
        first = ".".join(map(str, READS_ROWS))
        raise RegisterError(f"{version} is never registered: every install of it would show all its files as changed, and a row "
                            f"can't be taken back (CIRISAgent#1290). The first server that reads a row right is {first}")  # fmt: skip


def check_known(version: str, target: str, files: Dict[str, str]) -> None:
    known = KNOWN_TREES.get(version) if target == TARGET else None
    if known and tree_hash(files) != known:
        raise RegisterError(f"this is not the {version} that was released: its tree is {tree_hash(files)[:16]}…, "
                            f"the old registry held {known[:16]}…. Was the tag moved?")  # fmt: skip


def check_package(tree: Path, wheel: Path) -> int:
    """Refuse a tree that is not, file by file, what this package puts on people's machines. How many files it has."""
    with zipfile.ZipFile(wheel) as package:
        names = [n for n in package.namelist() if not n.endswith("/") and not BESIDE_THE_TREE.fullmatch(n)]
        files = {n: "sha256:" + hashlib.sha256(package.read(n)).hexdigest() for n in names}
    wrong = difference(files, tree_hashes(tree))
    if wrong:
        raise RegisterError(f"the tree is not what {wheel.name} installs: {wrong}")
    return len(files)


def served_hashes(body: object) -> Dict[str, str]:
    """The per-file hashes in a `/v1/builds/<version>` answer, exactly as the node wrote them."""
    manifest = body.get("file_manifest_json") if isinstance(body, dict) else None
    if isinstance(manifest, str):
        manifest = json.loads(manifest)
    files = manifest.get("files", manifest) if isinstance(manifest, dict) else None
    return {str(k): str(v) for k, v in files.items()} if isinstance(files, dict) else {}


def standing(node: str, version: str, target: str) -> Optional[Tuple[Dict[str, str], int]]:
    """The files of the build that stands on `node` and when it was made (seconds), or None when there is none."""
    status, body = _call(f"{node}/v1/builds/{version}?project={PROJECT}&target={target}")
    if status == 404:
        return None
    if status != 200:
        raise RegisterError(f"{node}: reading {version} answered {status}")
    made = body.get("registered_at") if isinstance(body, dict) else None
    return served_hashes(body), made if isinstance(made, int) else 0


def difference(want: Dict[str, str], got: Dict[str, str]) -> str:
    """What an installed agent would find wrong, or ''."""
    if want == got:
        return ""
    if got and all(not v.startswith("sha256:") for v in got.values()):
        return "the node serves hashes without `sha256:`; every installed agent would read every file as changed"
    wrong = sorted(k for k in want.keys() | got.keys() if want.get(k) != got.get(k))
    return f"{len(wrong)} of {len(want)} files differ, first {wrong[:3]}"


def check_node(node: str) -> None:
    status, body = _call(f"{node}/health")
    version = str(body.get("version", "")) if isinstance(body, dict) else ""
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if status != 200 or not found:
        raise RegisterError(f"{node}: /health answered {status} with version {version!r}")
    if tuple(int(n) for n in found.groups()) < MIN_SERVER:
        raise RegisterError(f"{node} runs {version}; builds are registered on 0.7.6 and later (see the module note)")


def _tool(argv: List[str]) -> str:
    done = subprocess.run(["ciris-build-sign", *argv], capture_output=True, text=True)
    if done.returncode != 0:
        raise RegisterError(f"ciris-build-sign {argv[0]}: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout.strip()


def _keys() -> List[str]:
    out = []
    for flag, name in (("--ed25519-seed", "CIRIS_PIPELINE_ED25519_SEED_FILE"), ("--mldsa-secret", "CIRIS_PIPELINE_MLDSA_SEED_FILE")):
        path = os.environ.get(name, "")
        if not path or not Path(path).is_file():
            raise RegisterError(f"{name} names no file")
        out += [flag, path]
    return out


def check_signer(statement: bytes) -> None:
    found = {m.decode() for m in re.findall(re.escape(KEY_PREFIX.encode()) + rb"([\w-]{43})", statement)}
    if found != {PIPELINE_KEY}:
        raise RegisterError(f"signed by {sorted(found) or 'no key this can read'}, not by the pipeline key {PIPELINE_KEY}")


def check_draft(node: str, version: str, target: str, blob: Path) -> None:
    """The node's own draft of this row names the trust root and the acceptance this script signs over."""
    data = blob.read_bytes()
    ask: Dict[str, object] = {"kind": "file_manifest", "project": PROJECT, "version": version, "target": target,
                              "manifest_hash": hashlib.sha256(data).hexdigest(), "manifest_size": len(data),
                              "pipeline_key_id": KEY_PREFIX + PIPELINE_KEY, "cites": []}  # fmt: skip
    for _ in range(12):
        status, body = _call(f"{node}/v1/builds/draft", ask)
        if status != 202:  # 202: the node is still fetching a row it needs
            break
        time.sleep(5)
    payload = str(body.get("payload", "")) if isinstance(body, dict) else ""
    missing = [name for name, row in (("trust root", HEAD), ("acceptance", STANDS_ON)) if row not in payload]
    if status != 200 or missing:
        raise RegisterError(f"{node}: its draft answered {status} and names another {' and '.join(missing) or 'row'}; "
                            "HEAD or STANDS_ON in this script is out of date")  # fmt: skip


def check_rows(node: str, version: str, target: str, blob: Path) -> None:
    """Every row `node` holds about this build, standing or not, names the blob about to be sent.

    Two blobs under one version and target from one key refuse each other for good: the version answers 404 and
    nothing repairs it. The blob carries its tool's version, so the same files made with another ciris-verify count
    as another blob, and rows reach the other nodes by themselves."""
    ours = hashlib.sha256(blob.read_bytes()).hexdigest()
    status, body = _call(f"{node}/v1/builds/{PROJECT}/{version}?target={target}")
    rows = body.get("rows") if isinstance(body, dict) else None
    if status != 200 or not isinstance(rows, list):
        raise RegisterError(f"{node}: listing the rows of {version} answered {status}")
    others = [r for r in rows if not isinstance(r, dict) or r.get("manifest_hash") != ours]
    if others:
        raise RegisterError(f"{node} holds {len(others)} row(s) about {version} {target} with another blob than {ours[:16]}…; "
                            "sending this one would lose the version on every node")  # fmt: skip


def register(version: str, target: str, tree: Path, nodes: List[str], send: bool) -> None:
    check_installs(version)
    want = tree_hashes(tree)
    check_known(version, target, want)
    with tempfile.TemporaryDirectory() as tmp:
        blob, statement = Path(tmp) / "tree.blob", Path(tmp) / "row.cose"
        _tool(["file-manifest", "--tree", str(tree), "--project", PROJECT, "--version", version, "--target", target, "-o", str(blob)])
        print(f"{version} {target}: {len(want)} files", flush=True)

        def row(made: int) -> List[str]:
            return ["register-edition2", "--project", PROJECT, "--version", version, "--target", target,
                    "--tree-manifest", str(blob), *_keys(), "--head", HEAD, "--stands-on", STANDS_ON,
                    "--asserted-at", str(made * 1000), "--statement-output", str(statement)]  # fmt: skip

        now = int(time.time())
        _tool([*row(now), "--dry-run"])
        check_signer(statement.read_bytes())
        print("  signed by the pipeline key, and checked")

        # Every node is judged before any is written to: a build on one node of three is one half the agents miss.
        # A dry run asks them all the same. It used to end above, having asked no node, so that the nodes' move to
        # another trust root showed only in the run the owner had already approved (3.1.5, 2026-12-31).
        todo, made = [], now
        for node in nodes:
            check_node(node)
            check_draft(node, version, target, blob)
            check_rows(node, version, target, blob)
            held = standing(node, version, target)
            if held is None:
                todo.append(node)
                print(f"  {node}: asked, and nothing speaks against the row")
                continue
            wrong = difference(want, held[0])
            if wrong:
                raise RegisterError(f"{node} already holds another {version} {target}: {wrong}")
            if not held[1]:
                raise RegisterError(f"{node} holds {version} {target} and does not say since when; the same row cannot be made")
            made = held[1]
            print(f"  {node}: already stands")
        if not send:
            print(f"  dry run: every node asked, nothing sent ({len(todo)} of {len(nodes)} would get the row)")
            return
        for node in todo:
            _tool([*row(made), "--server", node])
            back = standing(node, version, target)
            wrong = difference(want, back[0] if back else {})
            if wrong:
                raise RegisterError(f"{node}: registered, but reading it back: {wrong}")
            print(f"  {node}: registered and read back")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", required=True, help="plain X.Y.Z, without a channel")
    ap.add_argument("--tree", type=Path, help="the staged tree (tools/dev/stage_runtime.py)")
    ap.add_argument("--server", help="the ciris-server this version pins")
    ap.add_argument("--only-ask", action="store_true", help="say whether this version may be registered, and do nothing")
    ap.add_argument("--same-as", type=Path, metavar="WHEEL", help="say whether the tree is what this package installs")
    ap.add_argument("--target", default=TARGET)
    ap.add_argument("--node", action="append", help="default: every registry node")
    ap.add_argument("--send", action="store_true", help="register; without it, sign and ask every node, and send no row")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        ap.error("--version is X.Y.Z")
    if args.tree is None and not args.only_ask:
        ap.error("--tree is missing")
    try:
        check_installs(args.version, args.server)
        if args.only_ask:
            return 0
        if args.same_as:
            print(f"{args.version}: {check_package(args.tree, args.same_as)} files, each as {args.same_as.name} has it")
            return 0
        register(args.version, args.target, args.tree, args.node or list(NODES), args.send)
    except RegisterError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
