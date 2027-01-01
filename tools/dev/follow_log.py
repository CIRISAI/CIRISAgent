#!/usr/bin/env python3
"""Copy the lines of a log that match, as they are written: through its rotations, and through a `latest` link that is
pointed at a new file.

    follow_log.py logs/latest.log --match "Work round [0-9]+: completed|Admission: " > logs/rounds.log &

The Memory Benchmark did this with `tail -F file | grep`, and on the ubuntu-26.04 runners that wrote nothing: the file
was empty in green runs too (found 2026-12-31). The rounds of a slow run then had to be dug out of the rotated logs,
which keep the last twenty megabytes, about twenty rounds of sixty.

What is in the file when this starts is not copied (it belongs to whatever ran before). A file that takes the name
later is read from its beginning. It ends on SIGTERM or SIGINT, after one last look.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import sys
import time
from typing import IO, List, Optional, Pattern, Tuple


class Follower:
    """One log by its name. `look()` gives the matching lines that were written since the last look."""

    def __init__(self, path: str, pattern: Pattern[str], from_end: bool = True) -> None:
        self._path = path
        self._pattern = pattern
        self._file: Optional[IO[bytes]] = None
        self._which: Optional[Tuple[int, int]] = None
        self._rest = b""
        self._from_end = from_end  # only the file that is there at the first look is taken from its end

    def _named(self) -> Optional[Tuple[int, int]]:
        try:
            found = os.stat(self._path)  # through a link, so a link that was pointed elsewhere is another file
        except OSError:
            return None
        return found.st_dev, found.st_ino

    def _read(self) -> List[str]:
        if self._file is None:
            return []
        if os.fstat(self._file.fileno()).st_size < self._file.tell():
            self._file.seek(0)  # cut short and written anew under the same name
            self._rest = b""
        lines = (self._rest + self._file.read()).split(b"\n")
        self._rest = lines.pop()  # a line that is not finished yet waits for the next look
        said = [line.decode("utf-8", errors="replace") for line in lines]
        return [line for line in said if self._pattern.search(line)]

    def look(self) -> List[str]:
        named = self._named()
        found = self._read()
        if named is not None and named != self._which:
            # Another file has the name: a rotation (ours was renamed, and what was still to be read of it was read
            # just above), or the link was pointed at the log of a new start.
            if self._file is not None:
                self._file.close()
            try:
                self._file = open(self._path, "rb")
            except OSError:
                self._file, self._which = None, None
                return found
            self._which = named
            self._rest = b""
            if self._from_end:
                self._file.seek(0, os.SEEK_END)
            found += self._read()
        self._from_end = False
        return found


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="the log, by the name it keeps (for example logs/latest.log)")
    ap.add_argument("--match", required=True, help="a regular expression; lines in which it is found are copied")
    ap.add_argument("--every", type=float, default=0.25, help="seconds between looks")
    args = ap.parse_args(argv)

    stop: List[int] = []
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda got, frame: stop.append(got))  # noted here, acted on in the loop below

    follower = Follower(args.path, re.compile(args.match))
    while True:
        last = bool(stop)
        for line in follower.look():
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
        if last:
            return 0
        time.sleep(args.every)


if __name__ == "__main__":
    raise SystemExit(main())
