#!/usr/bin/env python3
"""Fail when a built wheel carries CRLF in a file it ships as text.

The agent's text files are hashed: identity templates against the signed
template manifest, every module against the integrity manifest, the accord
texts against theirs. Those hashes are of the LF bytes in the repository. A
wheel built on Windows from a CRLF checkout carries different bytes, and every
installer user then fails those checks (3.0.6: the shipped template was "not
verified", so its base link surfaced as a deferral). `.gitattributes` keeps
checkouts LF; this checks the artifact itself, after the build.

    python tools/dev/check_wheel_line_endings.py dist/*.whl
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from typing import List

#: Suffixes the agent ships as text whose bytes something hashes or parses.
TEXT_SUFFIXES = (".py", ".yaml", ".yml", ".json", ".txt", ".md", ".toml", ".cfg")


def crlf_members(wheel: Path) -> List[str]:
    """Names of the wheel's text members that contain a CRLF."""
    found: List[str] = []
    with zipfile.ZipFile(wheel) as zf:
        for name in zf.namelist():
            if name.endswith(TEXT_SUFFIXES) and b"\r\n" in zf.read(name):
                found.append(name)
    return found


def main(argv: List[str]) -> int:
    if not argv:
        print("usage: check_wheel_line_endings.py WHEEL [WHEEL ...]", file=sys.stderr)
        return 2
    failed = False
    for arg in argv:
        bad = crlf_members(Path(arg))
        if bad:
            failed = True
            print(f"::error::{arg}: {len(bad)} text file(s) carry CRLF (built from a CRLF checkout?)")
            for name in bad[:20]:
                print(f"  {name}")
        else:
            print(f"{arg}: every text file is LF")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
