#!/usr/bin/env python3
"""Copy the CIRIS Desktop uber-jar out of a downloaded `ciris-client` wheel.

The desktop app is built by CIRISAI/CIRISClient and published inside the
`ciris-client` PLATFORM wheels. This lifts it into `ciris_engine/desktop_app/`,
which is where `setup.py` looks to derive our wheel's platform tag, where
MANIFEST.in ships it from, and where `ciris_engine/desktop_launcher.py` globs
for it at runtime.

A script rather than an inline heredoc because the same three lines run in two
CI jobs (the wheel matrix and the Windows installer) on two shells, and an
inline `python - <<EOF` inside a `run:` block is indentation-sensitive in a way
that has bitten this workflow before.

On the way it leaves out what this jar's system can never load: JNA brings its helper library for some 25 systems,
AIX and Solaris among them, and Jansi (colours in a terminal) for five. 3.1.3's Mac wheel was 0.6 MiB over the 100 that
PyPI takes per file, and 3.1.4's would have been 0.1 over with ciris-client 0.8.2.

Exits non-zero with a GitHub-annotated message on anything ambiguous. The
important case is the JAR-FREE universal wheel: `ciris-client` publishes a
3 MB `py3-none-any` wheel alongside the ~63 MB platform wheels so that Android
and other non-desktop targets do not carry 60 MB of Java. Downloading on a
host that resolves the universal wheel yields no jar at all, and that must fail
loudly here rather than produce a wheel with a silently missing desktop app.
"""

from __future__ import annotations

import glob
import io
import os
import re
import sys
import zipfile

#: The jar's own name says which system it is for: CIRIS-macos-arm64-1.8.0.jar.
_OWN_NAMES = {"macos": {"darwin", "Mac"}, "linux": {"linux", "Linux"}, "windows": {"win32", "Windows"}}
#: A folder that holds JNA's or Jansi's library for one system, and what each of them calls the system.
_LIBRARY = re.compile(r"^(?:com/sun/jna/([a-z0-9]+)-[a-z0-9-]+|org/fusesource/jansi/internal/native/([A-Za-z0-9]+))/")


def without_foreign_libraries(name: str, jar: bytes) -> bytes:
    """`jar` without JNA's and Jansi's libraries for other systems; every other entry stays as it is, in its order."""
    system = name.split("-")[1] if name.count("-") >= 2 else ""
    own = _OWN_NAMES.get(system)
    if own is None:
        raise ValueError(f"{name} does not say which system it is for")
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(jar)) as old, zipfile.ZipFile(out, "w") as new:
        entries = old.infolist()
        foreign = {e.filename for e in entries if (m := _LIBRARY.match(e.filename)) and (m[1] or m[2]) not in own}
        if not foreign:
            return jar
        if len({e.filename for e in entries}) != len(entries):
            raise ValueError(f"{name} holds a name twice, and which one Java takes is not ours to choose")
        if any(re.match(r"^META-INF/[^/]+\.(SF|RSA|DSA|EC)$", e.filename) for e in entries):
            raise ValueError(f"{name} is signed; a changed copy would be refused")
        for entry in entries:
            if entry.filename not in foreign:
                new.writestr(entry, old.read(entry), compresslevel=9)
    return out.getvalue()


def freshness_tail(client_version: str) -> str:
    """The part of the client version that appears in the jar's filename.

    Upstream names the jar for its OWN product version, not the wheel's:
    ciris-client 0.5.192 ships `CIRIS-linux-x64-1.5.192.jar`. Asserting the jar
    contains "0.5.192" therefore fails on every correct build. Compare on the
    `minor.patch` tail, which is shared and still moves on every release -- so a
    jar left over from an earlier client is still caught.

    A PEP 440 LOCAL SEGMENT IS NOT PART OF THE PRODUCT VERSION. A preview build
    is `0.5.208+preview.g7058419`, and upstream still names its jar
    `CIRIS-linux-x64-1.5.208.jar` -- correctly, because `+local` identifies the
    BUILD, not the release it is built from. Comparing against the segment made
    every preview look stale. Strip it, and the check still does its real job:
    a jar from an earlier RELEASE is caught exactly as before.
    """
    client_version = client_version.split("+", 1)[0]
    parts = client_version.split(".")
    return ".".join(parts[1:]) if len(parts) > 2 else client_version


def is_app_of(jar_name: str, client_version: str) -> bool:
    """Whether this jar is the desktop app of that client, and not one left over from another."""
    return jar_name.endswith(f".{freshness_tail(client_version)}.jar")


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 4):
        print(f"usage: {argv[0]} <wheel-dir> <dest-dir> [expected-client-version]", file=sys.stderr)
        return 2

    wheel_dir, dest_dir = argv[1], argv[2]
    expected = argv[3] if len(argv) == 4 else None

    wheels = sorted(glob.glob(os.path.join(wheel_dir, "*.whl")))
    if len(wheels) != 1:
        print(f"::error::expected exactly ONE client wheel in {wheel_dir}, got {wheels}")
        return 1
    wheel = wheels[0]

    with zipfile.ZipFile(wheel) as z:
        jars = [n for n in z.namelist() if n.endswith(".jar")]
        if not jars:
            print(
                f"::error::{os.path.basename(wheel)} contains no .jar. The universal "
                "(py3-none-any) ciris-client wheel is JAR-FREE by design; this job needs a "
                "PLATFORM wheel. Check what pip resolved for this runner."
            )
            return 1
        if len(jars) > 1:
            print(f"::error::expected exactly ONE jar in {os.path.basename(wheel)}, got {jars}")
            return 1

        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(jars[0]))
        whole = z.read(jars[0])
        try:
            slim = without_foreign_libraries(os.path.basename(dest), whole)
        except ValueError as e:
            print(f"::error::{e}")
            return 1
        with open(dest, "wb") as out:
            out.write(slim)

    print(
        f"vendored {os.path.basename(dest)} ({len(slim) / 1048576:.1f} MB, {(len(whole) - len(slim)) / 1048576:.1f} MB of "
        f"other systems' libraries left out) from {os.path.basename(wheel)}"
    )

    if expected:
        tail = freshness_tail(expected)
        if not is_app_of(os.path.basename(dest), expected):
            print(
                f"::error::{os.path.basename(dest)} does not carry the pinned client {expected} "
                f"(looked for {tail!r}) — this is a STALE artifact, not a fresh download"
            )
            return 1
        print(f"freshness ok: jar carries {tail} for pinned client {expected}")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
