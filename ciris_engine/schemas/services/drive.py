"""Schemas for reading the node's drive in-process (CIRISClient FSD/MEDIA_EDGE.md §9).

The agent reads drive files AS THIS NODE, through its content-KEM occurrence
key — the same key CIRISServer's drive opens files as
(`src/backend.rs:182` `content_occurrence_key_id`, v0.5.218). Nothing here
is a route body: these are the reader's own typed answers.

Vocabulary is the server's, word for word, so an agent and a client never
describe the same file two ways:

- byte states: `src/drive.rs:233-242` (`BYTE_STATES`), v0.5.218;
- description states: `src/drive.rs:643-653` (`clear | opened | sealed`).
"""

from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class DriveCohort(str, Enum):
    """The room kinds a file can live in (CIRISServer `src/drive.rs:131-156`)."""

    SELF = "self"
    FAMILY = "family"
    COMMUNITY = "community"


class ByteState(str, Enum):
    """Where a file's bytes stand on THIS node (CIRISServer `BYTE_STATES`)."""

    HERE = "here"
    NOT_FETCHED = "not_fetched"
    NOT_GRANTED = "not_granted"
    WITHDRAWN = "withdrawn"
    EVICTED = "evicted"
    SEAL_MISMATCH = "seal_mismatch"
    UNOPENED = "unopened"


#: The plain words for each state, one sentence each. `not_fetched` is "on
#: another device", never "missing" (FSD/MEDIA_EDGE.md §9.4 rule 9).
BYTE_STATE_DETAIL: Dict[ByteState, str] = {
    ByteState.HERE: "the bytes are on this node and open for it",
    ByteState.NOT_FETCHED: "on another device — the row is here, its bytes have not been pulled to this node yet",
    ByteState.NOT_GRANTED: "this node's key does not open it — it holds no grant for these bytes",
    ByteState.WITHDRAWN: "withdrawn by its author — the bytes are no longer served anywhere",
    ByteState.EVICTED: "these bytes were swept from this node and cannot be read here again",
    ByteState.SEAL_MISMATCH: "the bytes did not open under this row — the row and the bytes disagree",
    ByteState.UNOPENED: "the bytes could not be opened on this node",
}


class DescriptionState(str, Enum):
    """How a file's name and type were read (CIRISEdge#698)."""

    CLEAR = "clear"
    """A plaintext-tier (or pre-#698) row: the name and type are in clear on the row."""

    OPENED = "opened"
    """The sealed descriptor opened on this node."""

    SEALED = "sealed"
    """Held but not opened here: filename and media type are UNKNOWN, not absent."""


class DriveRefusalReason(str, Enum):
    """Why the reader answered without a file. Never a raw substrate error."""

    ENGINE_UNAVAILABLE = "drive.engine_unavailable"
    VIEWER_UNRESOLVED = "drive.viewer_unresolved"
    NOT_AN_OCCURRENCE = "drive.node_not_an_occurrence"
    UNKNOWN_COHORT = "drive.unknown_cohort"
    ROOM_ID_REQUIRED = "drive.room_id_required"
    NOT_A_MEMBER = "drive.not_a_member"
    NOT_IN_ROOM = "drive.not_in_room"
    BAD_CURSOR = "drive.bad_cursor"
    STORE_UNAVAILABLE = "drive.store_unavailable"
    TOO_LARGE = "drive.too_large_for_whole_read"
    BYTES_NOT_HERE = "drive.bytes_not_here"
    UNKNOWN_PURPOSE = "drive.unknown_purpose"
    GATE_UNAVAILABLE = "drive.gate_unavailable"
    GATE_REFUSED = "drive.gate_refused"
    NO_READABLE_FORM = "drive.no_readable_form"


class DriveRefusal(BaseModel):
    """A typed refusal: what to say, and which byte state (if any) it is about."""

    reason_id: DriveRefusalReason = Field(..., description="Stable refusal id")
    detail: str = Field(..., description="Plain words for a person")
    byte_state: Optional[ByteState] = Field(None, description="The byte state the refusal is about, if any")

    model_config = ConfigDict(extra="forbid")


