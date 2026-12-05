"""The accord manifest's signature, checked once the persist engine is up.

Eric's decision (2026-11-08, via the CC; widened 2026-11-09): an accord holder (A1, B1 or C1, the HUMANITY_ACCORD
family) signs the accord manifest. Since agent 3.0 (Eric, 2026-12-04: one composite signature everywhere) that is
ONE composite signature (ML-DSA-65-Ed25519, CC 2.6.1.7) under the domain ``ciris.accord_manifest.v2``; the earlier
two-signature form is not read. What is signed, who may sign and the verifier are in
``holder_manifest_signature``, shared with the template manifest.

The check can't run at import: nothing there verifies the composite. It runs as soon as the engine is wired
(``initialize_database``), which is before any decision, and that ordering is what the CC asks for.

There is no fallback: a missing signature, or one in the earlier form, stops startup (CC 3.1.2). The file keeps its
name, ``accord_manifest.hybrid.json``; its shape is ``{"domain", "signer_identity", "manifest_sha256",
"manifest_size", "signature_alg", "signature"}``, with ``signer_identity`` the holder's identity reference.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from ciris_engine.logic.utils.constants import ACCORD_SEED_DIR
from ciris_engine.logic.utils.holder_manifest_signature import (
    ACCORD_MANIFEST_DOMAIN,
    SIGNATURE_ALG,
    manifest_message,
    manifest_statement,
    verify_holder_signature,
)

logger = logging.getLogger(__name__)


def accord_manifest_statement(manifest_bytes: bytes, signer: str) -> Dict[str, Any]:
    return manifest_statement(ACCORD_MANIFEST_DOMAIN, hashlib.sha256(manifest_bytes).hexdigest(), len(manifest_bytes), signer)


def accord_manifest_message(engine: Any, manifest_bytes: bytes, signer: str) -> bytes:
    """The 32-byte message for the accord manifest (``holder_manifest_signature.manifest_message``).

    signer_identity is inside it, so the signature can't be re-attributed to another holder.
    """
    return manifest_message(
        engine, ACCORD_MANIFEST_DOMAIN, hashlib.sha256(manifest_bytes).hexdigest(), len(manifest_bytes), signer
    )


def hybrid_signature_path(seed_dir: Optional[Path] = None) -> Path:
    return (seed_dir or ACCORD_SEED_DIR) / "accord_manifest.hybrid.json"


def verify_accord_manifest_hybrid(engine: Any, seed_dir: Optional[Path] = None) -> bool:
    """Verify the manifest's composite signature strictly; returns True or raises.

    Raises RuntimeError on a missing signature, one in the earlier two-signature form, one that fails, a signer
    that is not a pinned holder reference, or a holder not in force: startup stops.
    """
    sig_path = hybrid_signature_path(seed_dir)
    if not sig_path.exists():
        # No fallback (CC 3.1.2 — a missing signature stops the agent).
        raise RuntimeError(f"[ACCORD] No accord-holder manifest signature at {sig_path}; refusing to run on unverified accord text")
    manifest_bytes = (sig_path.parent / "accord_manifest.json").read_bytes()
    try:
        label = verify_holder_signature(engine, ACCORD_MANIFEST_DOMAIN, manifest_bytes, sig_path)
    except Exception as exc:
        text = str(exc)
        if isinstance(exc, RuntimeError):
            lead = "Manifest signature NOT judged: "
        else:
            lead = "MANIFEST " if text.startswith("SIGNATURE FAILED") else "Manifest signature refused: "
        raise RuntimeError(f"[ACCORD] {lead}{text}. Refusing to run on unverified accord text.") from exc
    logger.info("[ACCORD] Manifest signature verified (%s, %s)", label, SIGNATURE_ALG)
    return True
