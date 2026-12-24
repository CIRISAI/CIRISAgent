"""The release gate compares the iPhone bundle with the tree file by file, not by its version."""

import importlib.util
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("check_ios_bundle_engine", ROOT / "tools/dev/check_ios_bundle_engine.py")
assert _SPEC and _SPEC.loader
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)


def _tree(root: Path) -> Path:
    for name, text in {
        "ciris_engine/constants.py": "V = 1\n",
        "ciris_engine/cli.py": "a desktop's\n",
        "ciris_engine/new.py": "",
        "ciris_adapters/api.py": "x\n",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _bundle(path: Path, **files: str) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("app/ciris_ios/psutil.py", "a shim that is only here")
        z.writestr("app_packages/openai/__init__.py", "a library")
        for name, text in files.items():
            z.writestr("app/" + name.replace("__", "/") + ".py", text)
    return path


def test_the_same_code_passes(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "tree")
    same = {"ciris_engine__constants": "V = 1\n", "ciris_engine__new": "", "ciris_adapters__api": "x\n"}
    assert check.differences(_bundle(tmp_path / "b.zip", **same), tree) == []


def test_a_change_within_one_version_is_named(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "tree")
    old = {"ciris_engine__constants": "V = 0\n", "ciris_engine__gone": "", "ciris_adapters__api": "x\n"}
    assert check.differences(_bundle(tmp_path / "b.zip", **old), tree) == [
        "differs: ciris_engine/constants.py",
        "not in the bundle: ciris_engine/new.py",
        "only in the bundle: ciris_engine/gone.py",
    ]


def test_the_release_gate_asks() -> None:
    gate = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    gate = gate[gate.index("  release-gate:") : gate.index("  publish-wheels:")]
    assert "python3 tools/dev/check_ios_bundle_engine.py" in gate
