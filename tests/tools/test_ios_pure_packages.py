"""The iPhone app's packages are the ones we name, checksum and all (tools/dev/ios_pure_packages.py)."""

import base64
import hashlib
import importlib.util
import zipfile
from pathlib import Path
from typing import Dict

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("ios_pure_packages", ROOT / "tools/dev/ios_pure_packages.py")
assert _SPEC and _SPEC.loader
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)

IN = "app_packages/"


def _package(name: str, version: str, files: Dict[str, str]) -> Dict[str, str]:
    info = f"{name}-{version}.dist-info"
    every = {**files, f"{info}/METADATA": f"Name: {name}\nVersion: {version}\n"}
    lines = [
        f"{file},sha256={base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b'=').decode()},1"
        for file, text in every.items()
    ]
    return {**every, f"{info}/RECORD": "\n".join([*lines, f"{info}/RECORD,,", "../../bin/tool,,"])}


def _zip(path: Path, files: Dict[str, str], prefix: str = "") -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(prefix + name, text)
    return path


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    files = {
        **_package("PyJWT", "2.10.1", {"jwt/__init__.py": "old", "jwt/gone.py": "only in the old one"}),
        **_package("pypdf", "6.0.0", {"pypdf/__init__.py": "old"}),
        **_package("jwt_tools", "1.0", {"jwt_tools/__init__.py": "somebody else's"}),
    }
    path = _zip(tmp_path / "Resources.zip", files, IN)
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("app/ciris_engine/constants.py", "ours")
        z.writestr(IN + "jwt/__pycache__/x.pyc", "left by the first build")
    return path


@pytest.fixture
def wheels(tmp_path: Path) -> Path:
    folder = tmp_path / "wheels"
    folder.mkdir()
    _zip(folder / "pyjwt-2.15.1-py3-none-any.whl", _package("pyjwt", "2.15.1", {"jwt/__init__.py": "new"}))
    _zip(folder / "pypdf-6.21.4-py3-none-any.whl", _package("pypdf", "6.21.4", {"pypdf/__init__.py": "new"}))
    return folder


WANTED = {"pyjwt": "2.15.1", "pypdf": "6.21.4"}


def test_an_old_package_and_a_missing_one_are_named(bundle: Path) -> None:
    assert tool.differences(bundle, {**WANTED, "certifi": "2026.11.20"}) == [
        "certifi: none in the bundle, 2026.11.20 in pure_packages.txt",
        "pyjwt: 2.10.1 in the bundle, 2.15.1 in pure_packages.txt",
        "pypdf: 6.0.0 in the bundle, 6.21.4 in pure_packages.txt",
    ]


def test_it_puts_them_in_and_touches_nothing_else(bundle: Path, wheels: Path, tmp_path: Path) -> None:
    tree = tmp_path / "app_packages"  # only PyJWT lies here, too
    for name in ("jwt/__init__.py", "jwt/gone.py", "PyJWT-2.10.1.dist-info/METADATA", "yaml/__init__.py"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text("old", encoding="utf-8")
    tool.write(bundle, tree, sorted(wheels.glob("*.whl")))
    assert tool.differences(bundle, WANTED) == []
    with zipfile.ZipFile(bundle) as z:
        names = z.namelist()
        assert len(names) == len(set(names))
        assert z.read(IN + "jwt/__init__.py") == b"new" and z.read(IN + "jwt_tools/__init__.py") == b"somebody else's"
        assert z.read("app/ciris_engine/constants.py") == b"ours"
        assert not [n for n in names if "2.10.1" in n or "gone.py" in n or "__pycache__" in n or "6.0.0" in n]
    assert sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()) == [
        "jwt/__init__.py",
        "pyjwt-2.15.1.dist-info/METADATA",
        "pyjwt-2.15.1.dist-info/RECORD",
        "yaml/__init__.py",
    ]


def test_a_file_that_was_changed_or_lost_is_named(bundle: Path, wheels: Path, tmp_path: Path) -> None:
    tool.write(bundle, tmp_path / "none", sorted(wheels.glob("*.whl")))
    with zipfile.ZipFile(bundle) as z:
        files = {n: z.read(n).decode() for n in z.namelist()}
    files[IN + "pypdf/__init__.py"] = "something else"
    del files[IN + "jwt/__init__.py"]
    assert tool.differences(_zip(tmp_path / "other.zip", files), WANTED) == [
        "pyjwt: jwt/__init__.py is not the package's own",
        "pypdf: pypdf/__init__.py is not the package's own",
    ]


def test_a_compiled_package_is_refused(bundle: Path, tmp_path: Path) -> None:
    wheel = _zip(tmp_path / "x-1-py3-none-any.whl", _package("x", "1", {"x/_native.so": ""}))
    before = bundle.read_bytes()
    with pytest.raises(ValueError, match="compiled"):
        tool.write(bundle, tmp_path / "none", [wheel])
    assert bundle.read_bytes() == before


@pytest.mark.parametrize("line", ["certifi>=2026", "certifi==2026.11.20", "certifi==1 --hash=md5:aa"])
def test_every_line_has_a_version_and_a_checksum(line: str) -> None:
    with pytest.raises(ValueError):
        tool.pins(line + "\n")


def test_our_list_can_be_read_and_its_issuers_are_current() -> None:
    ours = tool.pins((ROOT / "apps/ios/pure_packages.txt").read_text(encoding="utf-8"))
    assert set(ours) >= {"certifi", "idna", "pyjwt", "pypdf"}
    assert ours["certifi"] >= "2026.10.19"
