"""An accord holder's signature over a shipped manifest: who may sign, what is signed, and the one verifier.

Two manifests ship holder-signed: the accord manifest (domain ``ciris.accord_manifest.v2``) and the template
manifest (``ciris.identity_template.v1``). Both use one construction (Persist, 2026-12-04), built here and nowhere
else:

- **message** (32 bytes) = SHA-256 of JCS(``{"domain", "manifest_sha256", "manifest_size", "signer_identity"}``):
  the manifest's lowercase-hex sha256, its size, and the holder's identity reference. The persist Engine builds
  the same bytes (``accord_manifest_v2_message`` / ``identity_template_v1_message``); when it does, the two must
  agree or nothing is verified.
- **preimage** (what the hardware tool signs) = ``b"ciris.signing_domain/v1\\0"`` + u32le(len(tag)) + tag +
  message: 84 bytes for the accord tag, 86 for the template tag.
- **verification** is persist's holder verifier, ``verify_accord_holder_signature(message, identity_ref, sig)``:
  the signer is an accord holder in force (by the root lane), then one composite over the bytes EXACTLY as passed,
  with no domain applied. So it is handed the PREIMAGE. ``verify_composite_via_directory`` is not used here: it
  does not check holder standing.

A holder is named by identity reference (the key thumbprint URN), never by the label "A1": persist refuses a label
(``verify_not_identity_ref``).
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

#: The HUMANITY_ACCORD holders: display label -> identity reference. From the baked genesis bundle (CIRISConstitution
#: genesis/humanity-accord-v1/package/terms.json). The label is for people; only the reference is ever verified.
ACCORD_HOLDERS = {
    "A1": "urn:ietf:params:oauth:ckt:sha-256:mkABfy3E4WaNxm51g02c43ZODhR3EAxaPxpnZGSpMt0",
    "B1": "urn:ietf:params:oauth:ckt:sha-256:t22YNA-ICKYKWyyYJ8clnnufqynYg1KFoW0IVsTruAo",
    "C1": "urn:ietf:params:oauth:ckt:sha-256:lu4E9zfCraWxZAUp6akry3PzMJjGSAX9xvv-iktfqjk",
}
ACCORD_HOLDER_IDENTITY_REFS = frozenset(ACCORD_HOLDERS.values())
ACCORD_HOLDER_IDENTITY_TYPE = "accord_holder"

ACCORD_MANIFEST_DOMAIN = "ciris.accord_manifest.v2"
TEMPLATE_MANIFEST_DOMAIN = "ciris.identity_template.v1"

#: The Engine call that builds each domain's message.
_ENGINE_MESSAGE_CALL = {
    ACCORD_MANIFEST_DOMAIN: "accord_manifest_v2_message",
    TEMPLATE_MANIFEST_DOMAIN: "identity_template_v1_message",
}

SIGNING_DOMAIN_PREFIX = b"ciris.signing_domain/v1\x00"
SIGNATURE_ALG = "ML-DSA-65-Ed25519"
SIGNATURE_LEN = 3373


class AccordRosterHolder(BaseModel):
    """One holder in persist's accord roster: only the member this module reads."""

    model_config = ConfigDict(extra="ignore")

    identity_ref: str = Field(..., description="The holder's identity reference (key thumbprint URN)")


class AccordRoster(BaseModel):
    """Persist's ``Engine.accord_roster_json()`` (62.0.5), the parts read here. It carries no names."""

    model_config = ConfigDict(extra="ignore")

    held: bool = Field(..., description="Whether this node holds an accord roster at all")
    holders: List[AccordRosterHolder] = Field(default_factory=list, description="The holders in the held roster")


def roster_diagnosis(engine: Any, signer_identity: str) -> Optional[str]:
    """Why a holder's signature may have been refused, read from the roster this node holds. None = nothing to add.

    A diagnostic beside the holder verifier, never a substitute for it and never a pass: it only words a refusal.
    An engine without ``accord_roster_json``, or a roster that cannot be read, adds nothing.
    """
    read = getattr(engine, "accord_roster_json", None)
    if read is None:
        return None
    try:
        roster = AccordRoster.model_validate_json(read())
    except Exception as exc:  # noqa: BLE001 - a diagnostic that cannot be read says so and decides nothing
        return f"the accord roster could not be read ({type(exc).__name__})"
    label = holder_label(signer_identity)
    if not roster.held:
        return "this node holds no accord roster"
    if signer_identity not in {h.identity_ref for h in roster.holders}:
        return f"{label} is not among the {len(roster.holders)} holders in the roster this node holds"
    return f"{label} is in the roster this node holds"


