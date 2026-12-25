"""The wheel and the registered tree hold the same files, or no installation can pass its own file check."""

import zipfile
from pathlib import Path

from tools.dev import check_wheel_against_tree as check


def _tree(root: Path) -> None:
    for name in ("ciris_engine/__init__.py", "ciris_engine/data/a.json", "ciris_adapters/x/__init__.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("")
    (root / "ciris_adapters/x/tests").mkdir()
    (root / "ciris_adapters/x/tests/test_x.py").write_text("")


def _wheel(folder: Path, names: list, inner: str = "") -> Path:
    path = folder / "ciris_agent-1.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(inner + name, "")
        archive.writestr("ciris_agent-1.0.dist-info/METADATA", "")
        archive.writestr("main.py", "")
        archive.writestr("tools/qa_runner/__init__.py", "")
    return path


def test_the_same_files_pass_in_both_kinds_of_wheel(tmp_path: Path) -> None:
    _tree(tmp_path)
    names = ["ciris_engine/__init__.py", "ciris_engine/data/a.json", "ciris_adapters/x/__init__.py"]
    for inner in ("", "ciris_agent-1.0.data/purelib/"):
        assert check.differences(_wheel(tmp_path, names, inner), tmp_path) == ([], [])


def test_a_shipped_test_and_a_missing_file_are_named(tmp_path: Path) -> None:
    _tree(tmp_path)
    wheel = _wheel(
        tmp_path, ["ciris_engine/__init__.py", "ciris_adapters/x/__init__.py", "ciris_adapters/x/tests/test_x.py"]
    )
    assert check.differences(wheel, tmp_path) == (["ciris_adapters/x/tests/test_x.py"], ["ciris_engine/data/a.json"])
    assert check.main([str(wheel)]) == 1


def test_a_jar_or_a_stub_beside_the_code_is_no_difference(tmp_path: Path) -> None:
    """The desktop app travels in the wheel and is not part of the tree; nothing imports it."""
    _tree(tmp_path)
    names = ["ciris_engine/__init__.py", "ciris_engine/data/a.json", "ciris_adapters/x/__init__.py"]
    assert check.differences(_wheel(tmp_path, names + ["ciris_engine/desktop_app/CIRIS.jar"]), tmp_path) == ([], [])
