#!/usr/bin/env python3
"""Fail when a built wheel and the tree that is registered for it are not the same files.

Every installation compares its own files with the registered tree (tools/dev/stage_runtime.py decides what is in it).
A Python file under our folders that the tree does not list fails that check as a whole, and so does a listed one that
is missing: up to 3.1.2 the wheel shipped three tests and four examples, so no installation by pip could ever pass
(found on a real 3.0.11, 2026-12-24).

    python tools/dev/check_wheel_against_tree.py dist/*.whl
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path, PurePosixPath
from typing import List, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.dev.stage_runtime import CANONICAL_RULES  # noqa: E402


def ours(wheel: Path) -> Set[str]:
    """The wheel's files under our folders, by the path they are installed at."""
    with zipfile.ZipFile(wheel) as archive:
        installed = [name.split(".data/purelib/", 1)[-1] for name in archive.namelist() if not name.endswith("/")]
    return {name for name in installed if PurePosixPath(name).parts[0] in CANONICAL_RULES.include_roots}


def listed(root: Path = ROOT) -> Set[str]:
    """What the registered tree of this checkout lists."""
    return {
        path.relative_to(root).as_posix()
        for folder in CANONICAL_RULES.include_roots
        for path in (root / folder).rglob("*")
        if path.is_file() and not CANONICAL_RULES.is_exempt(path.relative_to(root))
    }


def differences(wheel: Path, root: Path = ROOT) -> Tuple[List[str], List[str]]:
    """(Python files the tree does not list, listed files the wheel does not have)."""
    shipped, tree = ours(wheel), listed(root)
    return sorted(name for name in shipped - tree if name.endswith(".py")), sorted(tree - shipped)


def main(argv: List[str]) -> int:
    if not argv:
        print("usage: check_wheel_against_tree.py WHEEL [WHEEL ...]", file=sys.stderr)
        return 2
    failed = False
    for arg in argv:
        extra, missing = differences(Path(arg))
        for what, names in (
            ("not in the registered tree", extra),
            ("in the registered tree, not in the wheel", missing),
        ):
            if names:
                failed = True
                print(f"::error::{arg}: {len(names)} file(s) {what}")
                print("\n".join(f"  {name}" for name in names[:20]))
        if not extra and not missing:
            print(f"{arg}: the same files as the registered tree")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
