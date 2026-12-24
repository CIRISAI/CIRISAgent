#!/usr/bin/env python3
"""Does the iPhone bundle carry the code of this tree, file by file?

`apps/ios/Resources.zip` is committed, and has its own copy of ciris_engine, ciris_adapters, ciris_ios and the texts. The
test beside it (tests/tools/test_ios_bundle_engine_is_current.py) compares the version alone, so a fix made within one
version left the iPhone with the code from before the fix, and nothing said so (found on 3.1.2, 2026-12-24).

Asked by the release gate, not by every pull request: the bundle is 36 MB, and is made once the code has settled.

Exit 0 = the same. Exit 1 = the names of the files that differ.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[2]

#: Folder in the bundle -> where it comes from.
SOURCES: Dict[str, str] = {
    "app/ciris_engine/": "ciris_engine/",
    "app/ciris_adapters/": "ciris_adapters/",
    "app/ciris_ios/": "apps/ios/Resources/app/ciris_ios/",
    "app/localization/": "apps/ios/Resources/app/localization/",
}

#: Start a desktop or a server, and have never been in the bundle.
NOT_ON_AN_IPHONE = frozenset(
    {"ciris_engine/cli.py", "ciris_engine/desktop_launcher.py", "ciris_engine/desktop_server.py"}
)


def _source_of(name: str) -> str:
    """Where a file of the bundle comes from in this tree; "" when it is not ours (a library, the Python runtime)."""
    return next((source + name[len(folder) :] for folder, source in SOURCES.items() if name.startswith(folder)), "")


def differences(bundle: Path, root: Path) -> List[str]:
    """One line for every file that is not the same in the bundle and in the tree."""
    found: List[str] = []
    bundled = set()
    with zipfile.ZipFile(bundle) as z:
        for name in z.namelist():
            source = _source_of(name)
            if not source or name.endswith(("/", ".pyc")):
                continue
            bundled.add(source)
            path = root / source
            if not path.is_file():
                # Some of the shims in ciris_ios are in the bundle and nowhere else: there is nothing to compare.
                if source.startswith(("ciris_engine/", "ciris_adapters/")) and name.endswith(".py"):
                    found.append(f"only in the bundle: {source}")
            elif path.read_bytes() != z.read(name):
                found.append(f"differs: {source}")
    for folder in ("ciris_engine", "ciris_adapters"):
        for path in (root / folder).rglob("*.py"):
            source = path.relative_to(root).as_posix()
            if source not in bundled and source not in NOT_ON_AN_IPHONE and not path.name.startswith("_build_secrets"):
                found.append(f"not in the bundle: {source}")
    return sorted(found)


def main() -> int:
    found = differences(ROOT / "apps" / "ios" / "Resources.zip", ROOT)
    for line in found[:40]:
        print(f"::error::iPhone bundle: {line}")
    if found:
        print(f"::error::{len(found)} files of apps/ios/Resources.zip are not this tree's. Make the bundle again.")
        return 1
    print("The iPhone bundle carries this tree's code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
