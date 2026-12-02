"""The accord manifest's holder signature, checked once the engine is up (Eric 2026-11-08, via CC).

Server 0.6 / persist 62: one composite ML-DSA-65-Ed25519 signature, verified by
``ciris_server.verify_accord_holder_signature(message, identity_ref, composite)``
against the accord holders in force. The fake below follows that contract:
True = verified, False = composite mismatch, PermissionError = not a holder in
force (verdict token first), ValueError = not an identity ref / a lone component
signature, RuntimeError = NOT judged.
"""

import base64
import hashlib
import json
import shutil
import sys
import types

import pytest

from ciris_engine.logic.utils import constants
from ciris_engine.logic.utils.accord_manifest_hybrid import (
    ACCORD_MANIFEST_DOMAIN,
    COMPOSITE_ALG,
    accord_manifest_signed_bytes,
    accord_manifest_statement,
    holder_signature_document,
    verify_accord_manifest_hybrid,
)

A1_REF = "urn:ciris:ckt:accord-holder-a1"
B1_REF = "urn:ciris:ckt:accord-holder-b1"
HOLDERS = {A1_REF, B1_REF}
COMPOSITE_LEN = 3373


def _composite(message: bytes, ref: str) -> bytes:
    """A stand-in composite: deterministic in (message, ref), the real length."""
    seed = hashlib.sha256(ref.encode() + message).digest()
    return (seed * (COMPOSITE_LEN // 32 + 1))[:COMPOSITE_LEN]


class _Server(types.ModuleType):
    def __init__(self, *, judged: bool = True, revoked: frozenset = frozenset()) -> None:
        super().__init__("ciris_server")
        self.judged, self.revoked, self.calls = judged, revoked, []

    def verify_accord_holder_signature(self, message: bytes, identity_ref: str, composite_sig: bytes) -> bool:
        self.calls.append((message, identity_ref, len(composite_sig)))
        if not self.judged:
            raise RuntimeError("root lane unread: NOT judged")
        if not identity_ref.startswith("urn:"):
            raise ValueError("not an identity ref")
        if len(composite_sig) != COMPOSITE_LEN:
            raise ValueError("VERIFY_COMPONENT_SIGNATURE: a lone component signature")
        if identity_ref in self.revoked:
            raise PermissionError(f"verify_signer_revoked: {identity_ref}")
        if identity_ref not in HOLDERS:
            raise PermissionError(f"accord_signer_not_holder: {identity_ref}")
        return composite_sig == _composite(message, identity_ref)


@pytest.fixture
def server(monkeypatch):
    # Load the verify library (found through the real ciris_server) before the fake replaces it.
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    jcs_canonicalize({})
    srv = _Server()
    monkeypatch.setitem(sys.modules, "ciris_server", srv)
    return srv


def _seed(tmp_path, ref=A1_REF, *, tamper=False, signed_as=None, domain=ACCORD_MANIFEST_DOMAIN, raw_file=False, sig=None):
    for f in constants.ACCORD_SEED_DIR.iterdir():
        shutil.copy(f, tmp_path / f.name)
    manifest = (tmp_path / "accord_manifest.json").read_bytes()
    msg = manifest if raw_file else accord_manifest_signed_bytes(manifest, signed_as or ref)
    composite = sig if sig is not None else _composite(msg, signed_as or ref)
    doc = holder_signature_document(domain, manifest, ref, base64.b64encode(composite).decode())
    (tmp_path / "accord_manifest.hybrid.json").write_text(json.dumps(doc))
    if tamper:
        (tmp_path / "accord_manifest.json").write_bytes(manifest + b" ")
    return tmp_path


@pytest.mark.xfail(
    strict=True,
    reason="awaiting an accord holder's composite re-sign of the shipped manifest (server 0.6 refuses the two-field form)",
)
def test_the_shipped_seed_carries_a_composite_holder_signature() -> None:
    """A missing or old-form signature is a failure, not a fallback (CC 3.1.2). Strict: re-signing flips this."""
    doc = json.loads((constants.ACCORD_SEED_DIR / "accord_manifest.hybrid.json").read_text())
    assert doc.get("alg") == COMPOSITE_ALG and doc.get("signer_identity_ref") and doc.get("composite_signature_base64")


def test_a_holder_composite_signature_verifies(tmp_path, server) -> None:
    assert verify_accord_manifest_hybrid(None, _seed(tmp_path)) is True
    message, ref, n = server.calls[-1]
    assert ref == A1_REF and n == COMPOSITE_LEN and len(message) == 32


@pytest.mark.parametrize("ref", [A1_REF, B1_REF])
def test_any_accord_holder_in_force_can_sign(tmp_path, server, ref) -> None:
    """Eric 2026-11-09: "It can be anyone in the humanity accord family"."""
    assert verify_accord_manifest_hybrid(None, _seed(tmp_path, ref)) is True


def test_the_retired_two_field_form_stops_startup(tmp_path, server) -> None:
    seed = _seed(tmp_path)
    manifest = (seed / "accord_manifest.json").read_bytes()
    (seed / "accord_manifest.hybrid.json").write_text(
        json.dumps(
            {
                "signer_key_id": "A1",
                "domain": ACCORD_MANIFEST_DOMAIN,
                "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
                "manifest_size": len(manifest),
                "ed25519_sig": "ZWQ=",
                "ml_dsa_65_sig": "cHFj",
            }
        )
    )
    with pytest.raises(RuntimeError, match="two-field hybrid form is retired"):
        verify_accord_manifest_hybrid(None, seed)
    assert server.calls == [], "refused before the verifier is asked"


def test_a_changed_manifest_stops_startup(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="HOLDER MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, tamper=True))


def test_a_signer_that_is_not_a_holder_in_force_stops_startup(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="accord_signer_not_holder"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, "urn:ciris:ckt:someone-else"))


def test_a_revoked_holder_stops_startup(tmp_path, server) -> None:
    server.revoked = frozenset({A1_REF})
    with pytest.raises(RuntimeError, match="verify_signer_revoked"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path))


def test_a_bare_key_id_is_not_a_holder_name(tmp_path, server) -> None:
    """"A1" names nothing on 0.6: the holder is its identity_ref."""
    with pytest.raises(RuntimeError, match="not an identity ref"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, "A1"))


