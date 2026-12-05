"""THE way this repo asks the substrate for a signature: one composite, under a registered domain.

Eric, 2026-12-04: one composite signature everywhere (agent 3.0 on ciris-server 0.6 / persist 62.0.5). Persist 62
removes every way to make a bare Ed25519 signature, and with it the two-field form (an Ed25519 signature and an
ML-DSA-65 signature over ``message || classical``) this module used to return. There is no earlier-form reader and
no migration: the mesh starts clean.

The surface, on the persist Engine:

- ``engine.sign_composite(domain, message) -> bytes``: the 3373-byte ML-DSA-65-Ed25519 composite (CC 2.6.1.7) over
  ``domain_preimage(domain, message)``, with the engine's local key. It raises for an unregistered domain or a
  signer with no ML-DSA half.
- ``engine.verify_composite_via_directory(domain, message, composite_sig, identity_ref) -> str``: verifies under
  the live key record this node's directory HOLDS for ``identity_ref`` (persist never fetches). A refusal raises
  ``ValueError`` whose text leads with a token (``verify_unknown_key``, ``verify_composite_invalid``, ...). It
  never returns False.

**Why this module exists rather than a call at each site.** The defect it replaced appeared six times across four
repositories, each time locally reasonable: a site chose a signing verb for itself. No site chooses one now, and no
site passes a domain as a bare string: the tag is an enum member, one per kind of record, so a signature made for
one purpose never verifies as another.
"""

from __future__ import annotations

import base64
import binascii
import logging
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "COMPOSITE_SIGNATURE_ALG",
    "COMPOSITE_SIGNATURE_LEN",
    "SigningDomain",
    "sign_composite",
    "sign_composite_b64",
    "verify_composite",
]

#: The algorithm's wire name (persist ``ALG_COMPOSITE``; CC 2.6.1.7).
COMPOSITE_SIGNATURE_ALG = "ML-DSA-65-Ed25519"

#: The composite signature's length in bytes.
COMPOSITE_SIGNATURE_LEN = 3373


class SigningDomain(str, Enum):
    """The registered domain tags the agent signs or verifies under (persist ``edition2::signing_domain``).

    One per kind of record, never two for one record.
    """

    SYSTEM_TASK = "ciris.agent.system_task.v1"
    DEFERRAL_RESOLUTION = "ciris.agent.deferral_resolution.v1"
    DSAR_PROOF = "ciris.agent.dsar_proof.v1"
    EXTERNAL_DATA_SQL = "ciris.agent.external_data_sql.v1"
    EMERGENCY_SHUTDOWN = "ciris.emergency_shutdown.v1"
    # Not here: the audit entry (ciris.audit_entry.v1), which persist seals itself (Engine.audit_seal_entry), and
    # the two holder-signed manifests (ciris.accord_manifest.v2, ciris.identity_template.v1), which the agent never
    # signs and verifies with persist's holder verifier (holder_manifest_signature.verify_holder_signature).


def sign_composite(engine: Any, domain: SigningDomain, message: bytes) -> bytes:
    """Sign ``message`` under ``domain`` with the engine's local key: the composite's raw bytes.

    Raises whatever the substrate raises, and ``RuntimeError`` when the engine has no composite signer or returns
    something that is not a composite signature. A signature that was not produced is never papered over: a caller
    that swallows this writes an unsigned record that reads as signed.
    """
    sign = getattr(engine, "sign_composite", None)
    if sign is None:
        raise RuntimeError("the substrate exposes no composite signer (sign_composite); nothing was signed")
    signature = bytes(sign(domain=SigningDomain(domain).value, message=message))
    if len(signature) != COMPOSITE_SIGNATURE_LEN:
        raise RuntimeError(
            f"the substrate returned {len(signature)} bytes, not a {COMPOSITE_SIGNATURE_LEN}-byte "
            f"{COMPOSITE_SIGNATURE_ALG} signature"
        )
    return signature


def sign_composite_b64(engine: Any, domain: SigningDomain, message: bytes) -> str:
    """:func:`sign_composite`, as the base64 text a record carries in its ``signature`` field."""
    return base64.b64encode(sign_composite(engine, domain, message)).decode("ascii")


def verify_composite(engine: Any, domain: SigningDomain, message: bytes, signature_b64: str, identity_ref: str) -> None:
    """Verify a composite signature under ``domain`` by the directory record of ``identity_ref``. Raises on anything less.

    ``ValueError`` for a refusal: a missing or malformed signature, a signer this node holds no live record for, a
    lone half, a signature made under another domain. ``RuntimeError`` when the check could not be performed at
    all. It returns None only when the substrate verified the signature as ``identity_ref``'s.
    """
    if not signature_b64:
        raise ValueError("verify_composite_invalid: the record carries no signature")
    if not identity_ref:
        raise ValueError("verify_not_identity_ref: the record names no signer")
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("verify_composite_invalid: the signature is not base64") from exc
    if len(signature) != COMPOSITE_SIGNATURE_LEN:
        # A 64-byte Ed25519 signature, or any lone half, is not a composite.
        raise ValueError(
            f"verify_component_signature: {len(signature)} bytes is not a {COMPOSITE_SIGNATURE_LEN}-byte "
            f"{COMPOSITE_SIGNATURE_ALG} signature"
        )
    verify = getattr(engine, "verify_composite_via_directory", None)
    if verify is None:
        raise RuntimeError(
            "the substrate exposes no composite verifier (verify_composite_via_directory); "
            "the signature was NOT verified"
        )
    verified_as = verify(
        domain=SigningDomain(domain).value, message=message, composite_sig=signature, identity_ref=identity_ref
    )
    if str(verified_as) != identity_ref:
        raise ValueError(f"verify_composite_invalid: verified as {verified_as!r}, not the named signer {identity_ref!r}")
