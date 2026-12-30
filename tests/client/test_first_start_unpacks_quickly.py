"""The first start of a new installation on Android unpacks one library (3.1.5).

It read an archive of 43 MB into memory, and where that or the storage did not suffice, the screen stayed at "3/8" and
went on waiting without a word (a phone in the field, 2026-12-30). Java copies it now, and a start that can't go on says
why. What is unpacked goes to its place whole, or a start that is ended in the middle would leave half a library that
every later start takes for a finished one.
"""

import ast
import io
import os
import shutil
import sys
import types
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

MOBILE_MAIN = Path(__file__).resolve().parents[2] / "apps/android/src/main/python/mobile_main.py"
STEPS = {
    "setup_pydantic_core",
    "_extract_from_imy",
    "_copy_asset",
    "_find_existing_so",
    "_clear_pydantic_modules",
    "_test_ctypes_load",
    "_say_if_storage_is_full",
}
SO = "_pydantic_core.cpython-310-aarch64-linux-android.so"


class _Stream(io.BytesIO):
    """An open asset. Its bytes may only be taken by Java's channel, which counts how often it is asked."""


class _Channel:
    def __init__(self, stream: _Stream) -> None:
        self.stream = stream

    def close(self) -> None:
        self.stream.close()


class _Out:
    calls = 0

    def __init__(self, path: str) -> None:
        self.file = open(path, "wb")

    def getChannel(self) -> "_Out":
        return self

    def transferFrom(self, source: _Channel, position: int, count: int) -> int:
        _Out.calls += 1
        assert position == self.file.tell()
        return self.file.write(source.stream.read(count))

    def close(self) -> None:
        self.file.close()


def _archive() -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as z:
        z.writestr("ciris_server/_native.abi3.so", os.urandom(20_000_000))
        z.writestr("pydantic_core/__init__.py", "x = 1\n")
        z.writestr(f"pydantic_core/{SO}", b"whole")
    return held.getvalue()


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The steps of mobile_main alone (importing it would begin a start), on a stand-in for the phone."""
    tree = ast.parse(MOBILE_MAIN.read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in STEPS]
    archive = _archive()
    assets = types.SimpleNamespace(open=lambda name: _Stream(archive))
    context = types.SimpleNamespace(getAssets=lambda: assets)
    classes = {
        "android.app.ActivityThread": types.SimpleNamespace(currentApplication=lambda: context),
        "java.nio.channels.Channels": types.SimpleNamespace(newChannel=_Channel),
        "java.io.FileOutputStream": _Out,
    }
    monkeypatch.setitem(sys.modules, "java", types.SimpleNamespace(jclass=classes.__getitem__))

    def load(path: str) -> None:
        if Path(path).read_bytes() != b"whole":
            raise ValueError("expected 4, found 0")  # what Chaquopy's loader says of half a file

    monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace(CDLL=load))
    _Out.calls = 0
    names: Dict[str, Any] = {
        "Path": Path,
        "Any": Any,
        "List": List,
        "Optional": __import__("typing").Optional,
        "os": os,
        "sys": types.SimpleNamespace(modules={}, path=[], meta_path=[]),
        "CHAQUOPY_BASE_PATH": str(tmp_path / "chaquopy"),
        "PYDANTIC_CORE_SO_PATTERN": "_pydantic_core*.so",
        "_detect_architecture": lambda: "arm64-v8a",
        "_configure_import_system": lambda path: None,
        "_print_ctypes_failure_diagnosis": lambda: None,
        "_test_python_import": lambda: True,
        "_print_import_failure_debug": lambda path: None,
    }
    exec(compile(tree, str(MOBILE_MAIN), "exec"), names)
    (tmp_path / "chaquopy").mkdir()
    names["place"] = tmp_path / "chaquopy" / "extract-packages" / "pydantic_core"
    return names


def test_a_new_installation_unpacks_with_a_handful_of_calls(start: Dict[str, Any], tmp_path: Path) -> None:
    assert start["setup_pydantic_core"]()
    assert (start["place"] / SO).read_bytes() == b"whole" and (start["place"] / "__init__.py").exists()
    assert _Out.calls <= 4, "20 MB went through Python in small pieces"
    left = sorted(p.name for p in tmp_path.rglob("*") if p.is_dir() or p.suffix == ".imy")
    assert left == ["chaquopy", "extract-packages", "pydantic_core"], "something is left lying about"


def test_the_next_start_unpacks_nothing(start: Dict[str, Any]) -> None:
    assert start["setup_pydantic_core"]()
    _Out.calls = 0
    assert start["setup_pydantic_core"]() and _Out.calls == 0


def test_half_a_library_of_a_start_that_was_ended_is_made_whole(start: Dict[str, Any]) -> None:
    start["place"].mkdir(parents=True)
    (start["place"] / SO).write_bytes(b"wh")
    assert start["setup_pydantic_core"]()
    assert (start["place"] / SO).read_bytes() == b"whole"


def test_a_start_ended_while_unpacking_leaves_nothing_that_looks_finished(
    start: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Ended(BaseException):
        pass

    def end_it(self: zipfile.ZipFile, path: Any = None, members: Any = None, pwd: Any = None) -> None:
        (Path(path) / "pydantic_core").mkdir()
        (Path(path) / "pydantic_core" / SO).write_bytes(b"wh")
        raise Ended()

    with monkeypatch.context() as patched:
        patched.setattr(zipfile.ZipFile, "extractall", end_it)
        with pytest.raises(Ended):
            start["setup_pydantic_core"]()
    assert not start["place"].exists()
    assert start["setup_pydantic_core"]() and (start["place"] / SO).read_bytes() == b"whole"
    shutil.rmtree(start["place"].parent)


@pytest.mark.parametrize(
    ("free", "error", "said"), [(27, "OSError", True), (27, "DiskSpaceError", False), (500, "OSError", False)]
)
def test_a_start_that_fails_with_no_room_left_says_so(
    start: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    free: int,
    error: str,
    said: bool,
) -> None:
    """In the words the app reads and translates; the engine's own check says it by itself."""
    monkeypatch.setattr(shutil, "disk_usage", lambda path: types.SimpleNamespace(free=free * 1048576))
    start["_say_if_storage_is_full"](type(error, (Exception,), {})("write failed"))
    line = "[FATAL_CODE] disk_space free_mb=27.0 required_mb=250\n"
    assert capsys.readouterr().out == (line if said else "")


def test_not_knowing_how_much_is_free_hides_no_reason(
    start: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It is asked while a failure is being told, which has to go on."""

    def unknown(path: str) -> None:
        raise FileNotFoundError(path)

    monkeypatch.setattr(shutil, "disk_usage", unknown)
    start["_say_if_storage_is_full"](OSError("write failed"))
    assert capsys.readouterr().out == ""
