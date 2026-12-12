"""The accord manifest's holder signature, checked once the engine is up (Eric 2026-11-08, via CC; composite 2026-12-04)."""

import base64
import hashlib
import json
import shutil

import pytest

from ciris_engine.logic.utils import constants, holder_manifest_signature as hms
from ciris_engine.logic.utils.accord_manifest_hybrid import (
    ACCORD_MANIFEST_DOMAIN,
    accord_manifest_message,
    accord_manifest_statement,
    verify_accord_manifest_hybrid,
)
from tests.fixtures.composite_engine import CompositeEngine, domain_preimage

DOMAIN = "ciris.accord_manifest.v2"
TEMPLATE_DOMAIN = "ciris.identity_template.v1"
A1, B1, C1 = (hms.ACCORD_HOLDERS[label] for label in ("A1", "B1", "C1"))
STRANGER = "urn:ietf:params:oauth:ckt:sha-256:" + "x" * 43


def _engine(*holders: str) -> CompositeEngine:
    engine = CompositeEngine("node-key")
    for holder in holders or (A1, B1, C1):
        engine.seat_holder(holder)
    return engine


def _seed(tmp_path, engine, signer=A1, tamper=False, signed_as=None, domain=DOMAIN, signs="preimage", preimage_domain=DOMAIN, alg="ML-DSA-65-Ed25519"):
    for f in constants.ACCORD_SEED_DIR.iterdir():
        shutil.copy(f, tmp_path / f.name)
    manifest = (tmp_path / "accord_manifest.json").read_bytes()
    message = hms.mirror_message(preimage_domain, hashlib.sha256(manifest).hexdigest(), len(manifest), signed_as or signer)
    signed = {"preimage": domain_preimage(preimage_domain, message), "message": message, "file": manifest}[signs]
    doc = {
        "domain": domain,
        "signer_identity": signer,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "manifest_size": len(manifest),
        "signature_alg": alg,
        "signature": base64.b64encode(engine.sign_bytes_as(signed_as or signer, signed)).decode(),
    }
    (tmp_path / "accord_manifest.hybrid.json").write_text(json.dumps(doc))
    if tamper:
        (tmp_path / "accord_manifest.json").write_bytes(manifest + b" ")
    return tmp_path


# ------------------------------------------------------------------ the construction (Persist's vectors, 2026-12-04)


def test_the_pinned_message_vectors() -> None:
    """signer A1, sha256 "ab"*32, size 10: recomputed independently by the coordinator, byte for byte."""
    accord = hms.mirror_message(DOMAIN, "ab" * 32, 10, A1)
    template = hms.mirror_message(TEMPLATE_DOMAIN, "ab" * 32, 10, A1)
    assert accord.hex() == "a89f6c1af21345035c8a7419dc676a4c534d7a4764f6600fde89a46640ba8b34"
    assert template.hex() == "2aae7078c6e6d88787d57b66826c91c8fda28e878483f5a78a1c6787b9be9fef"


def test_the_preimage_framing() -> None:
    message = hms.mirror_message(DOMAIN, "ab" * 32, 10, A1)
    accord = hms.signing_preimage(DOMAIN, message)
    template = hms.signing_preimage(TEMPLATE_DOMAIN, hms.mirror_message(TEMPLATE_DOMAIN, "ab" * 32, 10, A1))
    assert accord == b"ciris.signing_domain/v1\x00" + (24).to_bytes(4, "little") + DOMAIN.encode() + message
    assert (len(accord), len(template), len(hms.SIGNING_DOMAIN_PREFIX)) == (84, 86, 24)
    assert accord == domain_preimage(DOMAIN, message)
    with pytest.raises(ValueError):
        hms.signing_preimage(DOMAIN, message + b"x")
    with pytest.raises(ValueError):
        hms.signing_preimage("ciris.locale_manifest.v2", message)


def test_the_holders_are_pinned_by_identity_reference() -> None:
    assert set(hms.ACCORD_HOLDERS) == {"A1", "B1", "C1"}
    for ref in hms.ACCORD_HOLDERS.values():
        prefix, _, thumb = ref.rpartition(":")
        assert prefix == "urn:ietf:params:oauth:ckt:sha-256" and len(thumb) == 43
    assert hms.holder_label(A1) == "A1" and hms.holder_label(STRANGER) == STRANGER


