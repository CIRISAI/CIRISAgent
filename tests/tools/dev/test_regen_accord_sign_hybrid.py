"""regen_accord_manifest.py --sign-hybrid: an accord holder signs on this machine through ciris-server (one composite).

The keys never reach Python, so these tests drive the wrapper with a fake
signer binary. What they hold: only the frozen manifest's own bytes, signed as
A1, get attached; the agent's startup check must accept them; and every failure
puts the previous manifest back, so the tree never fails to boot.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FROZEN = b'{"files":{},"signed_at":"2026-11-09T00:00:00Z"}\n'
OLD = b'{"files":{},"old":true}\n'
COMPOSITE = base64.b64encode(b"c" * 3373).decode()
REF = "urn:ciris:ckt:accord-holder-a1"


@pytest.fixture
def tool(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("regen_accord_manifest", ROOT / "tools/dev/regen_accord_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    manifest = tmp_path / "accord_manifest.json"
    manifest.write_bytes(OLD)
    monkeypatch.setattr(mod, "MANIFEST", manifest)
    monkeypatch.setattr(mod, "HYBRID", manifest.with_name("accord_manifest.hybrid.json"))
    monkeypatch.setattr(mod, "build", lambda: FROZEN)
    monkeypatch.setattr(mod, "verify_in_scratch_home", lambda: 0)
    return mod


def _signer(
    tmp_path: Path, *, exit_code: int = 0, key_id: str = "", digest_of_input: bool = True, ref: str = "", two_halves: bool = False
) -> Path:
    script = tmp_path / "fake-ciris-server"
    script.write_text(
        f"""#!{sys.executable}
import hashlib, json, sys
args = sys.argv[1:]
assert args[:3] == ["accord", "sign-bytes", "--key-id"] and args[3] in ("A1", "B1", "C1"), args
data = open(args[args.index("--in") + 1], "rb").read()
digest = hashlib.sha256(data).hexdigest() if {digest_of_input!r} else "0" * 64
if {exit_code}:
    sys.exit({exit_code})
ref = {ref!r} or args[args.index("--identity-ref") + 1]
if {two_halves!r}:
    print(json.dumps({{"key_id": args[3], "sha256": digest, "ed25519_signature_base64": "ZQ==", "mldsa65_signature_base64": "cA=="}}))
else:
    print(json.dumps({{"key_id": {key_id!r} or args[3], "identity_ref": ref, "alg": "ML-DSA-65-Ed25519", "sha256": digest,
                       "composite_signature_base64": {COMPOSITE!r}, "composite_public_key_base64": "aw=="}}))
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _run(tool, monkeypatch, signer: Path, tmp_path: Path, *extra: str) -> int:
    ref = [] if "--no-ref" in extra else ["--identity-ref", REF]
    extra = tuple(e for e in extra if e != "--no-ref")
    monkeypatch.setattr(sys, "argv", ["x", "--sign-hybrid", "--server-bin", str(signer), "--usb", str(tmp_path), *ref, *extra])
    return tool.main()


def test_signed_frozen_bytes_are_attached(tool, monkeypatch, tmp_path):
    assert _run(tool, monkeypatch, _signer(tmp_path), tmp_path) == 0
    assert tool.MANIFEST.read_bytes() == FROZEN
    doc = json.loads(tool.HYBRID.read_text())
    assert doc == {
        "alg": "ML-DSA-65-Ed25519",
        "signer_identity_ref": REF,
        "domain": "ciris.accord_manifest.v1",
        "manifest_sha256": hashlib.sha256(FROZEN).hexdigest(),
        "manifest_size": len(FROZEN),
        "composite_signature_base64": COMPOSITE,
    }


@pytest.mark.parametrize(
    "kwargs",
    [{"exit_code": 3}, {"key_id": "B1"}, {"digest_of_input": False}, {"ref": "urn:ciris:ckt:other"}, {"two_halves": True}],
    ids=["signer-fails", "wrong-signer", "other-bytes", "other-identity-ref", "old-two-halves-output"],
)
def test_a_refused_signature_restores_the_previous_manifest(tool, monkeypatch, tmp_path, kwargs):
    assert _run(tool, monkeypatch, _signer(tmp_path, **kwargs), tmp_path) == 1
    assert tool.MANIFEST.read_bytes() == OLD
    assert not tool.HYBRID.exists()


