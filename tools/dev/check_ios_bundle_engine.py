#!/usr/bin/env python3
"""Does the iPhone bundle carry the code of this tree, file by file?

`apps/ios/Resources.zip` is committed, and has its own copy of ciris_engine, ciris_adapters, ciris_ios and the texts. The
test beside it (tests/tools/test_ios_bundle_engine_is_current.py) compares the version alone, so a fix made within one
version left the iPhone with the code from before the fix, and nothing said so (found on 3.1.2, 2026-12-24).

Asked by the release gate, not by every pull request: the bundle is 36 MB, and is made once the code has settled.

    python3 tools/dev/check_ios_bundle_engine.py            exit 0 = the same, exit 1 = the names of the files that differ
    python3 tools/dev/check_ios_bundle_engine.py --write    puts this tree's files into the bundle, on any system

`--write` leaves the libraries and the Python runtime as they are: those come from tools/update_substrate_libs.py, which
goes first after a new ciris-server.
"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.dev.ios_bundle import put, refused_by_the_app  # noqa: E402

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


def _ours(root: Path) -> Dict[str, Path]:
    """Every file of this tree that belongs into the bundle, by its name there. Only what git knows: a build leaves more."""
    asked = ["git", "-C", str(root), "ls-files", "-z", "--", *SOURCES.values()]
    known = subprocess.run(asked, capture_output=True, check=True, text=True).stdout.split("\0")
    return {
        folder + name[len(source) :]: root / name
        for folder, source in SOURCES.items()
        for name in known
        if name.startswith(source) and name not in NOT_ON_AN_IPHONE and not name.endswith(".md")
    }


def _is_left_over(name: str, ours: Dict[str, Path]) -> bool:
    """A file of ours that this tree has no more. ciris_ios is not asked: some of its shims are only in the bundle."""
    return name.startswith(("app/ciris_engine/", "app/ciris_adapters/")) and name.endswith(".py") and name not in ours


def differences(bundle: Path, root: Path) -> List[str]:
    """One line for every file that is not the same in the bundle and in the tree."""
    ours = _ours(root)
    with zipfile.ZipFile(bundle) as z:
        names = set(z.namelist())
        found = [f"only in the bundle: {name[len('app/') :]}" for name in names if _is_left_over(name, ours)]
        for name, path in ours.items():
            if name not in names:
                found.append(f"not in the bundle: {path.relative_to(root).as_posix()}")
            elif z.read(name) != path.read_bytes():
                found.append(f"differs: {path.relative_to(root).as_posix()}")
    return sorted(found)


def write(bundle: Path, root: Path) -> None:
    """The same bundle with this tree's files in it."""
    ours = _ours(root)
    new = bundle.with_name(bundle.name + ".new")
    with zipfile.ZipFile(bundle) as old, zipfile.ZipFile(new, "w", zipfile.ZIP_DEFLATED) as z:
        for entry in old.infolist():
            if not _is_left_over(entry.filename, ours):
                path = ours.pop(entry.filename, None)
                put(z, entry, path.read_bytes() if path else old.read(entry))
        for name, path in sorted(ours.items()):
            put(z, name, path.read_bytes())
    new.replace(bundle)


def main() -> int:
    bundle = ROOT / "apps" / "ios" / "Resources.zip"
    if "--write" in sys.argv[1:]:
        write(bundle, ROOT)
    found = differences(bundle, ROOT) + refused_by_the_app(bundle)
    for line in found[:40]:
        print(f"::error::iPhone bundle: {line}")
    if found:
        print(f"::error::{len(found)} files of apps/ios/Resources.zip are not this tree's. Put them in with --write.")
        return 1
    print("The iPhone bundle carries this tree's code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