def test_the_engine_and_the_mirror_must_agree() -> None:
    engine = _engine()
    assert hms.manifest_message(engine, DOMAIN, "ab" * 32, 10, A1) == hms.mirror_message(DOMAIN, "ab" * 32, 10, A1)
    assert hms.manifest_message(None, DOMAIN, "ab" * 32, 10, A1) == hms.mirror_message(DOMAIN, "ab" * 32, 10, A1)
    engine.accord_manifest_v2_message = lambda sha, size, signer: b"\x00" * 32  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="differ"):
        hms.manifest_message(engine, DOMAIN, "ab" * 32, 10, A1)


def test_the_statement_is_the_four_members() -> None:
    manifest = (constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes()
    assert accord_manifest_statement(manifest, A1) == {
        "domain": ACCORD_MANIFEST_DOMAIN,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "manifest_size": len(manifest),
        "signer_identity": A1,
    }
    assert accord_manifest_message(None, manifest, A1) == hms.mirror_message(
        DOMAIN, hashlib.sha256(manifest).hexdigest(), len(manifest), A1
    )


# ------------------------------------------------------------------------------------------------- the verifier


def test_the_shipped_seed_carries_no_earlier_form_signature() -> None:
    """A missing signature is a failure, not a fallback (CC 3.1.2). What ships is either nothing (the manifest was
    rebuilt and awaits the holder) or the one composite signature naming these exact bytes; never the earlier pair."""
    import hashlib

    path = constants.ACCORD_SEED_DIR / "accord_manifest.hybrid.json"
    manifest = (constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes()
    for retired in (b"signed_at", b"wa-ROOT", b'"signer"'):
        assert retired not in manifest
    if not path.exists():
        with pytest.raises(RuntimeError, match="No accord-holder manifest signature"):
            verify_accord_manifest_hybrid(_engine())
        return
    shipped = json.loads(path.read_text())
    assert "ed25519_sig" not in shipped and "ml_dsa_65_sig" not in shipped
    assert shipped["domain"] == "ciris.accord_manifest.v2" and shipped["signature_alg"] == "ML-DSA-65-Ed25519"
    assert shipped["manifest_sha256"] == hashlib.sha256(manifest).hexdigest() and shipped["manifest_size"] == len(manifest)


def test_a_holders_signature_over_the_preimage_verifies(tmp_path) -> None:
    engine = _engine()
    seed = _seed(tmp_path, engine)
    assert verify_accord_manifest_hybrid(engine, seed) is True
    ((handed, who),) = engine.holder_verify_calls
    assert who == A1 and len(handed) == 84, "the holder verifier is handed the preimage, as the named holder"
    assert engine.verify_calls == [], "not verify_composite_via_directory: it does not check holder standing"


def test_a_signature_over_the_bare_message_is_refused(tmp_path) -> None:
    """The holder verifier applies no domain: a signature over the 32-byte message is not one over the preimage."""
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signs="message"))


def test_a_signature_over_the_raw_file_is_refused(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signs="file"))


def test_a_signature_made_under_the_template_domain_is_refused(tmp_path) -> None:
    """A holder's signature for one purpose never verifies as another."""
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, preimage_domain=TEMPLATE_DOMAIN))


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
    assert engine.holder_verify_calls == []


def test_another_algorithm_name_stops_startup(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="names algorithm"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, alg="Ed25519"))


def test_a_changed_manifest_stops_startup(tmp_path) -> None:
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, tamper=True))


@pytest.mark.parametrize("signer", ["A1", STRANGER])
def test_a_signer_that_is_not_a_pinned_reference_stops_startup(tmp_path, signer) -> None:
    """The label "A1" is not an identity reference; and a holder in force that is not pinned is not enough."""
    engine = _engine(A1, STRANGER).seat_holder("A1")
    with pytest.raises(RuntimeError, match="not a pinned accord holder identity reference"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signer=signer))
    assert engine.holder_verify_calls == []


def test_a_pinned_holder_not_in_force_stops_startup_and_the_roster_says_why(tmp_path) -> None:
    engine = _engine(B1, C1)
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED.*A1 is not among the 2 holders in the roster"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine))


def test_the_roster_is_a_diagnostic_never_a_pass(tmp_path) -> None:
    """In the roster and still refused by the holder verifier: refused. The roster only words the refusal."""
    engine = _engine()
    with pytest.raises(RuntimeError, match="did not accept it \\(A1 is in the roster this node holds\\)"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signs="message"))
    assert hms.roster_diagnosis(object(), A1) is None, "an engine without the call adds nothing"
    engine.roster_held = False
    assert hms.roster_diagnosis(engine, A1) == "this node holds no accord roster"
    engine.accord_roster_json = lambda: "not json"  # type: ignore[method-assign]
    assert "could not be read" in (hms.roster_diagnosis(engine, A1) or "")


