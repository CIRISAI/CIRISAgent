"""A stand-in for the persist 62 Engine's signing surface, and nothing else.

It carries only what persist 62 exposes for signatures: ``sign_composite``, ``verify_composite_via_directory``,
``local_derived_key_id``, ``lookup_public_key``, the audit verbs (``audit_next_chain_position``,
``audit_seal_entry``, ``audit_record_entry``), and for holder-signed manifests ``verify_accord_holder_signature``,
``accord_manifest_v2_message``, ``identity_template_v1_message`` and ``accord_roster_json``. It has no ``local_sign``, ``local_sign_hybrid``, ``local_pqc_sign`` or ``verify_hybrid``: code that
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


def domain_preimage(domain: str, message: bytes) -> bytes:
    """As persist: b"ciris.signing_domain/v1\\0" + u32le(len(tag)) + tag + message."""
    tag = domain.encode("ascii")
    return b"ciris.signing_domain/v1\x00" + len(tag).to_bytes(4, "little") + tag + message


def _raw(secret: bytes, data: bytes) -> bytes:
    """The stand-in composite over exactly ``data``."""
    return hashlib.shake_256(hmac.new(secret, data, hashlib.sha256).digest()).digest(COMPOSITE_LEN)


def _composite(secret: bytes, domain: str, message: bytes) -> bytes:
    """A domain signature is the composite over the domain preimage, as in persist."""
    return _raw(secret, domain_preimage(domain, message))


#: Fakes on which a test seated an owner, newest last. tests/conftest.py clears it around every test.
OWNER_BOUND_ENGINES: list = []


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
        self._holders_in_force: set[str] = set()
        self.holder_verify_calls: List[tuple[bytes, str]] = []
        self.roster_held = True
        self.hold(local_id, identity_type="node")

    # -- test setup -----------------------------------------------------------------------------------------------
    def hold(self, identity_ref: str, *, identity_type: str = "person", **record: Any) -> "CompositeEngine":
        """Put a live key record for ``identity_ref`` in this node's directory."""
        self._secrets[identity_ref] = hashlib.sha256(b"fixture-key:" + identity_ref.encode()).digest()
        self._records[identity_ref] = {"key_id": identity_ref, "identity_type": identity_type, **record}
        return self

    def seat_holder(self, identity_ref: str) -> "CompositeEngine":
        """Make ``identity_ref`` an accord holder in force (the root lane's answer) with a held key record."""
        self.hold(identity_ref, identity_type="accord_holder")
        self._holders_in_force.add(identity_ref)
        return self

    def unseat_holder(self, identity_ref: str) -> None:
        self._holders_in_force.discard(identity_ref)

    def sign_bytes_as(self, identity_ref: str, data: bytes) -> bytes:
        """What the hardware tool (``ciris-server accord sign-bytes``) produces: one composite over the bytes as read."""
        secret = self._secrets.get(identity_ref) or hashlib.sha256(b"fixture-key:" + identity_ref.encode()).digest()
        return _raw(secret, bytes(data))

    def bind_owner(self, key_id: str, owner: str) -> None:
        """Seat this node's owner. Read back through ``node_ownership.node_owner_identity`` (tests/conftest.py
        points it here for the test), as ``ciris_server.node_owner()`` answers on a real node."""
        self._owners[key_id] = owner
        OWNER_BOUND_ENGINES.append(self)

    def node_owner(self) -> Any:
        return self._owners.get(self._local_id)

    def owner_of_json(self, key_id: str) -> str:
        """As the 0.6.0 engine: this reader is refused. The owner is ``ciris_server.node_owner()``."""
        raise ValueError("federation_ops_proxy_unsupported")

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

    # -- accord holders -------------------------------------------------------------------------------------------
    def verify_accord_holder_signature(self, message: bytes, identity_ref: str, sig: bytes) -> bool:
        """As persist: holder in force, then one composite over the bytes EXACTLY as passed. No domain applied.

        False on a bad signature or a signer who is not a holder in force; it does not raise for those.
        """
        self.holder_verify_calls.append((bytes(message), identity_ref))
        if identity_ref not in self._holders_in_force or identity_ref in self._revoked:
            return False
        return hmac.compare_digest(_raw(self._secrets[identity_ref], bytes(message)), bytes(sig))

    @staticmethod
    def _manifest_message(domain: str, manifest_sha256_hex: str, manifest_size: int, signer_identity: str) -> bytes:
        statement = {
            "domain": domain,
            "manifest_sha256": manifest_sha256_hex,
            "manifest_size": manifest_size,
            "signer_identity": signer_identity,
        }
        # JCS of four ASCII string/integer members is the compact, key-sorted JSON.
        return hashlib.sha256(json.dumps(statement, sort_keys=True, separators=(",", ":")).encode("ascii")).digest()

    def accord_manifest_v2_message(self, manifest_sha256_hex: str, manifest_size: int, signer_identity: str) -> bytes:
        return self._manifest_message("ciris.accord_manifest.v2", manifest_sha256_hex, manifest_size, signer_identity)

    def identity_template_v1_message(self, manifest_sha256_hex: str, manifest_size: int, signer_identity: str) -> bytes:
        return self._manifest_message("ciris.identity_template.v1", manifest_sha256_hex, manifest_size, signer_identity)

    def accord_roster_json(self) -> str:
        holders = [{"identity_ref": ref, "kid": ref[-8:]} for ref in sorted(self._holders_in_force)]
        if not self.roster_held:
            return json.dumps({"held": False, "holders": [], "seats": [], "tips": []})
        return json.dumps({"held": True, "holders": holders, "threshold": {"m": 2, "n": len(holders)}})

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

    def audit_next_chain_position(self, tenant_id: str) -> str:
        """As persist 62: a JSON string, the hash in HEX; a new tenant gets 1 and 64 zeros."""
        import base64

        chain = [e for e in self.audit_entries if e.get("tenant_id") == tenant_id]
        prev = base64.b64decode(chain[-1]["entry_hash"]).hex() if chain else "0" * 64
        return json.dumps({"next_sequence_number": len(chain) + 1, "prev_hash": prev})

    def audit_seal_entry(self, entry_json: str) -> str:
        """As persist 62.0.4: an AuditEntry carries prev_hash as BASE64 of 32 bytes (hex is refused), has no
        signing_key_id member, and may name no signer but this engine. Sets actor_id, fills entry_hash, signs."""
        import base64
        import binascii
        import hashlib

        entry = json.loads(entry_json)
        try:
            prev = base64.b64decode(entry.get("prev_hash"), validate=True)
        except (binascii.Error, TypeError, ValueError):
            prev = b""
        if len(prev) != 32 or entry.get("actor_id") not in ("", self.local_derived_key_id()):
            raise ValueError("audit_invalid_argument")
        entry.pop("signing_key_id", None)
        entry["actor_id"] = self.local_derived_key_id()
        entry["entry_hash"] = base64.b64encode(
            hashlib.sha256(self.audit_canonicalize_for_hash(json.dumps(entry))).digest()
        ).decode("ascii")
        signature = self.sign_composite("ciris.audit_entry.v1", self.audit_canonicalize_for_signing(json.dumps(entry)))
        entry["signature"] = base64.b64encode(signature).decode("ascii")
        return json.dumps(entry)

    def audit_record_entry(self, sealed_json: str) -> None:
        import base64

        entry = json.loads(sealed_json)
        self.verify_composite_via_directory(
            "ciris.audit_entry.v1",
            self.audit_canonicalize_for_signing(sealed_json),
            base64.b64decode(entry.get("signature") or ""),
            str(entry.get("actor_id")),
        )
        self.audit_entries.append(entry)
