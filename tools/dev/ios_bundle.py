"""apps/ios/Resources.zip as the iPhone app reads it.

The app unpacks it with a few lines of its own (`ZipExtractor` in PythonBridge.swift): from the first local header to the
next, "stored" and "deflated" only. Any other reader of zip files takes more than that. In 3.1.4 and the first bundle of
3.1.5 five empty files were deflated, which it refused, and CIRIS didn't start on any iPhone; `unzip -t` had nothing to say.
"""

from __future__ import annotations

import struct
import zipfile
import zlib
from pathlib import Path
from typing import List, Union

LOCAL_HEADER = b"PK\x03\x04"
SIZES_COME_LATER = 0x08


def put(z: zipfile.ZipFile, entry: Union[str, zipfile.ZipInfo], content: bytes) -> None:
    """Into the bundle, an empty file as it is: deflated it has two bytes, and apps up to 3.1.4 stop at it."""
    z.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED if content else zipfile.ZIP_STORED)


def refused_by_the_app(bundle: Path) -> List[str]:
    """What the app would stop at, read the way it reads. Empty when it gets everything."""
    data = bundle.read_bytes()
    found: List[str] = []
    walked: List[str] = []
    at = 0
    while data[at : at + 4] == LOCAL_HEADER:
        flags, method = struct.unpack_from("<HH", data, at + 6)
        packed, size, name_length, extra_length = struct.unpack_from("<IIHH", data, at + 18)
        start = at + 30 + name_length + extra_length
        name = data[at + 30 : at + 30 + name_length].decode("utf-8")
        walked.append(name)
        if flags & SIZES_COME_LATER:
            found.append(f"{name}: its size is said after it, and the app reads it before")
            break
        content = data[start : start + packed]
        if name.endswith("/"):
            pass
        elif method == zipfile.ZIP_DEFLATED:
            if size == 0:
                found.append(f"{name}: empty and deflated")
            elif len(zlib.decompress(content, -zlib.MAX_WBITS)) != size:
                found.append(f"{name}: not as long as it says")
        elif method != zipfile.ZIP_STORED:
            found.append(f"{name}: packed in a way the app doesn't know ({method})")
        at = start + packed
    with zipfile.ZipFile(bundle) as z:
        missing = len(z.namelist()) - len(walked)
    if missing:
        found.append(f"the app would find {len(walked)} files and stop, {missing} before the end")
    return found
