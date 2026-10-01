"""Fakes for the drive reader tests: a persist PyO3 Engine and the blob gate.

The fake Engine mirrors persist v52.0.1's PyO3 contract as the reader relies on
it (signatures confirmed against the ciris-server 0.5.218 wheel):

- `list_attestations(filter_json, cursor_json, limit, caller)` returns
  `{"items", "next_cursor"}`, newest first, with persist's cursor shape;
- blob refusals are raised as `ValueError` / `RuntimeError` whose message
  LEADS with persist's `BlobError::kind()` token (pyo3.rs `blob_err_to_py`);
- `blob_range_not_satisfiable` carries no size (only the token crosses FFI).

Any method the reader is not allowed to call (every write: put_*, emit_*,
seal_*, withdraw, adopt_*) raises, so "read-only" is enforced, not assumed.

The AAD the fake checks is built HERE from edge's spec, independently of the
reader's `content_aad`, so an AAD bug in the reader cannot agree with itself.
"""

import base64
import enum
import hashlib
import json
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

NODE = "agent-node"  # this node's content-KEM occurrence key
OWNER = "alice-fed"  # the owner identity the node is an occurrence of
FAMILY = "fam-1"
COMMUNITY = "comm-1"


def edge_aad(author: str, instant_ms_z: str, field_token: str) -> bytes:
    """edge `content_aad` (group_content/mod.rs @ v38.1.0), written out by hand."""
    out = b"ciris.edge.blob.aad.v1\x00"
    for part in (author, instant_ms_z, field_token):
        raw = part.encode()
        out += struct.pack(">I", len(raw)) + raw
    return out


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Blob:
    plaintext: bytes
    aad: Optional[bytes]  # None = plaintext tier: persist refuses any AAD
    error: Optional[str] = None  # a BlobError kind token raised on every read
    descriptor: Optional[Dict[str, Any]] = None  # what the sealed descriptor opens to
    held_prefix: Optional[int] = None  # a chunk DAG mid-pull: only the manifest's length is held
    virtual_size: Optional[int] = None  # a huge DAG's plaintext length, without allocating it


@dataclass
class FakeEngine:
    rows: List[Dict[str, Any]] = field(default_factory=list)
    blobs: Dict[str, Blob] = field(default_factory=dict)
    occurrence_of: Dict[str, str] = field(default_factory=lambda: {NODE: OWNER})
    families: Dict[str, List[str]] = field(default_factory=lambda: {OWNER: [FAMILY]})
    communities: Dict[str, List[str]] = field(default_factory=lambda: {OWNER: [COMMUNITY]})
    list_error: Optional[Exception] = None
    calls: List[tuple] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:  # only reached for undefined attributes
        raise AssertionError(f"the drive reader called Engine.{name}, which it must never call")

    # identity / membership
    def local_derived_key_id(self) -> str:
        self.calls.append(("local_derived_key_id",))
        return "agent-actor"

    def lookup_identity_for_occurrence_json(self, occurrence_key_id: str) -> Optional[str]:
        self.calls.append(("lookup_identity_for_occurrence_json", occurrence_key_id))
        ident = self.occurrence_of.get(occurrence_key_id)
        if ident is None:
            return None
        return json.dumps({"identity_key_id": ident, "occurrence_key_id": occurrence_key_id})

    def list_families_for_member_active_json(self, member: str) -> str:
        self.calls.append(("list_families_for_member_active_json", member))
        return json.dumps([{"family_key_id": f} for f in self.families.get(member, [])])

    def list_communities_for_member_active_json(self, member: str) -> str:
        self.calls.append(("list_communities_for_member_active_json", member))
        return json.dumps([{"community_key_id": c} for c in self.communities.get(member, [])])

    # gated listing
    def list_attestations(self, filter_json: str, cursor_json: Optional[str], limit: int, caller: Optional[str]) -> str:
        self.calls.append(("list_attestations", json.loads(filter_json), cursor_json, limit, caller))
        if self.list_error is not None:
            raise self.list_error
        f = json.loads(filter_json)
        lifecycle = f.get("lifecycle", "Live")
        rows = [
            r
            for r in self.rows
            if r.get("cohort_scope", "federation") == f["cohort_scope"]
            and r["attestation_envelope"].get("dimension") == f["dimension_exact"]
            and (lifecycle == "IncludeWithdrawn" or not r.get("_withdrawn"))
            and caller == NODE  # the §4.3 gate: this fake admits only the node's occurrence
        ]
        rows.sort(key=lambda r: (r["asserted_at"], r["attestation_id"]), reverse=True)
        if cursor_json:
            c = json.loads(cursor_json)
            key = (c["last_asserted_at"], c["last_attestation_id"])
            rows = [r for r in rows if (r["asserted_at"], r["attestation_id"]) < key]
        page, rest = rows[:limit], rows[limit:]
        nxt = None
        if rest and page:
            nxt = {
                "version": "v1",
                "last_asserted_at": page[-1]["asserted_at"],
                "last_attestation_id": page[-1]["attestation_id"],
            }
        items = [{k: v for k, v in r.items() if not k.startswith("_")} for r in page]
        return json.dumps({"items": items, "next_cursor": nxt})

    # the bytes
    def _authorize(self, at_rest: str, viewer: str, aad_b64: Optional[str]) -> Blob:
        blob = self.blobs.get(at_rest)
        if blob is None:
            raise ValueError("blob_not_held")
        if viewer != NODE:
            raise ValueError("blob_not_granted")
        if blob.error is not None:
            after_auth = blob.error in ("blob_seal_did_not_open", "blob_withdrawn", "blob_backend")
            raise (RuntimeError if after_auth else ValueError)(f"{blob.error}: {at_rest}")
        presented = base64.b64decode(aad_b64) if aad_b64 is not None else None
        if blob.aad is None and presented is not None:
            raise ValueError("blob_invalid_argument")
        if blob.aad is not None and presented != blob.aad:
            raise RuntimeError(f"blob_seal_did_not_open: {at_rest}")
        return blob

    def read_blob_as(self, at_rest: str, viewer: str, aad_b64: Optional[str] = None) -> str:
        self.calls.append(("read_blob_as", at_rest, viewer, aad_b64))
        blob = self._authorize(at_rest, viewer, aad_b64)
        data = blob.plaintext if blob.held_prefix is None else blob.plaintext[: blob.held_prefix]
        return base64.b64encode(data).decode()

    def read_blob_range_as(self, at_rest: str, viewer: str, start: int, end: int, aad_b64: Optional[str] = None) -> str:
        self.calls.append(("read_blob_range_as", at_rest, viewer, start, end, aad_b64))
        blob = self._authorize(at_rest, viewer, aad_b64)
        total = len(blob.plaintext) if blob.held_prefix is None else blob.held_prefix
        total = blob.virtual_size or total
        if start >= total:
            raise ValueError("blob_range_not_satisfiable")
        return base64.b64encode(blob.plaintext[start : min(end, total - 1) + 1] or b"\0").decode()

    def open_descriptor_for_blob(
        self, at_rest: str, viewer: str, sealed_b64: str, aad_b64: Optional[str] = None
    ) -> str:
        self.calls.append(("open_descriptor_for_blob", at_rest, viewer, sealed_b64, aad_b64))
        blob = self._authorize(at_rest, viewer, aad_b64)
        if blob.descriptor is None:
            raise RuntimeError("blob_backend: descriptor sealed for another blob")
        return base64.b64encode(json.dumps(blob.descriptor).encode()).decode()

    def open_sealed_manifest_json(self, at_rest: str, viewer: str, aad_b64: Optional[str] = None) -> str:
        self.calls.append(("open_sealed_manifest_json", at_rest, viewer, aad_b64))
        blob = self._authorize(at_rest, viewer, aad_b64)
        return json.dumps({"total_size": len(blob.plaintext), "chunks": []})

    def called(self, name: str) -> List[tuple]:
        return [c for c in self.calls if c[0] == name]