def test_an_engine_without_the_roster_call_verifies_as_before(tmp_path, monkeypatch) -> None:
    engine = _engine()
    monkeypatch.setattr(CompositeEngine, "accord_roster_json", None)
    assert verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine)) is True


def test_a_substrate_without_the_holder_verifier_verifies_nothing(tmp_path, monkeypatch) -> None:
    import sys
    from types import SimpleNamespace

    engine = _engine()
    seed = _seed(tmp_path, engine)
    monkeypatch.setattr(CompositeEngine, "verify_accord_holder_signature", None)
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace())
    with pytest.raises(RuntimeError, match="NOT verified"):
        verify_accord_manifest_hybrid(engine, seed)


def test_the_server_modules_holder_verifier_is_used_when_the_engine_has_none(tmp_path, monkeypatch) -> None:
    import sys
    from types import SimpleNamespace

    engine = _engine()
    seed = _seed(tmp_path, engine)
    module_verify = CompositeEngine.verify_accord_holder_signature.__get__(engine)
    monkeypatch.setattr(CompositeEngine, "verify_accord_holder_signature", None)
    monkeypatch.setitem(sys.modules, "ciris_server", SimpleNamespace(verify_accord_holder_signature=module_verify))
    assert verify_accord_manifest_hybrid(engine, seed) is True


def test_a_holder_verifier_that_could_not_judge_stops_startup_as_not_judged(tmp_path) -> None:
    engine = _engine()
    seed = _seed(tmp_path, engine)

    def boom(message: bytes, identity_ref: str, sig: bytes) -> bool:
        raise RuntimeError("root lane unreadable")

    engine.verify_accord_holder_signature = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="NOT judged.*root lane unreadable"):
        verify_accord_manifest_hybrid(engine, seed)


@pytest.mark.parametrize("answer", [None, 1, "true", "A1"])
def test_only_the_literal_true_verifies(tmp_path, answer) -> None:
    engine = _engine()
    seed = _seed(tmp_path, engine)
    engine.verify_accord_holder_signature = lambda message, identity_ref, sig: answer  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="did not accept it"):
        verify_accord_manifest_hybrid(engine, seed)


def test_a_statement_naming_another_holder_is_refused(tmp_path) -> None:
    """signer_identity is inside the signed bytes: a B1 statement can't be passed off as A1's."""
    engine = _engine()
    with pytest.raises(RuntimeError, match="MANIFEST SIGNATURE FAILED"):
        verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signed_as=B1))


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


@pytest.mark.parametrize("holder", [B1, C1])
def test_any_accord_holder_can_sign(tmp_path, holder) -> None:
    """Eric 2026-11-09: "It can be anyone in the humanity accord family"."""
    engine = _engine()
    assert verify_accord_manifest_hybrid(engine, _seed(tmp_path, engine, signer=holder)) is True


def test_the_earlier_two_signature_form_is_refused(tmp_path) -> None:
    """Nothing in the product reads or converts the earlier pair (A1, 2.20.0): a file in that form stops startup."""
    engine = _engine()
    seed = _seed(tmp_path, engine)
    (seed / "accord_manifest.hybrid.json").write_text(
        json.dumps({"signer_key_id": "A1", "domain": "ciris.accord_manifest.v1", "ed25519_sig": "x", "ml_dsa_65_sig": "y"})
    )
    with pytest.raises(RuntimeError, match="earlier two-signature form is not accepted"):
        verify_accord_manifest_hybrid(engine, seed)


def test_a_verifier_that_could_not_judge_is_not_a_refusal_and_never_a_pass(tmp_path, monkeypatch) -> None:
    """persist's RuntimeError is "not judged": the accord check still stops startup, and names it as such;
    the template check reports no_engine, which is not cached (taken from feat/server-0-6's cc93eaf77)."""
    from ciris_engine.logic.context import identity_profile
    from ciris_engine.logic.utils import accord_manifest_hybrid as amh

    def not_judged(self, message, identity_ref, sig):  # noqa: ANN001
        raise RuntimeError("accord_root_lane_unread: not judged")

    monkeypatch.setattr(CompositeEngine, "verify_accord_holder_signature", not_judged)
    engine = CompositeEngine()
    manifest = tmp_path / "accord_manifest.json"
    manifest.write_bytes(b'{"files": {}}')
    body = manifest.read_bytes()
    preimage = hms.signing_preimage(
        hms.ACCORD_MANIFEST_DOMAIN,
        hms.mirror_message(hms.ACCORD_MANIFEST_DOMAIN, __import__("hashlib").sha256(body).hexdigest(), len(body), A1),
    )
    import base64 as _b64
    import json as _json

    sig = _b64.b64encode(engine.sign_bytes_as(A1, preimage)).decode()
    (tmp_path / "accord_manifest.hybrid.json").write_text(
        _json.dumps(hms.signature_document(hms.ACCORD_MANIFEST_DOMAIN, body, A1, sig))
    )
    with pytest.raises(RuntimeError, match="NOT judged"):
        amh.verify_accord_manifest_hybrid(engine, tmp_path)

    from ciris_engine.logic.persistence.models import graph

    monkeypatch.setattr(graph, "get_persist_engine", lambda: engine)
    sig_t = tmp_path / "t.hybrid.json"
    sig_t.write_text(_json.dumps(hms.signature_document(hms.TEMPLATE_MANIFEST_DOMAIN, body, A1, sig)))
    assert identity_profile._verify_manifest_signature(body, sig_t) == identity_profile.REASON_NO_ENGINE