def test_startup_check_refusal_restores_and_removes_the_signature(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "verify_in_scratch_home", lambda: 1)
    assert _run(tool, monkeypatch, _signer(tmp_path), tmp_path) == 1
    assert tool.MANIFEST.read_bytes() == OLD
    assert not tool.HYBRID.exists()


def test_a_previous_hybrid_signature_comes_back_on_failure(tool, monkeypatch, tmp_path):
    tool.HYBRID.write_text('{"prior": true}\n')
    assert _run(tool, monkeypatch, _signer(tmp_path, exit_code=1), tmp_path) == 1
    assert tool.HYBRID.read_text() == '{"prior": true}\n'


def test_the_signer_is_handed_32_bytes_not_the_manifest(tool, monkeypatch, tmp_path):
    """The token's EdDSA refuses multi-KB inputs: the holder signs sha256(JCS(statement)) (CC 3.1.2 form)."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    seen = tmp_path / "seen"
    signer = _signer(tmp_path)
    signer.write_text(signer.read_text().replace(
        'data = open(args[args.index("--in") + 1], "rb").read()',
        f'data = open(args[args.index("--in") + 1], "rb").read(); open({str(seen)!r}, "wb").write(data)'))
    assert _run(tool, monkeypatch, signer, tmp_path) == 0
    statement = {
        "domain": "ciris.accord_manifest.v1",
        "manifest_sha256": hashlib.sha256(FROZEN).hexdigest(),
        "manifest_size": len(FROZEN),
        "signer_identity": REF,
    }
    assert seen.read_bytes() == hashlib.sha256(jcs_canonicalize(statement)).digest()


def test_missing_arguments_change_nothing(tool, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["x", "--sign-hybrid"])
    assert tool.main() == 1
    assert tool.MANIFEST.read_bytes() == OLD


def test_another_holder_can_sign_with_key_id(tool, monkeypatch, tmp_path):
    assert _run(tool, monkeypatch, _signer(tmp_path), tmp_path, "--key-id", "B1") == 0
    assert json.loads(tool.HYBRID.read_text())["signer_identity_ref"] == REF


def test_a_non_holder_key_id_is_refused_before_the_token(tool, monkeypatch, tmp_path):
    assert _run(tool, monkeypatch, _signer(tmp_path), tmp_path, "--key-id", "wa-ROOT-00") == 1
    assert tool.MANIFEST.read_bytes() == OLD


def test_no_identity_ref_changes_nothing(tool, monkeypatch, tmp_path):
    """"A1" names nothing on server 0.6: the statement must carry the holder's identity_ref."""
    assert _run(tool, monkeypatch, _signer(tmp_path), tmp_path, "--no-ref") == 1
    assert tool.MANIFEST.read_bytes() == OLD


def test_the_genesis_seed_file_is_passed_in_place_of_usb(tool, monkeypatch, tmp_path):
    """The 11-21 genesis A1 keeps a plain ML-DSA-65 seed on the stick; the YubiKey still holds Ed25519."""
    seen = tmp_path / "argv"
    signer = _signer(tmp_path)
    signer.write_text(signer.read_text().replace("args = sys.argv[1:]", f"args = sys.argv[1:]; open({str(seen)!r}, 'w').write(' '.join(args))"))
    seed = tmp_path / "A1-mldsa65.seed"
    monkeypatch.setattr(sys, "argv", ["x", "--sign-hybrid", "--server-bin", str(signer), "--mldsa-seed", str(seed), "--identity-ref", REF])
    assert tool.main() == 0
    argv = seen.read_text()
    assert f"--mldsa-seed {seed}" in argv and "--usb" not in argv and f"--identity-ref {REF}" in argv
