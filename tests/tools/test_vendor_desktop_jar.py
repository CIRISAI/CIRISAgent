"""tools/dev/vendor_desktop_jar.py: the desktop app comes over whole, without what its system can never load."""

import importlib.util
import io
import zipfile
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
}
JNA = ("darwin-aarch64", "darwin-x86-64", "linux-x86-64", "linux-aarch64", "win32-x86-64", "aix-ppc64", "sunos-sparcv9")


def _jar(more: Dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as jar:
        for name, data in {**APP, **more}.items():
            jar.writestr(name, data)
    return out.getvalue()


def _with_jna() -> bytes:
    return _jar({f"com/sun/jna/{system}/jnidispatch": system.encode() * 40 for system in JNA})


def _names(jar: bytes) -> List[str]:
    return zipfile.ZipFile(io.BytesIO(jar)).namelist()


@pytest.mark.parametrize(
    "name, kept",
    [
        ("CIRIS-macos-arm64-1.8.0.jar", ["darwin-aarch64", "darwin-x86-64"]),
        ("CIRIS-linux-x64-1.8.0.jar", ["linux-x86-64", "linux-aarch64"]),
        ("CIRIS-windows-x64-1.8.0.jar", ["win32-x86-64"]),
    ],
)
def test_a_system_keeps_its_own_libraries_and_everything_that_is_no_library(name: str, kept: List[str]) -> None:
    whole = _with_jna()
    slim = vendor.without_foreign_libraries(name, whole)
    assert _names(slim) == [*APP, *(f"com/sun/jna/{system}/jnidispatch" for system in kept)]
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


def test_each_wheel_is_weighed_where_it_is_built() -> None:
    """3.1.3 was tagged with a Mac wheel of 100.6 MiB, and only the last step of the release said so."""
    yaml = pytest.importorskip("yaml")
    build = yaml.safe_load((ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8"))
    steps = [str(step.get("run", "")) for step in build["jobs"]["build-wheel"]["steps"]]
    made = next(i for i, run in enumerate(steps) if "-m build --wheel" in run)
    assert any("tools/release/pypi_room.py dist/*.whl" in run for run in steps[made:])
