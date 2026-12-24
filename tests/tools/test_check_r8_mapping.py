"""tools/release/check_r8_mapping.py: a name the app looks up must survive R8, and enough of the rest must not."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_r8_mapping", ROOT / "tools" / "release" / "check_r8_mapping.py")
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

GOOD = {**{n: n for n in check.REQUIRED}, **{f"a.b.C{i}": f"x{i}" for i in range(50)}}


def test_a_good_mapping_passes():
    assert check.problems(GOOD) == []


def test_a_renamed_exception_fails():
    name = "io.ktor.client.network.sockets.ConnectTimeoutException"
    assert check.problems({**GOOD, name: "q1.b"}) == [f"{name} was renamed to q1.b"]


def test_a_removed_native_class_fails():
    names = {k: v for k, v in GOOD.items() if k != "ai.ciris.verify.CirisVerify"}
    assert check.problems(names) == ["ai.ciris.verify.CirisVerify is not in the app"]


def test_too_little_renamed_fails():
    assert "Google Play wants 25%" in check.problems({n: n for n in GOOD})[0]


def test_only_class_lines_are_read():
    text = "# compiler: R8\na.B -> c.d:\n    int x -> a\n    1:2:void run():3:4 -> b\n"
    assert check.classes(text) == {"a.B": "c.d"}
