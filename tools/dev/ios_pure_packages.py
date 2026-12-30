#!/usr/bin/env python3
"""Are the iPhone app's Python packages the ones we name in apps/ios/pure_packages.txt?

The bundle (`apps/ios/Resources.zip`) carries its packages with it, so nothing renews them by itself. What stands in the
list is put into the bundle from PyPI, checksum and all, and the release gate asks for it.

    python3 tools/dev/ios_pure_packages.py            exit 0 = the bundle has them, exit 1 = what is wrong
    python3 tools/dev/ios_pure_packages.py --write    puts them in, on any system

Only packages without compiled parts: the others need a build for the iPhone. `--write` changes the folder beside the
bundle as well (apps/ios/Resources/app_packages), because tools/update_substrate_libs.py makes the bundle from it.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List, Mapping, Set

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.dev.ios_bundle import put, refused_by_the_app  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
IOS = ROOT / "apps" / "ios"
BUNDLE = IOS / "Resources.zip"
TREE = IOS / "Resources" / "app_packages"
PINS = IOS / "pure_packages.txt"
INSIDE = "app_packages/"
#: The Python that the iPhone app brings with it.
PYTHON = "3.10"


def _plain(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(text: str) -> Dict[str, str]:
    found = re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s\\]+)\s+--hash=sha256:[0-9a-f]{64}\s*$", text, re.M)
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    if len(found) != len(lines):
        raise ValueError(f"{PINS.name}: every line is `name==version --hash=sha256:...`")
    return {_plain(name): version for name, version in found}


def _infos(names: List[str]) -> Dict[str, List[str]]:
    """The dist-info folders of each package, by its plain name."""
    found: Dict[str, List[str]] = {}
    for name in names:
        m = re.match(rf"{INSIDE}(([A-Za-z0-9_.]+)-[^/]+\.dist-info)/METADATA$", name)
        if m:
            found.setdefault(_plain(m[2]), []).append(m[1])
    return found


def _record(text: str) -> Dict[str, str]:
    """File -> its checksum as the package gives it ("" where it gives none)."""
    return {row[0]: row[1] for row in csv.reader(text.splitlines()) if row}


def differences(bundle: Path, wanted: Mapping[str, str]) -> List[str]:
    found = []
    with zipfile.ZipFile(bundle) as z:
        infos = _infos(z.namelist())
        for name, version in sorted(wanted.items()):
            have = infos.get(name, [])
            versions = [info[: -len(".dist-info")].rsplit("-", 1)[1] for info in have]
            if versions != [version]:
                found.append(f"{name}: {', '.join(versions) or 'none'} in the bundle, {version} in {PINS.name}")
                continue
            inside = set(z.namelist())
            for file, checksum in _record(z.read(f"{INSIDE}{have[0]}/RECORD").decode()).items():
                if not checksum:
                    continue
                kind, _, value = checksum.partition("=")
                got = hashlib.new(kind, z.read(INSIDE + file)).digest() if INSIDE + file in inside else b""
                if base64.urlsafe_b64encode(got).rstrip(b"=").decode() != value:
                    found.append(f"{name}: {file} is not the package's own")
    return found


def _download(to: Path) -> List[Path]:
    subprocess.run(
        [sys.executable, "-m", "pip", "download", "-q", "--no-deps", "--require-hashes", "--only-binary=:all:"]
        + ["--implementation", "py", "--abi", "none", "--platform", "any", "--python-version", PYTHON]
        + ["-d", str(to), "-r", str(PINS)],
        check=True,
    )
    return sorted(to.glob("*.whl"))


def _tops(files: Mapping[str, str]) -> Set[str]:
    """The folders and files a package has beside the others. Not what it puts elsewhere (`../../bin/...`)."""
    return {file.split("/")[0] for file in files if not file.startswith(("..", "/"))} - {"__pycache__", "bin"}


def _wheel(path: Path) -> Dict[str, bytes]:
    with zipfile.ZipFile(path) as w:
        files = {name: w.read(name) for name in w.namelist() if not name.endswith("/")}
    if any(name.endswith((".so", ".dylib", ".pyd")) for name in files):
        raise ValueError(f"{path.name} has compiled parts")
    return files


def write(bundle: Path, tree: Path, wheels: List[Path]) -> None:
    """Each wheel in place of what the bundle has of its package, and in the folder beside it where that has it too."""
    fresh = {_plain(wheel.name.split("-")[0]): _wheel(wheel) for wheel in wheels}
    new = bundle.with_name(bundle.name + ".new")
    with zipfile.ZipFile(bundle) as old, zipfile.ZipFile(new, "w", zipfile.ZIP_DEFLATED) as z:
        infos = _infos(old.namelist())
        gone = {
            name: {
                top
                for info in infos.get(name, [])
                for top in _tops(_record(old.read(f"{INSIDE}{info}/RECORD").decode()))
            }
            for name in fresh
        }
        every = set().union(*gone.values(), *(_tops(dict.fromkeys(files, "")) for files in fresh.values()))
        for entry in old.infolist():
            inside = entry.filename.startswith(INSIDE)
            if not inside or entry.filename[len(INSIDE) :].split("/")[0] not in every:
                put(z, entry, old.read(entry))
        for files in fresh.values():
            for name, content in sorted(files.items()):
                put(z, INSIDE + name, content)
    new.replace(bundle)
    for package, files in fresh.items():
        there = [tree / top for top in gone[package] if (tree / top).exists()]
        for path in there:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        for name, content in files.items() if there else ():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_bytes(content)


def main() -> int:
    wanted = pins(PINS.read_text(encoding="utf-8"))
    if "--write" in sys.argv[1:]:
        with tempfile.TemporaryDirectory() as tmp:
            write(BUNDLE, TREE, _download(Path(tmp)))
    found = differences(BUNDLE, wanted) + refused_by_the_app(BUNDLE)
    for line in found[:40]:
        print(f"::error::iPhone bundle: {line}")
    if found:
        print("::error::Put the packages in with: python3 tools/dev/ios_pure_packages.py --write")
        return 1
    print(f"The iPhone bundle has the {len(wanted)} packages of {PINS.name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