# ------------------------------------------------------------------- the files the signed manifest lists


def _data_copy(tmp_path):
    """A copy of the package's data directory holding exactly the files the real manifest lists."""
    real = constants.ACCORD_SEED_DIR.parent
    listed = json.loads((constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes())["files"]
    data = tmp_path / "data"
    (data / "localized").mkdir(parents=True)
    for name in listed:
        source = real / name if (real / name).is_file() else real / "localized" / name
        shutil.copy(source, data / source.relative_to(real))
    return data, listed


def test_every_file_the_shipped_manifest_lists_is_in_the_tree_and_matches() -> None:
    from ciris_engine.logic.utils.accord_manifest_hybrid import listed_file_problems

    manifest = (constants.ACCORD_SEED_DIR / "accord_manifest.json").read_bytes()
    assert len(json.loads(manifest)["files"]) == 64
    assert listed_file_problems(manifest, constants.ACCORD_SEED_DIR.parent) == []


def test_a_listed_file_that_changed_or_is_missing_stops_startup(tmp_path) -> None:
    """The signature covers the manifest; nothing read its file list at run time, so a text changed with its
    Python pin started verified. Now every listed file is hashed once the signature has verified."""
    engine = _engine()
    (tmp_path / "seed").mkdir()
    seed = _seed(tmp_path / "seed", engine)
    data, listed = _data_copy(tmp_path)
    assert verify_accord_manifest_hybrid(engine, seed, data_dir=data, accord_text="the text") is True

    polyglot, locale = "constitution_ethics_1.3_POLYGLOT.txt", "accord_1.2b_en.txt"
    assert polyglot in listed and locale in listed
    changed = data / "localized" / locale
    original = changed.read_bytes()
    changed.write_bytes(original + b"\nOne more principle.\n")
    with pytest.raises(RuntimeError, match=rf"1 file\(s\) do not match the holder-signed manifest: {locale}: differs"):
        verify_accord_manifest_hybrid(engine, seed, data_dir=data, accord_text="the text")
    changed.write_bytes(original)

    (data / polyglot).unlink()
    with pytest.raises(RuntimeError, match=rf"{polyglot}: listed by the signed manifest and missing"):
        verify_accord_manifest_hybrid(engine, seed, data_dir=data, accord_text="the text")


def test_an_ethics_text_that_loaded_empty_stops_startup(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The import-time loader logs a tampered or missing text and sets ACCORD_TEXT to "": that must not start."""
    engine = _engine()
    seed = _seed(tmp_path, engine)
    for empty in ("", "  \n"):
        with pytest.raises(RuntimeError, match="ethics text loaded EMPTY"):
            verify_accord_manifest_hybrid(engine, seed, accord_text=empty)
    monkeypatch.setattr(constants, "ACCORD_TEXT", "")
    with pytest.raises(RuntimeError, match="ethics text loaded EMPTY"):
        verify_accord_manifest_hybrid(engine, seed)
    monkeypatch.undo()
    assert constants.ACCORD_TEXT.strip() and verify_accord_manifest_hybrid(engine, seed) is True


def test_a_manifest_that_lists_nothing_or_names_a_path_is_refused() -> None:
    from ciris_engine.logic.utils.accord_manifest_hybrid import listed_file_problems

    data = constants.ACCORD_SEED_DIR.parent
    assert listed_file_problems(b'{"version": "1.3", "files": {}}', data) == ["the manifest lists no files"]
    assert listed_file_problems(b"not json", data)[0].startswith("the manifest is not JSON")
    escaped = json.dumps({"files": {"../seed/accord_manifest.json": {"sha256": "0" * 64}}}).encode()
    assert listed_file_problems(escaped, data) == ["../seed/accord_manifest.json: not a file name with a sha256"]
