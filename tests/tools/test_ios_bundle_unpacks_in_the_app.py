"""The iPhone app gets everything out of its bundle (tools/dev/ios_bundle.py).

Read by the app's own rules and not by Python's: in 3.1.4 five empty files were deflated, `ZipExtractor` in
PythonBridge.swift refused the first of them, and CIRIS didn't start on any iPhone. Every other check was green.
"""

import re
import zipfile
from pathlib import Path

import pytest

from tools.dev.ios_bundle import put, refused_by_the_app

ROOT = Path(__file__).resolve().parents[2]


def test_the_bundle_of_this_tree_unpacks_to_the_last_file() -> None:
    assert refused_by_the_app(ROOT / "apps/ios/Resources.zip") == []


def test_an_empty_file_is_put_in_as_it_is(tmp_path: Path) -> None:
    bundle = tmp_path / "Resources.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
        put(z, "app/a.py", b"x = 1\n" * 50)
        put(z, "app_packages/idna/py.typed", b"")
    assert refused_by_the_app(bundle) == []
    with zipfile.ZipFile(bundle, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr("app_packages/jwt/py.typed", b"")  # as the tools did it
    assert refused_by_the_app(bundle) == ["app_packages/jwt/py.typed: empty and deflated"]


def test_what_the_app_does_not_know_is_named(tmp_path: Path) -> None:
    packed = tmp_path / "packed.zip"
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_LZMA) as z:
        z.writestr("a", b"x" * 100)
    assert refused_by_the_app(packed) == ["a: packed in a way the app doesn't know (14)"]
    streamed = tmp_path / "streamed.zip"
    with streamed.open("wb") as raw:
        pipe = type("Pipe", (), {"write": raw.write, "flush": raw.flush})()  # nothing to go back in: sizes come later
        with zipfile.ZipFile(pipe, "w", zipfile.ZIP_DEFLATED) as z:  # type: ignore[call-overload]
            z.writestr("a", b"x" * 100)
            z.writestr("b", b"y")
    found = refused_by_the_app(streamed)
    assert found[0].startswith("a: its size is said after it")
    assert "1 before the end" in found[1]


@pytest.mark.parametrize("needed", [r"guard expectedSize > 0 else \{ return Data\(\) \}"])
def test_the_app_takes_an_empty_deflated_file_too(needed: str) -> None:
    """The next tool that writes one shall not end the start again."""
    swift = (ROOT / "apps/ios/iosApp/PythonBridge.swift").read_text(encoding="utf-8")
    assert re.search(needed, swift[swift.index("func decompress(") :])
