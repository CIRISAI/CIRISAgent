"""The accord manifest's A1 hybrid signature, checked once the engine is up (Eric 2026-11-08, via CC)."""

import base64
import hashlib
import json
import shutil

import pytest

from ciris_engine.logic.utils import constants
from ciris_engine.logic.utils.accord_manifest_hybrid import (
    ACCORD_MANIFEST_DOMAIN,
    accord_manifest_signed_bytes,
    accord_manifest_statement,
    verify_accord_manifest_hybrid,
)
from ciris_engine.logic.utils import substrate_signing
from tests.fixtures.composite_engine import CompositeEngine

DOMAIN = "ciris.accord_manifest.v2"


def _engine(*holders: str, identity_type: str = "accord_holder") -> CompositeEngine:
    engine = CompositeEngine("node-key")
    for holder in holders or ("A1", "B1", "C1"):
        engine.hold(holder, identity_type=identity_type)
    return engine


def _seed(
    tmp_path, engine, signer="A1", tamper=False, signed_as=None, domain=ACCORD_MANIFEST_DOMAIN, raw_file=False,
    signing_domain=DOMAIN, alg="ML-DSA-65-Ed25519",
):
    for f in constants.ACCORD_SEED_DIR.iterdir():
        shutil.copy(f, tmp_path / f.name)
    manifest = (tmp_path / "accord_manifest.json").read_bytes()
    msg = manifest if raw_file else accord_manifest_signed_bytes(manifest, signed_as or signer)
    doc = {
        "domain": domain,
        "signer_identity": signer,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "manifest_size": len(manifest),
        "signature_alg": alg,
        "signature": base64.b64encode(engine.sign_as(signed_as or signer, signing_domain, msg)).decode(),
    }
    (tmp_path / "accord_manifest.hybrid.json").write_text(json.dumps(doc))
    if tamper:
        (tmp_path / "accord_manifest.json").write_bytes(manifest + b" ")
    return tmp_path


def test_the_shipped_seed_carries_a_signature_file() -> None:
    """A missing one is a failure, not a fallback (CC 3.1.2)."""
    assert (constants.ACCORD_SEED_DIR / "accord_manifest.hybrid.json").exists()


def test_the_statement_domain_is_the_signing_domain() -> None:
    assert ACCORD_MANIFEST_DOMAIN == DOMAIN == substrate_signing.SigningDomain.ACCORD_MANIFEST.value


def test_a_holders_composite_signature_verifies(tmp_path) -> None:
    engine = _engine()
    assert verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine)) is True
    assert [(d, who) for d, _, who in engine.verify_calls] == [(DOMAIN, "A1")]


def test_the_earlier_two_signature_file_stops_startup(tmp_path) -> None:
    """Eric, 2026-12-04: one composite signature everywhere; the pair is not read."""
    engine = _engine()
    seed = _seed(tmp_path, engine)
    (seed / "accord_manifest.hybrid.json").write_text(
        json.dumps(
            {
                "signer_key_id": "A1",
                "domain": "ciris.accord_manifest.v1",
                "manifest_sha256": "0" * 64,
                "manifest_size": 1,
                "ed25519_sig": base64.b64encode(b"e" * 64).decode(),
                "ml_dsa_65_sig": base64.b64encode(b"p" * 3309).decode(),
            }
        )
    )
    with pytest.raises(RuntimeError, match="earlier two-signature form is not accepted"):
        verify_accord_manifest_hybrid(engine, seed)
    assert engine.verify_calls == []


def test_another_algorithm_name_stops_startup(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="names algorithm"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, alg="Ed25519"))


def test_a_changed_manifest_stops_startup(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, tamper=True))


def test_a_signer_outside_the_pinned_set_stops_startup(tmp_path) -> None:
    engine = _engine("A1", "B9")
    with pytest.raises(RuntimeError, match="not a pinned"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signer="B9"))


def test_a_holder_this_node_does_not_hold_stops_startup(tmp_path) -> None:
    """A node that opened rootless (the genesis import was refused) verifies nothing."""
    engine = CompositeEngine("node-key")
    with pytest.raises(RuntimeError, match="not in the federation directory"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine))


def test_a_holder_signs_a_short_digest_statement_not_the_file(tmp_path) -> None:
    """A hardware key refuses multi-KB inputs (CIRISVerify#113): the statement stays small."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    manifest = (constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes()
    statement = accord_manifest_statement(manifest, "A1")
    assert statement == {
        "domain": ACCORD_MANIFEST_DOMAIN,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "manifest_size": len(manifest),
        "signer_identity": "A1",
    }
    # CC 3.1.2 form: the signed bytes are sha256(JCS(statement)), 32 bytes.
    assert accord_manifest_signed_bytes(manifest, "A1") == hashlib.sha256(jcs_canonicalize(statement)).digest()


def test_a_signature_over_the_raw_file_is_refused(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, raw_file=True))


def test_a_signature_made_under_the_template_domain_is_refused(tmp_path) -> None:
    """A holder's signature for one purpose never verifies as another."""
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signing_domain="ciris.identity_template.v1"))


def test_a_statement_naming_another_holder_is_refused(tmp_path) -> None:
    """signer_identity is inside the signed bytes: a B1 statement can't be passed off as A1's."""
    engine = _engine()
    seed = _seed(tmp_path, engine, signed_as="B1")
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, seed)


def test_a_different_domain_is_refused(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="names domain"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, domain="ciris.locale_manifest.v2"))


def test_a_manifest_of_a_different_size_is_refused_before_hashing(tmp_path) -> None:
    engine = _engine()
    seed = _seed(tmp_path, engine)
    doc = json.loads((seed / "accord_manifest.hybrid.json").read_text())
    doc["manifest_size"] += 1
    (seed / "accord_manifest.hybrid.json").write_text(json.dumps(doc))
    with pytest.raises(RuntimeError, match="signed for"):
        verify_accord_manifest_hybrid(engine, seed)


@pytest.mark.parametrize("holder", ["B1", "C1"])
def test_any_accord_holder_can_sign(tmp_path, holder) -> None:
    """Eric 2026-11-09: "It can be anyone in the humanity accord family"."""
    engine = _engine()
    assert verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signer=holder)) is True


def test_a_record_that_is_not_an_accord_holder_is_refused(tmp_path) -> None:
    engine = _engine(identity_type="wise_authority")
    with pytest.raises(RuntimeError, match="not an accord holder"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine))


def test_the_shipped_signature_file_awaits_the_holders_re_sign() -> None:
    """The file in the tree today is the earlier pair (A1, 2.20.0). Until an accord holder re-signs with the
    composite, startup stops on it; nothing in the product reads or converts the earlier form. This test is the
    marker: when the re-signed file lands it fails, and is replaced by a check of the real signature."""
    engine = _engine()
    shipped = json.loads((constants.ACCORD_SEED_DIR / "accord_manifest.hybrid.json").read_text())
    if "signature" in shipped:
        pytest.fail("the shipped accord manifest signature is the composite now: replace this marker test")
    with pytest.raises(RuntimeError, match="earlier two-signature form is not accepted"):
        verify_accord_manifest_hybrid(engine)
