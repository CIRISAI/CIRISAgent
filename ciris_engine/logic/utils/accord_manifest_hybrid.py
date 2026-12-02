"""The accord manifest's holder signature, checked once the persist engine is up.

Eric's decision (2026-11-08, via the CC; widened 2026-11-09): an accord holder
(the HUMANITY_ACCORD family) signs the accord manifest, over sha256 of a short
JCS statement of the manifest's size and sha256 (``accord_manifest_signed_bytes``).

Server 0.6 / persist 62 (agent 3.0): the signature is ONE composite
ML-DSA-65-Ed25519 signature ("Composite signatures only. There are no
standalone component signers." -- persist's composite_verify). The earlier
two-field bound hybrid is refused. The holder is named by its identity_ref
(a ckt URN): "A1" names nothing on 0.6, and ``lookup_public_key`` never
returns an accord holder by design. ``ciris_server.verify_accord_holder_signature``
verifies against the holders in force for this node, anchored at the baked
genesis, so it answers while the node's root is still HELD.

The check can't run at import. It runs as soon as the engine is wired
(``initialize_database``), which is before any decision, and that ordering is
what the CC asks for.

There is no fallback: a missing, malformed or refused signature stops startup
(CC 3.1.2), and so does a verifier that could not judge ("NOT judged" is never
"verified").
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ciris_engine.logic.utils.constants import ACCORD_SEED_DIR

logger = logging.getLogger(__name__)

#: The key ids an accord holder's USB/YubiKey is addressed by when SIGNING
#: (``ciris-server accord sign-bytes --key-id``). Not a verification pin: on 0.6
#: the verifier decides who is a holder in force, by identity_ref.
ACCORD_MANIFEST_SIGNERS = ("A1", "B1", "C1")

#: The one algorithm accepted (persist 62 composite_verify).
COMPOSITE_ALG = "ML-DSA-65-Ed25519"

#: What a holder signs is a short typed statement of the manifest's digest, not the
#: file (CC 3.1.2, SkillImportManifest canonical bytes v2 form): a JCS object with
#: a pinned "domain", lowercase-hex digests (2.6.3), the blob's size (5.3.2.5) and
#: "signer_identity" (the holder's identity_ref); the signed bytes are sha256(JCS(object)).
ACCORD_MANIFEST_DOMAIN = "ciris.accord_manifest.v1"


class HolderSignatureRefused(ValueError):
    """The signature document or signature was refused: a verdict, not an outage."""


def holder_statement(domain: str, manifest_bytes: bytes, signer_identity: str) -> Dict[str, Any]:
    return {
        "domain": domain,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "manifest_size": len(manifest_bytes),
        "signer_identity": signer_identity,
    }


def holder_signed_bytes(domain: str, manifest_bytes: bytes, signer_identity: str) -> bytes:
    """The 32 bytes the holder signs: sha256 of the statement's JCS (signer_identity inside, so no re-attribution)."""
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    return hashlib.sha256(jcs_canonicalize(holder_statement(domain, manifest_bytes, signer_identity))).digest()


def holder_signature_document(
    domain: str, manifest_bytes: bytes, identity_ref: str, composite_signature_base64: str
) -> Dict[str, Any]:
    """The signature file the agent ships beside a manifest."""
    statement = holder_statement(domain, manifest_bytes, identity_ref)
    return {
        "alg": COMPOSITE_ALG,
        "signer_identity_ref": identity_ref,
        "domain": domain,
        "manifest_sha256": statement["manifest_sha256"],
        "manifest_size": statement["manifest_size"],
        "composite_signature_base64": composite_signature_base64,
    }