class DriveEntry(BaseModel):
    """One file as this node sees it, before any byte moves to a caller.

    There are two digests on a drive file, and this carries only the right
    one: `declared_plaintext_sha256` is the AUTHOR-SIGNED plaintext digest
    from the row's pointer (CIRISEdge#698, encrypted tiers only). The row's
    `content_sha256` is the at-rest hash of the sealed blob or chunk manifest
    and is never surfaced, because plaintext must never be checked against it.
    """

    attestation_id: str = Field(..., description="The row id — the handle every read takes")
    cohort: DriveCohort
    room_id: str = Field(..., description="The room id to pass back when opening (self: the owner's identity)")
    author_key_id: str = Field(..., description="Who signed the row")
    asserted_at: str = Field(..., description="The row's signed instant (RFC 3339)")
    filename: Optional[str] = Field(None, description="Display name; None under a sealed description = unknown")
    media_type: Optional[str] = Field(None, description="Declared type (a label, not a type); None when sealed")
    description: DescriptionState
    byte_state: ByteState
    byte_detail: str = Field(..., description="Plain words for byte_state")
    size: Optional[int] = Field(None, description="Declared plaintext size from the signed row; None if undeclared")
    declared_plaintext_sha256: Optional[str] = Field(
        None, description="Author-signed plaintext SHA-256 from the row, when the row carries one"
    )
    chunked: bool = Field(False, description="True for a chunk DAG (files above the 1 MiB inline bound)")
    withdrawn: Optional[bool] = Field(
        False, description="True only on a withdrawn row (listed with include_withdrawn); None = could not tell"
    )
    copies_observable: Optional[bool] = Field(
        None,
        description=(
            "False for self/family: copies on other devices are unobservable by design (CC 5.2) — "
            "never report a copy count. None: this reader did not ask."
        ),
    )

    model_config = ConfigDict(extra="forbid")


class DrivePage(BaseModel):
    """A page of a room's files, newest first."""

    cohort: DriveCohort
    room_id: str
    entries: List[DriveEntry] = Field(default_factory=list)
    resume: Optional[str] = Field(None, description="Pass back as `after` for the next page; None = nothing left")
    refusal: Optional[DriveRefusal] = Field(None, description="Set instead of entries when the listing was refused")

    model_config = ConfigDict(extra="forbid")


class OpenedBlob(BaseModel):
    """A file's plaintext, opened on this node. NEVER handed to a model or tool
    directly — only through `ciris_engine.logic.blobs.gate.admit_blob`."""

    attestation_id: str
    data: bytes = Field(..., repr=False, description="The decrypted bytes")
    plaintext_sha256: str = Field(..., description="SHA-256 computed HERE over the decrypted bytes")
    size: int = Field(..., description="len(data)")
    declared_size: Optional[int] = Field(None, description="The signed row's plaintext size; None if undeclared")
    digest_matches_author: Optional[bool] = Field(
        None,
        description=(
            "True when the row carries an author-signed plaintext digest and it equals ours; "
            "None when the row carries none (then the digest is this node's statement only)"
        ),
    )
    declared_media_type: Optional[str] = None
    declared_filename: Optional[str] = None
    description: DescriptionState

    model_config = ConfigDict(extra="forbid")


class DriveOpenResult(BaseModel):
    """Exactly one of `opened` or `refusal` is set."""

    entry: Optional[DriveEntry] = None
    opened: Optional[OpenedBlob] = None
    refusal: Optional[DriveRefusal] = None

    model_config = ConfigDict(extra="forbid")


class DriveVisionRef(BaseModel):
    """A gate-admitted image, by reference. The bytes stay on the node."""

    attestation_id: str
    cohort: DriveCohort
    room_id: str
    plaintext_sha256: str
    media_type: str
    size: int

    model_config = ConfigDict(extra="forbid")


class DriveReadResult(BaseModel):
    """What a read may hand to reasoning: only what the gate admitted."""

    entry: Optional[DriveEntry] = None
    purpose: str
    admitted: bool = False
    tier: Optional[str] = Field(None, description="The gate's tier for the sniffed bytes")
    sniffed_media_type: Optional[str] = None
    text: Optional[str] = Field(None, description="Admitted text (MODEL_TEXT / DOCUMENT_TEXT_EXTRACTION)")
    vision_ref: Optional[DriveVisionRef] = Field(None, description="Admitted image reference (MODEL_VISION)")
    refusal: Optional[DriveRefusal] = None
    gate_reason_id: Optional[str] = Field(None, description="The gate's reason_id when it refused")
    gate_detail: Optional[str] = None

    model_config = ConfigDict(extra="forbid")


__all__ = [
    "BYTE_STATE_DETAIL",
    "ByteState",
    "DescriptionState",
    "DriveCohort",
    "DriveEntry",
    "DriveOpenResult",
    "DrivePage",
    "DriveReadResult",
    "DriveRefusal",
    "DriveRefusalReason",
    "DriveVisionRef",
    "OpenedBlob",
]