def holder_label(identity_ref: str) -> str:
    """The holder's display label ("A1"), or the reference itself when it is no holder's."""
    return next((label for label, ref in ACCORD_HOLDERS.items() if ref == identity_ref), identity_ref)


def manifest_statement(domain: str, manifest_sha256: str, manifest_size: int, signer_identity: str) -> Dict[str, Any]:
    """The four members whose JCS is digested. Raises for a domain that is not one of the two."""
    if domain not in _ENGINE_MESSAGE_CALL:
        raise ValueError(f"{domain!r} is not a holder-signed manifest domain")
    return {
        "domain": domain,
        "manifest_sha256": manifest_sha256,
        "manifest_size": manifest_size,
        "signer_identity": signer_identity,
    }


def manifest_statement_jcs(domain: str, manifest_sha256: str, manifest_size: int, signer_identity: str) -> bytes:
    from ciris_adapters.ciris_verify.ffi_bindings import jcs_canonicalize

    return bytes(jcs_canonicalize(manifest_statement(domain, manifest_sha256, manifest_size, signer_identity)))


def mirror_message(domain: str, manifest_sha256: str, manifest_size: int, signer_identity: str) -> bytes:
    """The 32-byte message, computed here (the Python mirror of the Engine call)."""
    return hashlib.sha256(manifest_statement_jcs(domain, manifest_sha256, manifest_size, signer_identity)).digest()


def manifest_message(
    engine: Any, domain: str, manifest_sha256: str, manifest_size: int, signer_identity: str
) -> bytes:
    """THE message for a holder's signature over a manifest: the one place its bytes are built.

    Computed by the mirror, and by the Engine when it has the call; a difference raises (nothing is verified or
    signed over bytes the two disagree on). ``engine`` may be None, or lack the call: the mirror then stands
    alone, and the signature is still only ever accepted by the Engine's own verification.
    """
    mirrored = mirror_message(domain, manifest_sha256, manifest_size, signer_identity)
    build = getattr(engine, _ENGINE_MESSAGE_CALL[domain], None) if engine is not None else None
    if build is not None:
        built = bytes(build(manifest_sha256, manifest_size, signer_identity))
        if built != mirrored:
            raise ValueError(
                f"the engine's {_ENGINE_MESSAGE_CALL[domain]} ({built.hex()}) and the agent's own construction "
                f"({mirrored.hex()}) differ"
            )
    return mirrored


def signing_preimage(domain: str, message: bytes) -> bytes:
    """What the hardware tool signs, byte for byte: prefix + u32le(len(tag)) + tag + the 32-byte message."""
    if domain not in _ENGINE_MESSAGE_CALL:
        raise ValueError(f"{domain!r} is not a holder-signed manifest domain")
    if len(message) != 32:
        raise ValueError(f"the message is {len(message)} bytes, not 32")
    tag = domain.encode("ascii")
    return SIGNING_DOMAIN_PREFIX + struct.pack("<I", len(tag)) + tag + message


def signature_document(domain: str, manifest_bytes: bytes, signer_identity: str, signature_b64: str) -> Dict[str, Any]:
    """The signature file's content: ``{domain, signer_identity, manifest_sha256, manifest_size, signature_alg, signature}``."""
    return {
        **manifest_statement(domain, hashlib.sha256(manifest_bytes).hexdigest(), len(manifest_bytes), signer_identity),
        "signature_alg": SIGNATURE_ALG,
        "signature": signature_b64,
    }


def _holder_verifier(engine: Any) -> Any:
    """Persist's holder verifier: the Engine's method, else the ciris_server module's function, else None."""
    verify = getattr(engine, "verify_accord_holder_signature", None)
    if verify is None:
        try:
            import ciris_server  # type: ignore[import-untyped,import-not-found,unused-ignore]

            verify = getattr(ciris_server, "verify_accord_holder_signature", None)
        except Exception:  # noqa: BLE001 - no server module is "no verifier"
            verify = None
    return verify