def add_file(
    engine: FakeEngine,
    attestation_id: str,
    plaintext: bytes,
    *,
    cohort: str = "self",
    room: str = OWNER,
    author: str = OWNER,
    asserted_at: str = "2026-09-30T12:00:00.123456Z",
    tier: str = "invisible_encrypted",
    filename: Optional[str] = "notes.txt",
    media_type: str = "text/plain",
    sealed: bool = True,
    size: Optional[int] = -1,
    content_digest: Optional[str] = "auto",
    stream_id: Optional[str] = None,
    withdrawn: bool = False,
    blob: bool = True,
    error: Optional[str] = None,
    held_prefix: Optional[int] = None,
) -> Dict[str, Any]:
    """A `file:v1` row as edge v38 writes it, plus (optionally) its held blob."""
    at_rest = sha(b"sealed:" + attestation_id.encode())  # NOT the plaintext's hash
    encrypted = tier != "plaintext"
    pointer: Dict[str, Any] = {
        "community_key_id": room,
        "tier": tier,
        "content_sha256": at_rest,
        "content_field": "body",
    }
    if size == -1:
        size = len(plaintext)
    if size is not None:
        pointer["size"] = size
    if stream_id:
        pointer["stream_id"] = stream_id
    env: Dict[str, Any] = {"dimension": "file:v1", "content": pointer}
    descriptor = None
    if encrypted and sealed:
        pointer["sealed_descriptor"] = base64.b64encode(b"sealed-desc:" + attestation_id.encode()).decode()
        descriptor = {"format": media_type}
        if filename is not None:
            descriptor["name"] = filename
    else:
        pointer["media_type"] = media_type
        if filename is not None:
            env["filename"] = filename
    if encrypted and content_digest is not None:
        pointer["content_digest"] = sha(plaintext) if content_digest == "auto" else content_digest
    if cohort == "family":
        env["family_key_id"] = room
    elif cohort == "community":
        env["community_key_id"] = room
    row = {
        "attestation_id": attestation_id,
        "attesting_key_id": author,
        "attested_key_id": author,
        "attestation_type": "file",
        "asserted_at": asserted_at,
        "attestation_envelope": env,
        "cohort_scope": cohort,
        "_withdrawn": withdrawn,
    }
    engine.rows.append(row)
    if blob:
        # The writer sealed under the row's (author, millisecond instant, field).
        aad = edge_aad(author, asserted_at[:23] + "Z", "body") if encrypted else None
        engine.blobs[at_rest] = Blob(
            plaintext=plaintext,
            aad=aad,
            error="blob_withdrawn" if withdrawn else error,
            descriptor=descriptor,
            held_prefix=held_prefix,
        )
    return row


# The blob gate's interface, as the gate's author specified it.


class BlobPurpose(str, enum.Enum):
    MODEL_TEXT = "model_text"
    MODEL_VISION = "model_vision"
    DOCUMENT_TEXT_EXTRACTION = "document_text_extraction"


@dataclass
class GateVerdict:
    admitted: bool
    tier: Optional[str] = None
    declared_media_type: Optional[str] = None
    sniffed_media_type: Optional[str] = None
    reason_id: Optional[str] = None
    detail: Optional[str] = None
    text: Optional[str] = None


@dataclass
class FakeGate:
    verdict: GateVerdict
    calls: List[Dict[str, Any]] = field(default_factory=list)
