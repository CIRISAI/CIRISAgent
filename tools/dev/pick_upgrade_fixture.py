"""Choose the upgrade fixture the long-jump job boots against, and unpack it into a folder of its own.

Prints the name of the one it brought: the OLDEST fixture kept on GitHub that this code must be able to read: captured by a
released version from ``FIRST_READ`` up to this one. A fixture of a newer version holds migrations this code does not
ship, so booting it tests a downgrade.

Asked for BY NAME, one released version after the other. Until 3.1.1 the job looked through the newest 100 artifacts, and
that is a few hours of this repository: it either found nothing or a fixture of the same day (2026-12-23).
"""

import argparse
import io
import json
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

Version = Tuple[int, int, int]

#: The first version whose data this code reads. A 2.x home is not brought over: 3.0 was a new installation.
FIRST_READ: Version = (3, 0, 0)

#: What captures fixtures, the one with most in it first.
SOURCES = ("qa-full", "memory-burst")

_TAG = re.compile(r"refs/tags/v(\d+)\.(\d+)\.(\d+)-stable$")
_VERSION = re.compile(r'^CIRIS_VERSION\s*=\s*"(\d+)\.(\d+)\.(\d+)', re.MULTILINE)
_CONSTANTS = Path(__file__).resolve().parents[2] / "ciris_engine" / "constants.py"


def current_version(constants: Path = _CONSTANTS) -> Version:
    match = _VERSION.search(constants.read_text(encoding="utf-8"))
    if match is None:
        raise SystemExit(f"CIRIS_VERSION not found in {constants}")
    major, minor, patch = (int(part) for part in match.groups())
    return (major, minor, patch)


def names(tags: Iterable[str], version: Version) -> List[str]:
    """The fixtures worth asking for, the longest jump first."""
    released = set()
    for tag in tags:
        match = _TAG.search(tag)
        if match is None:
            continue
        major, minor, patch = (int(part) for part in match.groups())
        if FIRST_READ <= (major, minor, patch) <= version:
            released.add((major, minor, patch))
    return [f"upgrade-fixture-{a}.{b}.{c}-stable-{source}" for a, b, c in sorted(released) for source in SOURCES]


def pick(wanted: Iterable[str], kept: Callable[[str], List[Dict[str, Any]]]) -> Optional[Tuple[str, int]]:
    """The first of ``wanted`` that GitHub still keeps, with its artifact id; ``kept`` lists the artifacts of a name."""
    for name in wanted:
        for artifact in kept(name):
            if artifact.get("name") == name and not artifact.get("expired", True):
                return name, int(artifact["id"])
    return None


def _ask(path: str) -> Any:
    """GitHub's answer. It cuts its JSON short for this repository now and then (2026-09-25), so five tries."""
    for attempt in range(1, 6):
        got = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
        if got.returncode == 0:
            try:
                return json.loads(got.stdout)
            except ValueError:
                pass
        print(f"{path}: try {attempt} failed: {(got.stderr or 'no JSON').strip()[:200]}", file=sys.stderr)
        time.sleep(attempt * 3)
    raise SystemExit(f"::error::GitHub did not answer {path} in five tries; the fixture cannot be chosen.")


def unpack(archive: bytes, into: Path) -> bool:
    """Unpack a fixture; False when it brought no database (the agent would start as a new one, and test nothing)."""
    into.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        z.extractall(into)
    return any(path.stat().st_size > 0 for path in into.rglob("ciris_engine.db"))


def _download(repo: str, artifact: int) -> bytes:
    path = f"repos/{repo}/actions/artifacts/{artifact}/zip"
    return subprocess.run(["gh", "api", path], capture_output=True, check=True, timeout=600).stdout


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--name", default="", help="this fixture and no other")
    parser.add_argument("--run", default="", help="of this workflow run (with --name)")
    parser.add_argument("--into", type=Path, required=True, help="the folder to unpack it into")
    args = parser.parse_args(argv[1:])
    listed = (
        f"repos/{args.repo}/actions/runs/{args.run}/artifacts" if args.run else f"repos/{args.repo}/actions/artifacts"
    )
    wanted = [args.name] if args.name else []
    if not wanted:
        tags = _ask(f"repos/{args.repo}/git/matching-refs/tags/v")
        wanted = names((str(tag.get("ref", "")) for tag in tags), current_version())
    found = pick(wanted, lambda name: list(_ask(f"{listed}?per_page=10&name={name}")["artifacts"]))
    if found is None:
        print(f"::error::None of {len(wanted)} upgrade fixtures is kept: {', '.join(wanted[:4])} ...", file=sys.stderr)
        return 1
    name, artifact = found
    if not unpack(_download(args.repo, artifact), args.into):
        print(f"::error::{name} brought no database", file=sys.stderr)
        return 1
    print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
