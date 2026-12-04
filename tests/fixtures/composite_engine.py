"""A stand-in for the persist 62 Engine's signing surface, and nothing else.

It carries only what persist 62 exposes for signatures: ``sign_composite``, ``verify_composite_via_directory``,
``local_derived_key_id``, ``lookup_public_key``, ``audit_seal_entry`` / ``audit_record_entry`` and the audit
canonicalizers. It has no ``local_sign``, ``local_sign_hybrid``, ``local_pqc_sign`` or ``verify_hybrid``: code that
reaches for an earlier verb fails here with AttributeError, which is the point.

The "composite" is a keyed digest stretched to the real length (3373 bytes), bound to the domain tag the way
``domain_preimage`` binds it. It is not cryptography. It gives the properties the agent's code depends on: a
signature verifies only for the same signer, domain and message, a signer the directory does not hold is refused,
and every refusal is a ``ValueError`` led by persist's token. What only a real engine can show (the real key
record, the real algorithm) is listed in the 3.0 changelog as not yet run.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional

COMPOSITE_LEN = 3373

REGISTERED_DOMAINS = frozenset(
    {
        "ciris.agent.system_task.v1",
        "ciris.agent.deferral_resolution.v1",
        "ciris.agent.dsar_proof.v1",
        "ciris.agent.external_data_sql.v1",
        "ciris.agent.verification_route.v1",
        "ciris.audit_entry.v1",
        "ciris.emergency_shutdown.v1",
        "ciris.accord_manifest.v2",
        "ciris.identity_template.v1",
    }
)


def _composite(secret: bytes, domain: str, message: bytes) -> bytes:
    seed = hmac.new(secret, domain.encode("utf-8") + b"\x00" + message, hashlib.sha256).digest()
    return hashlib.shake_256(seed).digest(COMPOSITE_LEN)


class CompositeEngine:
    """The persist 62 signing surface over an in-memory directory of held identities."""

    def __init__(self, local_id: str = "node-local", *, local_signer: bool = True) -> None:
        self._local_id = local_id
        self._secrets: Dict[str, bytes] = {}
        self._records: Dict[str, Dict[str, Any]] = {}
        self._revoked: set[str] = set()
        self._owners: Dict[str, str] = {}
        self.sign_calls: List[tuple[str, bytes]] = []
        self.verify_calls: List[tuple[str, bytes, str]] = []
        self.audit_entries: List[Dict[str, Any]] = []
        self._local_signer = local_signer
        self.hold(local_id, identity_type="node")

    # -- test setup -----------------------------------------------------------------------------------------------
    def hold(self, identity_ref: str, *, identity_type: str = "person", **record: Any) -> "CompositeEngine":
        """Put a live key record for ``identity_ref`` in this node's directory."""
        self._secrets[identity_ref] = hashlib.sha256(b"fixture-key:" + identity_ref.encode()).digest()
        self._records[identity_ref] = {"key_id": identity_ref, "identity_type": identity_type, **record}
        return self

    def bind_owner(self, key_id: str, owner: str) -> None:
        self._owners[key_id] = owner

    def owner_of_json(self, key_id: str) -> str:
        return json.dumps(self._owners.get(key_id))

    def share_directory_with(self, other: "CompositeEngine") -> None:
        """Make ``other``'s held records (and their keys) this node's too: a sibling on one shared corpus."""
        self._records.update(other._records)
        self._secrets.update(other._secrets)

    def revoke(self, identity_ref: str) -> None:
        self._revoked.add(identity_ref)

    def sign_as(self, identity_ref: str, domain: str, message: bytes) -> bytes:
        """What ``identity_ref``'s own device would produce (a person's client, an accord holder's key)."""
        if domain not in REGISTERED_DOMAINS:
            raise ValueError(f"signing_domain_unknown: {domain}")
        secret = self._secrets.get(identity_ref) or hashlib.sha256(b"fixture-key:" + identity_ref.encode()).digest()
        return _composite(secret, domain, message)

    # -- the persist 62 surface -----------------------------------------------------------------------------------
    def local_derived_key_id(self) -> str:
        return self._local_id

    def sign_composite(self, domain: str, message: bytes) -> bytes:
        if domain not in REGISTERED_DOMAINS:
            raise ValueError(f"signing_domain_unknown: {domain}")
        if not self._local_signer:
            raise ValueError("no local signer with an ML-DSA-65 half")
        self.sign_calls.append((domain, bytes(message)))
        return _composite(self._secrets[self._local_id], domain, bytes(message))

    def verify_composite_via_directory(self, domain: str, message: bytes, composite_sig: bytes, identity_ref: str) -> str:
        self.verify_calls.append((domain, bytes(message), identity_ref))
        if domain not in REGISTERED_DOMAINS:
            raise ValueError(f"signing_domain_unknown: {domain}")
        if len(composite_sig) != COMPOSITE_LEN:
            raise ValueError("verify_component_signature: not a composite signature")
        if identity_ref not in self._records:
            raise ValueError(f"verify_unknown_key: {identity_ref}")
        if identity_ref in self._revoked:
            raise ValueError(f"verify_signer_revoked: {identity_ref}")
        if not hmac.compare_digest(_composite(self._secrets[identity_ref], domain, bytes(message)), bytes(composite_sig)):
            raise ValueError("verify_composite_invalid: the signature does not verify")
        return identity_ref

    def lookup_public_key(self, identity_ref: str) -> Optional[str]:
        record = self._records.get(identity_ref)
        return json.dumps(record) if record is not None else None

    # -- audit ----------------------------------------------------------------------------------------------------
    def audit_canonicalize_for_hash(self, entry_json: str) -> bytes:
        entry = json.loads(entry_json)
        entry.pop("entry_hash", None)
        entry.pop("signature", None)
        return json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def audit_canonicalize_for_signing(self, entry_json: str) -> bytes:
        entry = json.loads(entry_json)
        entry.pop("signature", None)
        return json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def audit_seal_entry(self, entry_json: str) -> str:
        import base64

        entry = json.loads(entry_json)
        signature = self.sign_composite("ciris.audit_entry.v1", self.audit_canonicalize_for_signing(entry_json))
        entry["signature"] = base64.b64encode(signature).decode("ascii")
        return json.dumps(entry)

    def audit_record_entry(self, sealed_json: str) -> None:
        import base64

        entry = json.loads(sealed_json)
        self.verify_composite_via_directory(
            "ciris.audit_entry.v1",
            self.audit_canonicalize_for_signing(sealed_json),
            base64.b64decode(entry.get("signature") or ""),
            str(entry.get("signing_key_id")),
        )
        self.audit_entries.append(entry)
