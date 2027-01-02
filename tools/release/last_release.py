"""The newest released version, out of a list of tags.

    git ls-remote --tags --refs origin 'refs/tags/v*-stable' | python3 tools/release/last_release.py --not v3.2.0-stable

Reads tags on standard input, one a line, as `git ls-remote` prints them (a hash, a tab, `refs/tags/<tag>`) or as
bare names. Prints the newest of the form `vX.Y.Z-stable`. Anything else on a line is passed over.

`--not TAG` leaves one tag out: a check of an update must not update a version from itself, which is what "the
newest release" would mean on the commit that release was made from.

The check of an update on Android once started from a version written into its workflow, five releases old by then
(CIRISAgent#1559). A person's phone holds what the last release wrote, so that is where the check starts.
"""

from __future__ import annotations

import argparse
import re
import sys
from typing import Iterable, List, Optional, Tuple

RELEASED = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-stable$")


def _tag(line: str) -> str:
    """The tag of one line: the last field, without `refs/tags/`."""
    fields = line.split()
    if not fields:
        return ""
    name = fields[-1]
    return name[len("refs/tags/") :] if name.startswith("refs/tags/") else name


def _numbers(tag: str) -> Optional[Tuple[int, int, int]]:
    found = RELEASED.match(tag)
    if found is None:
        return None
    return int(found.group(1)), int(found.group(2)), int(found.group(3))


def released(lines: Iterable[str]) -> List[str]:
    """Every released version among the lines, oldest first, each once."""
    tags = {tag for tag in (_tag(line) for line in lines) if _numbers(tag) is not None}
    return sorted(tags, key=lambda tag: _numbers(tag) or (0, 0, 0))


def newest(lines: Iterable[str], leave_out: Optional[str] = None) -> Optional[str]:
    """The newest released version among the lines, or None when there is none."""
    kept = [tag for tag in released(lines) if tag != leave_out]
    return kept[-1] if kept else None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--not", dest="leave_out", default=None, help="a tag to leave out, such as this tree's own")
    arguments = parser.parse_args(argv)
    found = newest(sys.stdin, arguments.leave_out)
    if found is None:
        print("no released version (vX.Y.Z-stable) among the tags given", file=sys.stderr)
        return 1
    print(found)
    return 0


if __name__ == "__main__":
    sys.exit(main())