def test_a_lone_component_signature_stops_startup(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="VERIFY_COMPONENT_SIGNATURE"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, sig=b"\x01" * 64))


def test_a_verifier_that_could_not_judge_stops_startup(tmp_path, server) -> None:
    """NOT judged is never verified."""
    server.judged = False
    with pytest.raises(RuntimeError, match="could NOT be judged"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path))


def test_a_composite_mismatch_stops_startup(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="does not verify"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, sig=b"\x02" * COMPOSITE_LEN))


def test_the_holder_signs_a_short_digest_statement_not_the_file() -> None:
    """The YubiKey's EdDSA refuses multi-KB inputs (CIRISVerify#113): the statement stays small."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    manifest = (constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes()
    statement = accord_manifest_statement(manifest, A1_REF)
    assert statement == {
        "domain": ACCORD_MANIFEST_DOMAIN,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "manifest_size": len(manifest),
        "signer_identity": A1_REF,
    }
    assert accord_manifest_signed_bytes(manifest, A1_REF) == hashlib.sha256(jcs_canonicalize(statement)).digest()


def test_a_signature_over_the_raw_file_is_refused(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="does not verify"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, raw_file=True))


def test_a_statement_naming_another_holder_is_refused(tmp_path, server) -> None:
    """signer_identity is inside the signed bytes: B1's statement can't be passed off as A1's."""
    with pytest.raises(RuntimeError, match="does not verify"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, A1_REF, signed_as=B1_REF))


def test_a_different_domain_is_refused(tmp_path, server) -> None:
    with pytest.raises(RuntimeError, match="names domain"):
        verify_accord_manifest_hybrid(None, _seed(tmp_path, domain="ciris.locale_manifest.v2"))


def test_a_manifest_of_a_different_size_is_refused_before_hashing(tmp_path, server) -> None:
    seed = _seed(tmp_path)
    doc = json.loads((seed / "accord_manifest.hybrid.json").read_text())
    doc["manifest_size"] += 1
    (seed / "accord_manifest.hybrid.json").write_text(json.dumps(doc))
    with pytest.raises(RuntimeError, match="signed for"):
        verify_accord_manifest_hybrid(None, seed)


def test_no_signature_file_stops_startup(tmp_path, server) -> None:
    seed = _seed(tmp_path)
    (seed / "accord_manifest.hybrid.json").unlink()
    with pytest.raises(RuntimeError, match="No holder signature"):
        verify_accord_manifest_hybrid(None, seed)
