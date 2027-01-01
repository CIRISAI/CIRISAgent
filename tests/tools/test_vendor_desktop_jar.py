"""tools/dev/vendor_desktop_jar.py: the desktop app comes over whole, without what its system can never load."""

import importlib.util
import io
import runpy
import sys
import types
import zipfile
import zlib
from pathlib import Path
from typing import Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("vendor_desktop_jar", ROOT / "tools" / "dev" / "vendor_desktop_jar.py")
assert _spec and _spec.loader
vendor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vendor)

APP = {
    "META-INF/MANIFEST.MF": b"Main-Class: ai.ciris.desktop.MainKt\n",
    "ai/ciris/desktop/MainKt.class": b"\xca\xfe\xba\xbe" * 200,
    "libskiko-macos-x64.dylib": b"for a Java made for Intel, on either Mac" * 50,
    "com/sun/jna/Native.class": b"the library's own code",
    "com/sun/jna/win32/StdCallLibrary.class": b"code, although its folder is named like a system",
    "org/fusesource/jansi/WindowsSupport.class": b"code as well",
}
JNA = ("darwin-aarch64", "darwin-x86-64", "linux-x86-64", "linux-aarch64", "win32-x86-64", "aix-ppc64", "sunos-sparcv9")
JANSI = ("FreeBSD/x86_64", "Linux/x86_64", "Mac/arm64", "Mac/x86_64", "Windows/x86_64")


def _jar(more: Dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as jar:
        for name, data in {**APP, **more}.items():
            jar.writestr(name, data)
    return out.getvalue()


def _jna(*systems: str) -> List[str]:
    return [f"com/sun/jna/{system}/jnidispatch" for system in systems]


def _jansi(*systems: str) -> List[str]:
    return [f"org/fusesource/jansi/internal/native/{system}/libjansi" for system in systems]


def _with_jna() -> bytes:
    return _jar({name: name.encode() * 40 for name in _jna(*JNA) + _jansi(*JANSI)})


def _names(jar: bytes) -> List[str]:
    return zipfile.ZipFile(io.BytesIO(jar)).namelist()


@pytest.mark.parametrize(
    "name, kept",
    [
        ("CIRIS-macos-arm64-1.8.0.jar", _jna("darwin-aarch64", "darwin-x86-64") + _jansi("Mac/arm64", "Mac/x86_64")),
        ("CIRIS-linux-x64-1.8.0.jar", _jna("linux-x86-64", "linux-aarch64") + _jansi("Linux/x86_64")),
        ("CIRIS-windows-x64-1.8.0.jar", _jna("win32-x86-64") + _jansi("Windows/x86_64")),
    ],
)
def test_a_system_keeps_its_own_libraries_and_everything_that_is_no_library(name: str, kept: List[str]) -> None:
    whole = _with_jna()
    slim = vendor.without_foreign_libraries(name, whole)
    assert _names(slim) == [*APP, *kept]
    before, after = zipfile.ZipFile(io.BytesIO(whole)), zipfile.ZipFile(io.BytesIO(slim))
    assert all(after.read(entry) == before.read(entry) for entry in after.namelist())
    assert len(slim) < len(whole)


def test_a_jar_without_them_is_the_same_bytes() -> None:
    whole = _jar({"com/sun/jna/darwin-aarch64/jnidispatch": b"its own"})
    assert vendor.without_foreign_libraries("CIRIS-macos-arm64-1.8.0.jar", whole) == whole


@pytest.mark.parametrize(
    "name, more, why",
    [
        ("CIRIS-1.8.0.jar", {}, "which system"),
        ("CIRIS-solaris-sparc-1.8.0.jar", {}, "which system"),
        ("CIRIS-macos-arm64-1.8.0.jar", {"META-INF/CIRIS.SF": b"Signature-Version: 1.0"}, "signed"),
    ],
)
def test_what_it_cannot_judge_stops_the_build(name: str, more: Dict[str, bytes], why: str) -> None:
    jar = _jar({**more, "com/sun/jna/aix-ppc64/jnidispatch": b"foreign"})
    with pytest.raises(ValueError, match=why):
        vendor.without_foreign_libraries(name, jar)


def test_from_the_clients_wheel_into_the_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wheels, dest = tmp_path / "wheels", tmp_path / "desktop_app"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "ciris_client-0.8.0-py3-none-macosx_11_0_arm64.whl", "w") as wheel:
        wheel.writestr("ciris_client/_artifacts/CIRIS-macos-arm64-1.8.0.jar", _with_jna())
    assert vendor.main(["vendor", str(wheels), str(dest), "0.8.0"]) == 0
    jar = (dest / "CIRIS-macos-arm64-1.8.0.jar").read_bytes()
    assert not [name for name in _names(jar) if "aix" in name or "win32-" in name]
    assert "left out" in capsys.readouterr().out


def test_the_wheel_is_packed_as_tight_as_zip_can(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """3.1.4's Mac wheel is under PyPI's 100 MiB only with that. `setup()` itself is not called here."""
    import setuptools

    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(setuptools, "setup", lambda **_: None)
    made = {}

    class Wheel:
        def run(self) -> None:
            with zipfile.ZipFile(tmp_path / "a.whl", "w", zipfile.ZIP_DEFLATED) as wheel:
                wheel.write(ROOT / "ciris_engine" / "data" / "localized" / "en.json", "en.json")
            made["size"] = zipfile.ZipFile(tmp_path / "a.whl").getinfo("en.json").compress_size

    wheel_module = types.ModuleType("wheel.bdist_wheel")
    wheel_module.bdist_wheel = Wheel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "wheel.bdist_wheel", wheel_module)
    before = zlib.Z_DEFAULT_COMPRESSION
    command = runpy.run_path(str(ROOT / "setup.py"))["_cmdclass"]["bdist_wheel"]
    command.run(object.__new__(command))
    text = (ROOT / "ciris_engine" / "data" / "localized" / "en.json").read_bytes()
    assert made["size"] <= len(zlib.compress(text, 9)) < len(zlib.compress(text, 6))
    assert zlib.Z_DEFAULT_COMPRESSION == before


def test_each_wheel_is_weighed_where_it_is_built() -> None:
    """3.1.3 was tagged with a Mac wheel of 100.6 MiB, and only the last step of the release said so."""
    yaml = pytest.importorskip("yaml")
    build = yaml.safe_load((ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8"))
    steps = [str(step.get("run", "")) for step in build["jobs"]["build-wheel"]["steps"]]
    made = next(i for i, run in enumerate(steps) if "-m build --wheel" in run)
    assert any("tools/release/pypi_room.py dist/*.whl" in run for run in steps[made:])


@pytest.mark.parametrize(
    "jar,client,same",
    [
        ("CIRIS-linux-x64-1.8.2.jar", "0.8.2", True),
        ("CIRIS-windows-x64-1.5.208.jar", "0.5.208+preview.g7058419", True),
        ("CIRIS-linux-x64-1.8.2.jar", "0.8.3", False),
        ("CIRIS-linux-x64-1.18.2.jar", "0.8.2", False),
        ("CIRIS-linux-x64-1.8.20.jar", "0.8.2", False),
    ],
)
def test_the_app_of_another_client_is_told_apart(jar: str, client: str, same: bool) -> None:
    """The installers' build asks this of the app that ciris-client has put there."""
    assert vendor.is_app_of(jar, client) is same
