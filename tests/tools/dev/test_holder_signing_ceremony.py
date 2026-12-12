"""The one-step holder signing ceremony finds its parts without reading a key (tools/dev/holder_signing.py).

Eric, 2026-12-08: the tool should ask for the PIN itself, say what is being signed, and look for the USB key with
the materials. These tests cover the parts that never touch a key: finding a ciris-server that has the signing
verb, finding the holder's seed file BY NAME on a mounted volume, and refusing to guess. The seed files here are
empty files in a temporary directory; nothing opens them.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "dev"))
import holder_signing as hs  # noqa: E402


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _new(tmp_path: Path) -> str:
    usage = "usage: ciris-server accord sign-bytes --key-id <holder>"
    return _script(tmp_path / "new-server", f'echo "{usage}" >&2; exit 1')


def _old(tmp_path: Path) -> str:
    refusal = "RuntimeError: unknown serve arg: accord (usage: ciris-server)"
    return _script(tmp_path / "old-server", f'echo "{refusal}" >&2; exit 1')


def test_a_server_with_the_verb_is_told_from_one_without(tmp_path: Path) -> None:
    assert hs.server_knows_the_verb(_new(tmp_path))
    assert not hs.server_knows_the_verb(_old(tmp_path))
    assert not hs.server_knows_the_verb(str(tmp_path / "not-there"))


def test_the_probe_passes_no_key_argument_and_runs_in_an_empty_home(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    probe = _script(tmp_path / "s", f'echo "$# $CIRIS_HOME $*" > {seen}; echo "accord sign-bytes" >&2; exit 1')
    assert hs.server_knows_the_verb(probe)
    count, home, *args = seen.read_text().split()
    assert count == "2" and args == ["accord", "sign-bytes"]
    assert home != os.environ.get("CIRIS_HOME", "") and "sign-bytes-probe-" in home


def test_an_old_server_on_path_is_passed_over_for_one_that_has_the_verb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    built = home / "CIRISServer-x" / "target" / "debug"
    built.mkdir(parents=True)
    good = _script(built / "ciris-server", 'echo "usage: ciris-server accord sign-bytes" >&2; exit 1')
    old = _old(tmp_path)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr("shutil.which", lambda _name: old)
    monkeypatch.delenv("CIRIS_SERVER_BIN", raising=False)
    found, tried = hs.find_server_bin(None)
    assert found == good and tried == [old]


def test_a_named_server_without_the_verb_is_not_routed_around(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: _new(tmp_path))
    found, tried = hs.find_server_bin(_old(tmp_path))
    assert found is None and tried == [str(tmp_path / "old-server")]


def _stick(root: Path, volume: str, holder: str = "A1") -> Path:
    seed = root / "user" / volume / "GENESIS-2026-11-21" / f"{holder}-mldsa65.seed"
    seed.parent.mkdir(parents=True)
    seed.touch()
    return seed


def test_the_seed_is_found_by_name_on_a_mounted_volume(tmp_path: Path) -> None:
    seed = _stick(tmp_path, "9A6B-DA67")
    _stick(tmp_path, "OTHER", holder="B1")
    assert hs.find_seed_files("A1", roots=[str(tmp_path)]) == [seed]
    assert hs.find_seed_files("C1", roots=[str(tmp_path)]) == []


def test_material_is_settled_without_guessing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _stick(tmp_path, "9A6B-DA67")
    monkeypatch.setattr(hs, "MOUNT_ROOTS", (str(tmp_path),))
    flags, where = hs.resolve_holder_material("A1", None, None)
    assert flags == ["--mldsa-seed", str(seed)] and "mounted volume" in where

    # The mount point itself, as it was typed on 2026-12-08: the one seed under it is used.
    flags, where = hs.resolve_holder_material("A1", str(seed.parents[1]), None)
    assert flags == ["--mldsa-seed", str(seed)] and "found under" in where

    assert hs.resolve_holder_material("A1", None, "/some/usb")[0] == ["--usb", "/some/usb"]

    second = _stick(tmp_path, "COPY")
    with pytest.raises(ValueError, match="2 files named A1-mldsa65.seed"):
        hs.resolve_holder_material("A1", None, None)
    second.unlink()

    # A real stick also holds rehearsal seeds under the same file name; only the genesis one is ever picked.
    for folder in ("REHEARSAL-2026-11-21", "REHEARSAL2-2026-11-21"):
        rehearsal = seed.parents[1] / folder / seed.name
        rehearsal.parent.mkdir()
        rehearsal.touch()
    assert hs.resolve_holder_material("A1", None, None)[0] == ["--mldsa-seed", str(seed)]
    assert hs.resolve_holder_material("A1", str(seed.parents[1]), None)[0] == ["--mldsa-seed", str(seed)]

    with pytest.raises(ValueError, match="not both"):
        hs.resolve_holder_material("A1", str(seed), "/some/usb")
    # A named file is passed through as given: the signer reads it, this tool does not even check it is there.
    named = str(tmp_path / "never-read.seed")
    assert hs.resolve_holder_material("A1", named, None)[0] == ["--mldsa-seed", named]
    with pytest.raises(ValueError, match="Plug in and mount"):
        hs.resolve_holder_material("C1", None, None)
    seed.unlink()
    with pytest.raises(ValueError, match="under other folders were not taken"):
        hs.resolve_holder_material("A1", None, None)


def test_the_summary_says_what_is_signed_and_what_changed(capsys: pytest.CaptureFixture) -> None:
    root = hs.ROOT
    manifest = root / "ciris_engine" / "data" / "seed" / "accord_manifest.json"
    sig = root / "ciris_engine" / "data" / "seed" / "accord_manifest.hybrid.json"
    signer = hs._hms().ACCORD_HOLDERS["A1"]
    digest = hs.explain("ciris.accord_manifest.v2", manifest, sig, "A1", signer)
    text = capsys.readouterr().err
    assert digest in text and signer in text and "WHAT YOU ARE SIGNING" in text
    assert "never sees the PIN, the seed or either key" in text
    assert "Compared with the last" in text


def test_no_terminal_means_no_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_tty(*_a: object, **_k: object) -> None:
        raise OSError("no tty")

    monkeypatch.setattr("builtins.open", no_tty)
    monkeypatch.setattr(sys, "argv", ["tool", "--sign"])
    assert hs.confirm("ab" * 32) is False
    monkeypatch.setattr(sys, "argv", ["tool", "--sign", "--yes"])
    assert hs.confirm("ab" * 32) is True


def test_the_signer_is_never_run_when_the_holder_does_not_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: List[str] = []
    monkeypatch.setattr(hs, "find_server_bin", lambda _g: ("/bin/true", []))
    monkeypatch.setattr(hs, "resolve_holder_material", lambda *_a: (["--mldsa-seed", "/x"], "seed file /x"))
    monkeypatch.setattr(hs, "explain", lambda *_a: "ab" * 32)
    monkeypatch.setattr(hs, "confirm", lambda _d: False)
    monkeypatch.setattr(hs.subprocess, "run", lambda *a, **k: ran.append("run"))
    monkeypatch.setattr(sys, "argv", ["tool", "--sign"])
    assert hs.sign_here("ciris.accord_manifest.v2", tmp_path / "m.json", tmp_path / "s.json", tmp_path / "p.bin") == 1
    assert ran == []


def _confirm_in_a_terminal(typed: bytes) -> tuple:
    """Run ``confirm`` in a child whose controlling terminal is a real pseudo-terminal; (exit code, what it showed)."""
    import pty
    import time

    pid, fd = pty.fork()
    if pid == 0:  # the child: its /dev/tty is the pty
        sys.argv = ["tool", "--sign"]
        os._exit(0 if hs.confirm("938f4e7c" + "0" * 56) else 3)
    time.sleep(1.0)
    os.write(fd, typed)
    shown = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        shown += chunk
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), shown.decode(errors="replace")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_the_holder_is_asked_on_a_real_terminal_and_only_the_digest_confirms() -> None:
    """2026-12-08: opened "r+", a real terminal raised (not seekable) and the tool said there was no terminal."""
    code, shown = _confirm_in_a_terminal(b"938f4e7c\n")
    assert code == 0 and "To sign, type the first 8 characters" in shown and "no terminal" not in shown
    assert _confirm_in_a_terminal(b"\n")[0] == 3
    assert _confirm_in_a_terminal(b"deadbeef\n")[0] == 3
