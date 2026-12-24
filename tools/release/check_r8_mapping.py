#!/usr/bin/env python3
"""R8 kept the names the Android app looks up while it runs, and renamed enough of the rest.

A lost name does not fail the build, it breaks the app: native code no longer finds its class, or the client no
longer sees that a refused connection means "the node is not up yet" (it reads the exception's class name).
Google Play in turn wants at least 25% of the app obfuscated. Run it on the mapping of a release build:

    python3 tools/release/check_r8_mapping.py [apps/android/build/outputs/mapping/release/mapping.txt]

The rules themselves, and why each one is there: apps/android/proguard-rules.pro.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[2]
MAPPING = ROOT / "apps" / "android" / "build" / "outputs" / "mapping" / "release" / "mapping.txt"
MIN_RENAMED = 0.25

#: Must be in the app under their own names.
REQUIRED = (
    "com.chaquo.python.Python",
    "com.chaquo.python.PyObject",
    "ai.ciris.verify.CirisVerify",
    "ai.ciris.mobile.shared.calls.media.AomNative",
    "ai.onnxruntime.OnnxTensor",
    "ai.ciris.mobile.shared.Screen$Setup",
    "ai.ciris.mobile.shared.Screen$Startup",
    # Without one of these the client offers no QR scanner.
    "androidx.camera.lifecycle.ProcessCameraProvider",
    "androidx.camera.view.PreviewView",
    "com.google.zxing.qrcode.QRCodeReader",
    # The client compares these exceptions' names (looksUnreachable, isNotSent, classifySendFailure,
    # checkFirstRunStatus).
    "io.ktor.client.network.sockets.ConnectTimeoutException",
    "io.ktor.client.plugins.ClientRequestException",
    "io.ktor.client.plugins.HttpRequestTimeoutException",
    "io.ktor.client.call.NoTransformationFoundException",
)

_CLASS = re.compile(r"^(\S+) -> (\S+):$")


def classes(mapping: str) -> Dict[str, str]:
    """Original class name -> its name in the app."""
    return {m[1]: m[2] for m in map(_CLASS.match, mapping.splitlines()) if m}


def problems(names: Dict[str, str]) -> List[str]:
    found = []
    for name in REQUIRED:
        if name not in names:
            found.append(f"{name} is not in the app")
        elif names[name] != name:
            found.append(f"{name} was renamed to {names[name]}")
    share = renamed_share(names)
    if share < MIN_RENAMED:
        found.append(f"only {share:.0%} of the classes are renamed; Google Play wants {MIN_RENAMED:.0%}")
    return found


def renamed_share(names: Dict[str, str]) -> float:
    return sum(old != new for old, new in names.items()) / len(names) if names else 0.0


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else MAPPING
    if not path.is_file():
        print(f"no mapping file at {path}: was the release built with R8 on?")
        return 1
    names = classes(path.read_text(encoding="utf-8"))
    found = problems(names)
    for line in found:
        print(f"  {line}")
    print(f"[{'FAIL' if found else 'OK'}] {len(names)} classes, {renamed_share(names):.0%} renamed")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
