#!/usr/bin/env python3
"""Will a release fit on PyPI? It takes 10 GiB per project and 100 MiB per file, and refuses the file that is over.

Twine stops at the first refusal and leaves half a release. The plain wheel goes up first, so everybody whose own wheel
was refused gets that one, without the desktop app: it happened with 2.7.4, and 3.1.0 would have done it to Windows
(250 MiB free, 294 needed). So the room is counted before the first file, and once more at the start of a release run,
an hour before the files exist.

  python tools/release/pypi_room.py dist/*.whl                  do these files fit?
  python tools/release/pypi_room.py --like-last ciris-agent     does another release of the last one's size fit?

A project that an organisation owns has twice the limits: set PYPI_PROJECT_GIB=20 and PYPI_FILE_MIB=200 then.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

MIB, GIB = 2**20, 2**30


@dataclass(frozen=True)
class Held:
    """What PyPI holds of a project."""

    files: Dict[str, int]  # name -> bytes, of every release
    last: int  # bytes of the newest release


def held(project: str) -> Held:
    request = urllib.request.Request(f"https://pypi.org/pypi/{project}/json", headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=30) as r:  # nosec B310 - a fixed https address
            doc = json.load(r)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # the project's first release
            return Held({}, 0)
        raise
    files = {f["filename"]: int(f["size"]) for release in doc["releases"].values() for f in release}
    return Held(files, sum(int(f["size"]) for f in doc["urls"]))


def refused(project: str, new: Dict[str, int], there: Held, project_gib: int, file_mib: int) -> List[str]:
    """Why these files (name -> bytes) would not all be taken; empty when they would. A file PyPI has already is skipped,
    as twine does with --skip-existing."""
    new = {name: size for name, size in new.items() if name not in there.files}
    wrong = [f"{n} is {s / MIB:.1f} MiB; PyPI takes {file_mib} MiB per file" for n, s in new.items() if s > file_mib * MIB]
    free = project_gib * GIB - sum(there.files.values())
    if sum(new.values()) > free:
        wrong.append(
            f"{project} needs {sum(new.values()) / MIB:.0f} MiB on PyPI and {max(free, 0) / MIB:.0f} MiB are free. Its owner "
            f"can delete old releases at https://pypi.org/manage/project/{project}/releases/ (that cannot be undone), or "
            "move the project to an organisation, which has twice the room. Then run the failed jobs again."
        )
    return wrong


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="*", type=Path)
    p.add_argument("--like-last", metavar="PROJECT")
    a = p.parse_args()
    if bool(a.files) == bool(a.like_last):
        p.error("name the files, or --like-last PROJECT")
    limits = (int(os.environ.get("PYPI_PROJECT_GIB") or 10), int(os.environ.get("PYPI_FILE_MIB") or 100))
    wrong: List[str] = []
    if a.like_last:
        there = held(a.like_last)
        wrong = refused(a.like_last, {"a release like the last one": there.last}, there, limits[0], limits[0] * 1024)
    else:
        projects: Dict[str, Dict[str, int]] = {}
        for f in a.files:
            projects.setdefault(re.sub(r"[-_.]+", "-", f.name.split("-")[0]).lower(), {})[f.name] = f.stat().st_size
        for project, new in projects.items():
            wrong += refused(project, new, held(project), *limits)
    for w in wrong:
        print(f"::error::{w}")
    if not wrong:
        print("PyPI has the room")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
