"""The accord manifest's signature, checked once the persist engine is up.

Eric's decision (2026-11-08, via the CC; widened 2026-11-09): an accord holder (A1, B1 or C1, the HUMANITY_ACCORD
family) signs the accord manifest. Since agent 3.0 (Eric, 2026-12-04: one composite signature everywhere) that is
ONE composite signature (ML-DSA-65-Ed25519, CC 2.6.1.7) under the domain ``ciris.accord_manifest.v2``; the earlier
two-signature form is not read. What is signed, who may sign and the verifier are in
``holder_manifest_signature``, shared with the template manifest.

The check can't run at import: nothing there verifies the composite. It runs as soon as the engine is wired
(``initialize_database``), which is before any decision, and that ordering is what the CC asks for.

There is no fallback: a missing signature, or one in the earlier form, stops startup (CC 3.1.2). So does a
file the signed manifest lists that is missing or changed, and an ethics text that loaded empty. The file keeps its
name, ``accord_manifest.hybrid.json``; its shape is ``{"domain", "signer_identity", "manifest_sha256",
"manifest_size", "signature_alg", "signature"}``, with ``signer_identity`` the holder's identity reference.
"""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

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


def listed_file_problems(manifest_bytes: bytes, data_dir: Path) -> List[str]:
    """What is wrong with the files the SIGNED manifest lists, as found under ``data_dir``. Empty when nothing is.

    The signature covers the manifest's bytes, and the manifest names each canon text by sha256; without this
    walk nothing at run time read that list, so a text changed together with its Python pin started "verified"
    under an untouched signature. A listed file lives in ``data_dir`` (the polyglot texts) or in
    ``data_dir/localized`` (the per-locale texts and the guides); it must be there and its bytes must hash to
    the listed value. The texts are stored without line-ending conversion (.gitattributes), so the bytes on
    disk are the bytes that were signed on every platform.
    """
    try:
        files = json.loads(manifest_bytes).get("files")
    except ValueError as exc:
        return [f"the manifest is not JSON ({exc})"]
    if not isinstance(files, dict) or not files:
        return ["the manifest lists no files"]

    def problems_of(name: str, entry: Any) -> List[str]:
        expected = entry.get("sha256") if isinstance(entry, dict) else None
        if not isinstance(expected, str) or Path(name).name != name:
            return [f"{name}: not a file name with a sha256"]
        found = [p for p in (data_dir / name, data_dir / "localized" / name) if p.is_file()]
        if not found:
            return [f"{name}: listed by the signed manifest and missing"]
        return [
            f"{name}: differs from the signed manifest"
            for path in found
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected.lower()
        ]

    # Eight at a time. Nothing else runs until this is done, and where a virus scanner looks into every file that is
    # opened, one after the other took 6 to 19 seconds of a start (Windows, #1473). The order of the answers is kept.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="accord-files") as readers:
        return [problem for found in readers.map(problems_of, files.keys(), files.values()) for problem in found]


def verify_accord_manifest_hybrid(
    engine: Any, seed_dir: Optional[Path] = None, data_dir: Optional[Path] = None, accord_text: Optional[str] = None
) -> bool:
    """Verify the manifest's composite signature strictly, then the files it lists; returns True or raises.

    Raises RuntimeError on a missing signature, one in the earlier two-signature form, one that fails, a signer
    that is not a pinned holder reference, or a holder not in force; on a listed file that is missing or whose
    bytes differ from the signed manifest (``listed_file_problems``); and on an ethics text that loaded empty
    (the import-time loader logs a tampered or missing text and carries on with ""). Startup stops.

    ``data_dir`` is where the listed files are read (default: the package's ``data`` directory, whatever
    ``seed_dir`` is); ``accord_text`` is the loaded text (default: ``constants.ACCORD_TEXT``).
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
    problems = listed_file_problems(manifest_bytes, data_dir or ACCORD_SEED_DIR.parent)
    if problems:
        shown = "; ".join(problems[:5]) + (f"; and {len(problems) - 5} more" if len(problems) > 5 else "")
        raise RuntimeError(
            f"[ACCORD] {len(problems)} file(s) do not match the holder-signed manifest: {shown}. "
            "Refusing to run on unverified accord text."
        )
    if accord_text is None:
        from ciris_engine.logic.utils import constants

        accord_text = constants.ACCORD_TEXT
    if not accord_text.strip():
        raise RuntimeError(
            "[ACCORD] The ethics text loaded EMPTY (see the [ACCORD] error logged at import). "
            "Refusing to run without the accord text."
        )
    logger.info("[ACCORD] Every file the signed manifest lists matches it")
    return True