def verify_holder_signature(engine: Any, domain: str, manifest_bytes: bytes, sig_path: Path) -> str:
    """Verify an accord holder's composite signature over ``manifest_bytes``. Returns the holder's label, or raises.

    THE verifier for both manifests. ``ValueError`` names the check that failed: the file's form (the earlier
    two-signature form included), the algorithm, a signer that is not one of the three pinned holder references,
    the domain, the manifest's size or digest, or the signature (the holder verifier returned anything but True,
    or refused: ``PermissionError`` for a signer not a holder in force, revoked or uncovered; ``ValueError`` for a
    malformed call). ``RuntimeError`` when the check was NOT made: no holder verifier to ask, or the verifier
    itself could not judge. Nothing is taken from the signature file
    but the signer and the signature: the message is rebuilt from the bytes on disk.
    """
    import base64
    import binascii

    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
        signer, signature_b64, alg = str(doc["signer_identity"]), str(doc["signature"]), str(doc["signature_alg"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"unreadable manifest signature ({type(exc).__name__}): it must carry one {SIGNATURE_ALG} signature "
            "(signer_identity, signature_alg, signature); the earlier two-signature form is not accepted"
        ) from exc
    if alg != SIGNATURE_ALG:
        raise ValueError(f"the signature names algorithm {alg!r}, not {SIGNATURE_ALG!r}")
    if signer not in ACCORD_HOLDER_IDENTITY_REFS:
        raise ValueError(f"{signer!r} is not a pinned accord holder identity reference")
    label = holder_label(signer)
    if doc.get("domain") != domain:
        raise ValueError(f"the signature names domain {doc.get('domain')!r}, not {domain!r}")
    # Size first, then digest (CC 5.3.2.5).
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    if doc.get("manifest_size") != len(manifest_bytes):
        raise ValueError(
            f"SIGNATURE FAILED ({label}): the manifest is {len(manifest_bytes)} bytes, signed for {doc.get('manifest_size')}"
        )
    if doc.get("manifest_sha256") != digest:
        raise ValueError(f"SIGNATURE FAILED ({label}): the manifest's sha256 differs from the signed statement")
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"SIGNATURE FAILED ({label}): the signature is not base64") from exc
    if len(signature) != SIGNATURE_LEN:
        raise ValueError(
            f"SIGNATURE FAILED ({label}): {len(signature)} bytes is not a {SIGNATURE_LEN}-byte {SIGNATURE_ALG} signature"
        )
    verify = _holder_verifier(engine)
    if verify is None:
        raise RuntimeError(
            "the substrate exposes no accord-holder verifier (verify_accord_holder_signature); "
            "the signature was NOT verified"
        )
    try:
        preimage = signing_preimage(domain, manifest_message(engine, domain, digest, len(manifest_bytes), signer))
        verified = verify(preimage, signer, signature)
    except RuntimeError as exc:
        # The verifier's own word for a check it could not make (root lane or directory unread, a record waiting
        # on keys not held). Not a verdict on the signature: never "verified", and never cached as "bad".
        raise RuntimeError(f"the accord-holder signature could NOT be judged ({label}): {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - any other failure to verify is a refusal
        raise ValueError(f"SIGNATURE FAILED ({label}): {type(exc).__name__}: {exc}{_roster_note(engine, signer)}") from exc
    if verified is not True:
        raise ValueError(
            f"SIGNATURE FAILED ({label}): the accord-holder verifier did not accept it{_roster_note(engine, signer)}"
        )
    return label


def _roster_note(engine: Any, signer_identity: str) -> str:
    note = roster_diagnosis(engine, signer_identity)
    return f" ({note})" if note else ""


def read_signature_document(sig_path: Path) -> Optional[Dict[str, Any]]:
    """The signature file as an object, or None when it is absent or not a JSON object. Verifies nothing."""
    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


__all__ = [
    "ACCORD_HOLDERS",
    "ACCORD_HOLDER_IDENTITY_REFS",
    "ACCORD_HOLDER_IDENTITY_TYPE",
    "ACCORD_MANIFEST_DOMAIN",
    "AccordRoster",
    "AccordRosterHolder",
    "SIGNATURE_ALG",
    "SIGNATURE_LEN",
    "SIGNING_DOMAIN_PREFIX",
    "TEMPLATE_MANIFEST_DOMAIN",
    "holder_label",
    "manifest_message",
    "manifest_statement",
    "manifest_statement_jcs",
    "mirror_message",
    "read_signature_document",
    "roster_diagnosis",
    "signature_document",
    "signing_preimage",
    "verify_holder_signature",
]
