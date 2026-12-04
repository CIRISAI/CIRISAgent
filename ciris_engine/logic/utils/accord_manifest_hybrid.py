"""The accord manifest's signature, checked once the persist engine is up.

Eric's decision (2026-11-08, via the CC; widened 2026-11-09): an accord holder
(A1, B1 or C1, the HUMANITY_ACCORD family) signs the accord manifest over sha256
of a short JCS statement of the manifest's size and sha256
(``accord_manifest_signed_bytes``). Since agent 3.0 (Eric, 2026-12-04: one
composite signature everywhere) that is ONE composite signature
(ML-DSA-65-Ed25519, CC 2.6.1.7) under the domain ``ciris.accord_manifest.v2``;
the earlier two-signature form is not read.

The check can't run at import: nothing there verifies the composite. It runs as
soon as the engine is wired (``initialize_database``), which is before any
decision, and that ordering is what the CC asks for. The substrate verifies
under the holder's live key record in this node's directory, where persist's
baked genesis bundle puts it at every engine open.

There is no fallback: a missing signature, or one in the earlier form, stops
startup (CC 3.1.2). The file keeps its name, ``accord_manifest.hybrid.json``;
its shape is ``{"domain", "signer_identity", "manifest_sha256",
"manifest_size", "signature_alg", "signature"}``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from ciris_engine.logic.utils.constants import ACCORD_SEED_DIR

logger = logging.getLogger(__name__)

#: Keys allowed to sign the accord manifest: any HUMANITY_ACCORD holder (Eric,
#: 2026-11-09: "It can be anyone in the humanity accord family"). The ids are
#: pinned here AND the directory record must say identity_type "accord_holder"
#: (persist's baked genesis roster), so a stray record named B1 can't pass.
ACCORD_MANIFEST_SIGNERS = ("A1", "B1", "C1")
ACCORD_HOLDER_IDENTITY_TYPE = "accord_holder"

#: What a holder signs is a short typed statement of the manifest's digest, not the
#: file (a hardware key refuses multi-KB inputs, CIRISVerify#113). The form is
#: the CC's own (3.1.2, SkillImportManifest canonical bytes v2): a JCS object with
#: a pinned "domain", lowercase-hex digests (2.6.3), the blob's size (5.3.2.5) and
#: "signer_identity"; the signed bytes are sha256(JCS(object)).
#: The same tag is the statement's "domain" and the signing domain (persist
#: ``Engine.accord_manifest_v2_message`` builds these same 32 bytes).
ACCORD_MANIFEST_DOMAIN = "ciris.accord_manifest.v2"


def accord_manifest_statement(manifest_bytes: bytes, signer: str) -> Dict[str, Any]:
    return {
        "domain": ACCORD_MANIFEST_DOMAIN,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "manifest_size": len(manifest_bytes),
        "signer_identity": signer,
    }


def accord_manifest_signed_bytes(manifest_bytes: bytes, signer: str) -> bytes:
    """The 32 bytes the holder signs: sha256 of the statement's JCS.

    signer_identity is inside them, so the signature can't be re-attributed to
    another holder.
    """
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    return hashlib.sha256(jcs_canonicalize(accord_manifest_statement(manifest_bytes, signer))).digest()


def hybrid_signature_path(seed_dir: Optional[Path] = None) -> Path:
    return (seed_dir or ACCORD_SEED_DIR) / "accord_manifest.hybrid.json"


def _require_accord_holder(engine: Any, signer: str) -> None:
    """Stop unless the directory record this node holds for ``signer`` is an accord holder's.

    The signature itself is verified by the substrate under that record; nothing here reads a key.
    """
    raw = engine.lookup_public_key(signer)
    record = json.loads(raw) if raw else None
    if not isinstance(record, dict):
        raise RuntimeError(f"[ACCORD] {signer} is not in the federation directory")
    if record.get("identity_type") != ACCORD_HOLDER_IDENTITY_TYPE:
        raise RuntimeError(f"[ACCORD] {signer}'s directory record is not an accord holder ({record.get('identity_type')!r})")


def verify_accord_manifest_hybrid(engine: Any, seed_dir: Optional[Path] = None) -> bool:
    """Verify the manifest's composite signature strictly; returns True or raises.

    Raises RuntimeError on a missing signature, one in the earlier two-signature form, one that fails, a signer
    outside the pinned set, or a signer the directory does not hold as an accord holder: startup stops.
    """
    from ciris_engine.logic.utils import substrate_signing

    sig_path = hybrid_signature_path(seed_dir)
    if not sig_path.exists():
        # No fallback (CC 3.1.2 — a missing signature stops the agent).
        raise RuntimeError(f"[ACCORD] No accord-holder manifest signature at {sig_path}; refusing to run on unverified accord text")
    manifest = sig_path.parent / "accord_manifest.json"
    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
        signer = str(doc["signer_identity"])
        signature = str(doc["signature"])
        alg = str(doc["signature_alg"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(
            f"[ACCORD] Unreadable manifest signature ({type(exc).__name__}): it must carry one "
            f"{substrate_signing.COMPOSITE_SIGNATURE_ALG} signature (signer_identity, signature_alg, signature); "
            "the earlier two-signature form is not accepted"
        ) from exc
    if alg != substrate_signing.COMPOSITE_SIGNATURE_ALG:
        raise RuntimeError(f"[ACCORD] Manifest signature names algorithm {alg!r}, not {substrate_signing.COMPOSITE_SIGNATURE_ALG!r}")
    if signer not in ACCORD_MANIFEST_SIGNERS:
        raise RuntimeError(f"[ACCORD] {signer!r} is not a pinned accord manifest signer")
    if doc.get("domain") != ACCORD_MANIFEST_DOMAIN:
        raise RuntimeError(f"[ACCORD] Manifest signature names domain {doc.get('domain')!r}, not {ACCORD_MANIFEST_DOMAIN!r}")
    manifest_bytes = manifest.read_bytes()
    # Size first, then digest (CC 5.3.2.5); the statement is always rebuilt from
    # the shipped bytes, never taken from the signature file.
    if doc.get("manifest_size") != len(manifest_bytes):
        raise RuntimeError(f"[ACCORD] MANIFEST SIGNATURE FAILED ({signer}): manifest is {len(manifest_bytes)} bytes, signed for {doc.get('manifest_size')}")
    if doc.get("manifest_sha256") != hashlib.sha256(manifest_bytes).hexdigest():
        raise RuntimeError(f"[ACCORD] MANIFEST SIGNATURE FAILED ({signer}): manifest sha256 differs from the signed statement")
    _require_accord_holder(engine, signer)
    try:
        signed = accord_manifest_signed_bytes(manifest_bytes, signer)
        substrate_signing.verify_composite(
            engine, substrate_signing.SigningDomain.ACCORD_MANIFEST, signed, signature, signer
        )
    except Exception as exc:
        raise RuntimeError(
            f"[ACCORD] MANIFEST SIGNATURE FAILED ({signer}): {type(exc).__name__}: {exc}. "
            "Refusing to run on unverified accord text."
        ) from exc
    logger.info("[ACCORD] Manifest signature verified (%s, %s)", signer, substrate_signing.COMPOSITE_SIGNATURE_ALG)
    return True