def verify_holder_signature(manifest_bytes: bytes, doc: Mapping[str, Any], domain: str) -> str:
    """Verify an accord holder's composite signature over a manifest; returns the signer's identity_ref.

    Raises HolderSignatureRefused (or PermissionError from the verifier: not a
    holder in force, revoked, uncovered) when it is refused, and RuntimeError
    when the verifier could not judge. Never returns on anything but a verified
    signature.
    """
    try:
        identity_ref = str(doc["signer_identity_ref"])
        sig_b64 = str(doc["composite_signature_base64"])
        alg = doc["alg"]
    except (KeyError, TypeError) as exc:
        raise HolderSignatureRefused(
            f"not a composite holder signature (missing {exc}); the two-field hybrid form is retired"
        ) from exc
    if alg != COMPOSITE_ALG:
        raise HolderSignatureRefused(f"alg {alg!r} is not {COMPOSITE_ALG}")
    if doc.get("domain") != domain:
        raise HolderSignatureRefused(f"names domain {doc.get('domain')!r}, not {domain!r}")
    # Size first, then digest (CC 5.3.2.5); the statement is always rebuilt from
    # the shipped bytes, never taken from the signature file.
    if doc.get("manifest_size") != len(manifest_bytes):
        raise HolderSignatureRefused(f"manifest is {len(manifest_bytes)} bytes, signed for {doc.get('manifest_size')}")
    if doc.get("manifest_sha256") != hashlib.sha256(manifest_bytes).hexdigest():
        raise HolderSignatureRefused("manifest sha256 differs from the signed statement")
    try:
        composite = base64.b64decode(sig_b64, validate=True)
    except ValueError as exc:
        raise HolderSignatureRefused("composite signature is not base64") from exc

    import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

    message = holder_signed_bytes(domain, manifest_bytes, identity_ref)
    try:
        ok = ciris_server.verify_accord_holder_signature(message, identity_ref, composite)
    except ValueError as exc:  # not an identity ref, or a lone component signature
        raise HolderSignatureRefused(str(exc)) from exc
    if ok is not True:
        raise HolderSignatureRefused(f"composite signature does not verify under {identity_ref}")
    return identity_ref


def hybrid_signature_path(seed_dir: Optional[Path] = None) -> Path:
    return (seed_dir or ACCORD_SEED_DIR) / "accord_manifest.hybrid.json"


def accord_manifest_statement(manifest_bytes: bytes, signer: str) -> Dict[str, Any]:
    return holder_statement(ACCORD_MANIFEST_DOMAIN, manifest_bytes, signer)


def accord_manifest_signed_bytes(manifest_bytes: bytes, signer: str) -> bytes:
    """The 32 bytes the holder signs for the accord manifest (signer = the holder's identity_ref)."""
    return holder_signed_bytes(ACCORD_MANIFEST_DOMAIN, manifest_bytes, signer)


def verify_accord_manifest_hybrid(engine: Any = None, seed_dir: Optional[Path] = None) -> bool:
    """Verify the accord manifest's holder signature strictly; returns True or raises RuntimeError.

    ``engine`` is unused on 0.6 (the verifier is the node's); it stays so the
    caller keeps running this once the engine is wired, before any decision.
    """
    sig_path = hybrid_signature_path(seed_dir)
    if not sig_path.exists():
        raise RuntimeError(f"[ACCORD] No holder signature at {sig_path}; refusing to run on unverified accord text")
    manifest = sig_path.parent / "accord_manifest.json"
    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
        manifest_bytes = manifest.read_bytes()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"[ACCORD] Unreadable accord manifest or signature: {type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise RuntimeError("[ACCORD] Unreadable holder signature: not an object")
    try:
        signer = verify_holder_signature(manifest_bytes, doc, ACCORD_MANIFEST_DOMAIN)
    except RuntimeError as exc:
        raise RuntimeError(
            f"[ACCORD] The accord holder signature could NOT be judged ({exc}). Refusing to run on unverified accord text."
        ) from exc
    except Exception as exc:  # noqa: BLE001 — every refusal stops startup
        raise RuntimeError(
            f"[ACCORD] HOLDER MANIFEST SIGNATURE FAILED: {type(exc).__name__}: {exc}. "
            "Refusing to run on unverified accord text."
        ) from exc
    logger.info("[ACCORD] Manifest holder signature verified (%s, %s)", signer, COMPOSITE_ALG)
    return True
