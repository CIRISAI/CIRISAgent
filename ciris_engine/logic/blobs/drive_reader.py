"""Read the node's drive in-process, as this node (CIRISClient FSD/MEDIA_EDGE.md §9).

RULING (product owner, 2026-10-01): the agent reads the drive **in-process,
using the node's own access through its content-KEM occurrence key** — not
through the HTTP drive routes (those require the owner's own undelegated
session) and not through a delegated read scope.

Every substrate call here is one CIRISServer v0.5.218 / CIRISEdge v38.1.0
make on the same path, through persist v52.0.1's PyO3 surface:

======================  ==========================================================
step                    substrate call (persist ``src/ffi/pyo3.rs`` @ v52.0.1)
======================  ==========================================================
viewer key              ``ciris_server.provision_node_identity`` result (the wire
                        identity, server ``node_key.rs:1390``), else
                        ``Engine.local_derived_key_id()`` — server
                        ``backend.rs:182-190`` ``content_occurrence_key_id``
owner identity          ``Engine.lookup_identity_for_occurrence_json(viewer)``
membership              ``Engine.list_{families,communities}_for_member_active_json``
gated listing           ``Engine.list_attestations(filter_json, cursor_json, limit,
                        caller_occurrence_key_id)`` (pyo3.rs:19686) — the SAME
                        ``build_caller_admission`` + ``CallerScope::Authenticated``
                        door edge ``files::in_room_with`` runs (files.rs:2118-2192)
room rule               edge ``files::belongs_to`` (files.rs:2275), mirrored below
byte state probe        ``Engine.read_blob_range_as`` past the end (server
                        ``drive.rs:1797`` ``probe``)
open                    ``Engine.read_blob_as(sha, viewer, aad_b64)`` (pyo3.rs:14195);
                        a chunk DAG reads back concatenated under 64 MiB
chunk-DAG size          ``Engine.open_sealed_manifest_json`` (edge ``dag_size``)
sealed descriptor       ``Engine.open_descriptor_for_blob(sha, viewer, sealed_b64,
                        caller_aad_b64)`` (pyo3.rs:14334; edge ``FileRow::describe``)
======================  ==========================================================

The AAD is edge's ``content_aad`` (``group_content/mod.rs`` @ v38.1.0): domain
``ciris.edge.blob.aad.v1\\0`` then length-prefixed author, signed instant
(persist ``render_signed_instant``: RFC 3339, UTC, milliseconds, ``Z``) and
content field. It is presented only on encrypted tiers, as edge does.

This module returns bytes ONLY inside :class:`OpenedBlob`, and the only path
from there to reasoning is :meth:`DriveReader.read_for_purpose`, which runs
``ciris_engine.logic.blobs.gate.admit_blob`` first. It never writes, never
widens a room, and never sends bytes off the node.
"""

import base64
import binascii
import hashlib
import importlib
import json
import logging
import re
import struct
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, List, Optional, Protocol, Set, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ciris_engine.schemas.services.drive import (
    BYTE_STATE_DETAIL,
    ByteState,
    DescriptionState,
    DriveCohort,
    DriveEntry,
    DriveOpenResult,
    DrivePage,
    DriveReadResult,
    DriveRefusal,
    DriveRefusalReason,
    DriveVisionRef,
    OpenedBlob,
)

logger = logging.getLogger(__name__)

# ── Constants, each with its source ─────────────────────────────────────────

#: edge `files.rs:66` `FILE_DIMENSION`.
FILE_DIMENSION = "file:v1"
#: edge `chat.rs:183` `FIELD_CONTENT` — the pointer's envelope member.
FIELD_CONTENT = "content"
#: edge `files.rs:69` `FIELD_FILENAME`.
FIELD_FILENAME = "filename"
#: edge `group_content/mod.rs` `AAD_DOMAIN`.
AAD_DOMAIN = b"ciris.edge.blob.aad.v1\x00"
#: edge `files.rs` / persist §12.4 whole-read cap (64 MiB).
WHOLE_READ_CAP_BYTES = 64 * 1024 * 1024
#: edge `files.rs:2028` `MAX_BACKING_PAGE` and `:2018` `MAX_LISTING_PAGES`.
MAX_BACKING_PAGE = 256
MAX_LISTING_PAGES = 64
#: A probe start no plaintext can reach (server `drive.rs:1808`).
_PAST_THE_END = 2**64 - 2

#: persist `cohort_scope` tokens (`federation/types.rs:2178-2184`).
_ROW_SCOPE_TOKEN = {
    DriveCohort.SELF: "self",
    DriveCohort.FAMILY: "family",
    DriveCohort.COMMUNITY: "community",
}
#: edge `ScopeRoom::cohort_target_field` (`scope_room.rs:169`): the envelope
#: member a family/community row names its room in. Self rows name none.
_COHORT_TARGET_FIELD = {
    DriveCohort.FAMILY: "family_key_id",
    DriveCohort.COMMUNITY: "community_key_id",
}

#: persist `BlobError::kind()` tokens (`federation/blobs.rs:4041`) → byte
#: state, as server `drive.rs:1731` `blob_state` maps the typed variants.
#: PyO3 raises them as the leading token of the message (`pyo3.rs:34217`).
_KIND_TO_STATE = {
    "blob_not_held": ByteState.NOT_FETCHED,
    "blob_not_granted": ByteState.NOT_GRANTED,
    "blob_not_party_to": ByteState.NOT_GRANTED,
    "blob_withdrawn": ByteState.WITHDRAWN,
    "blob_evicted": ByteState.EVICTED,
    "blob_seal_did_not_open": ByteState.SEAL_MISMATCH,
}
_RANGE_NOT_SATISFIABLE = "blob_range_not_satisfiable"
_KIND_RE = re.compile(r"^\s*(blob_[a-z_]+)")


class DriveEngine(Protocol):
    """The slice of persist's PyO3 `Engine` this reader calls (v52.0.1)."""

    def list_attestations(
        self,
        filter_json: str,
        cursor_json: Optional[str],
        limit: int,
        caller_occurrence_key_id: Optional[str],
    ) -> str: ...

    def read_blob_as(self, at_rest_sha256_hex: str, viewer_key_id: str, aad_b64: Optional[str] = None) -> str: ...

    def read_blob_range_as(
        self,
        at_rest_sha256_hex: str,
        viewer_key_id: str,
        start: int,
        end_inclusive: int,
        aad_b64: Optional[str] = None,
    ) -> str: ...

    def open_descriptor_for_blob(
        self,
        at_rest_sha256_hex: str,
        viewer_key_id: str,
        sealed_b64: str,
        caller_aad_b64: Optional[str] = None,
    ) -> str: ...

    def open_sealed_manifest_json(
        self, at_rest_sha256_hex: str, viewer_key_id: str, caller_aad_b64: Optional[str] = None
    ) -> str: ...

    def lookup_identity_for_occurrence_json(self, occurrence_key_id: str) -> Optional[str]: ...

    def list_families_for_member_active_json(self, member_identity_key_id: str) -> str: ...

    def list_communities_for_member_active_json(self, member_identity_key_id: str) -> str: ...

    def local_derived_key_id(self) -> str: ...


# ── The row, as edge reads it ────────────────────────────────────────────────


class _CryptoTier(str, Enum):
    """persist `cohort_scope::CryptoTier` (`types.rs:2415`, snake_case serde)."""

    INVISIBLE_ENCRYPTED = "invisible_encrypted"
    COMMUNITY_DEK = "community_dek"
    PLAINTEXT = "plaintext"


class _ContentField(str, Enum):
    """edge `ContentField` (`group_content/mod.rs:81`)."""

    BODY = "body"
    ATTACHMENT = "attachment"
    PREVIEW = "preview"


class _BlobPointer(BaseModel):
    """edge `BlobPointer` (`group_content/mod.rs:176`). Unknown members are
    ignored, as serde does, so a newer edge's additive member does not hide a file."""

    community_key_id: str
    tier: _CryptoTier = _CryptoTier.PLAINTEXT
    content_sha256: str
    content_field: _ContentField
    media_type: Optional[str] = None
    stream_id: Optional[str] = None
    codec: Optional[str] = None
    sealed_descriptor: Optional[str] = None
    size: Optional[int] = Field(None, ge=0)
    content_digest: Optional[str] = None

    model_config = ConfigDict(extra="ignore")


class _FileRow(BaseModel):
    """edge `FileRow` (`files.rs:1312`), recognised by `try_from_row` rules."""

    attestation_id: str
    author_key_id: str
    asserted_at: str
    filename: Optional[str]
    pointer: _BlobPointer

    model_config = ConfigDict(extra="forbid")


class _SealedDescription(BaseModel):
    """edge `SealedDescription` (`files.rs`, `deny_unknown_fields`)."""

    name: Optional[str] = None
    format: str
    codec: Optional[str] = None

    model_config = ConfigDict(extra="forbid")


class _Room(BaseModel):
    cohort: DriveCohort
    room_id: str

    model_config = ConfigDict(extra="forbid")


def _parse_instant(text: str) -> datetime:
    """Parse an RFC 3339 instant as chrono serialises it (any fraction length)."""
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", text.strip())
    if not m:
        raise ValueError(f"not an RFC 3339 instant: {text!r}")
    base = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    frac = m.group(2) or ""
    micros = int((frac + "000000")[:6])
    tz = m.group(3)
    offset = timedelta(0)
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        offset = sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[4:6]))
    return (base - offset).replace(tzinfo=timezone.utc) + timedelta(microseconds=micros)


def render_signed_instant(text: str) -> str:
    """persist `render_signed_instant` (`federation/admission.rs:5302`):
    truncate to milliseconds, RFC 3339, UTC, `Z`."""
    t = _parse_instant(text)
    return t.strftime("%Y-%m-%dT%H:%M:%S") + f".{t.microsecond // 1000:03d}Z"


def content_aad(author_key_id: str, asserted_at: str, field: str) -> bytes:
    """edge `content_aad` (`group_content/mod.rs`): the AAD a file was sealed under."""
    out = bytearray(AAD_DOMAIN)
    for part in (author_key_id.encode(), render_signed_instant(asserted_at).encode(), field.encode()):
        out += struct.pack(">I", len(part)) + part
    return bytes(out)


def _aad_b64(row: _FileRow) -> Optional[str]:
    """The row's AAD, base64 — `None` at the plaintext tier (persist refuses an
    AAD there; edge `persist_store.rs` `open`, server `drive.rs:1771` `aad_for`)."""
    if row.pointer.tier == _CryptoTier.PLAINTEXT:
        return None
    aad = content_aad(row.author_key_id, row.asserted_at, row.pointer.content_field.value)
    return base64.b64encode(aad).decode("ascii")


def _kind_of(exc: BaseException) -> str:
    m = _KIND_RE.match(str(exc))
    return m.group(1) if m else type(exc).__name__


def _state_of(exc: BaseException) -> ByteState:
    return _KIND_TO_STATE.get(_kind_of(exc), ByteState.UNOPENED)


def _refusal(reason: DriveRefusalReason, detail: str, state: Optional[ByteState] = None) -> DriveRefusal:
    return DriveRefusal(reason_id=reason, detail=detail, byte_state=state)


def _row_from_attestation(row: object) -> Optional[_FileRow]:
    """edge `FileRow::try_from_row` (`files.rs:1390`): dimension, pointer, and
    exactly one description (D4). Anything else is not a file to this reader."""
    if not isinstance(row, dict):
        return None
    env = row.get("attestation_envelope")
    if not isinstance(env, dict) or env.get("dimension") != FILE_DIMENSION:
        return None
    try:
        pointer = _BlobPointer.model_validate(env.get(FIELD_CONTENT))
    except ValidationError:
        return None
    filename = env.get(FIELD_FILENAME)
    if pointer.sealed_descriptor is not None:
        if pointer.media_type is not None or pointer.codec is not None or FIELD_FILENAME in env:
            logger.warning("drive: %s carries two descriptions — refused (CIRISEdge#698 D4)", row.get("attestation_id"))
            return None
    elif pointer.media_type is None:
        return None
    try:
        return _FileRow(
            attestation_id=str(row["attestation_id"]),
            author_key_id=str(row["attesting_key_id"]),
            asserted_at=str(row["asserted_at"]),
            filename=filename if isinstance(filename, str) else None,
            pointer=pointer,
        )
    except (KeyError, ValidationError):
        return None


def _belongs_to(room: _Room, row: object, file: _FileRow) -> bool:
    """edge `files::belongs_to` (`files.rs:2275`): the row's scope, then the
    room it names — a cohort-target member, or the pointer's owner slot for self."""
    if not isinstance(row, dict):
        return False
    if row.get("cohort_scope", "federation") != _ROW_SCOPE_TOKEN[room.cohort]:
        return False
    field = _COHORT_TARGET_FIELD.get(room.cohort)
    if field is None:
        return file.pointer.community_key_id == room.room_id
    env = row.get("attestation_envelope")
    return isinstance(env, dict) and env.get(field) == room.room_id


def _encode_cursor(cursor: object) -> Optional[str]:
    if cursor is None:
        return None
    return base64.urlsafe_b64encode(json.dumps(cursor, sort_keys=True).encode()).decode("ascii")


def _decode_cursor(token: Optional[str]) -> Tuple[bool, Optional[str]]:
    """(ok, persist cursor JSON). Only cursors persist handed back are accepted."""
    if not token:
        return True, None
    try:
        raw = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError):
        return False, None
    if not isinstance(raw, dict) or not {"version", "last_asserted_at", "last_attestation_id"} <= set(raw):
        return False, None
    return True, json.dumps(raw)


def _default_engine() -> Optional[DriveEngine]:
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    engine: Optional[DriveEngine] = get_persist_engine()
    return engine


def _default_viewer(engine: DriveEngine) -> Optional[str]:
    """server `backend.rs:182` `content_occurrence_key_id`: the wire (node)
    identity when this process provisioned one, else the engine's derived key."""
    try:
        from ciris_engine.logic.runtime.edge_runtime import get_node_key_id

        node = get_node_key_id()
    except Exception:  # edge runtime absent: fall through to the engine
        node = None
    if node:
        return node
    try:
        return str(engine.local_derived_key_id())
    except Exception as exc:
        logger.warning("drive: could not resolve this node's derived key id: %s", _kind_of(exc))
        return None


class DriveReader:
    """Lists and opens drive files as this node's content-KEM occurrence.

    Synchronous by design: every Engine call blocks (with the GIL released).
    Async callers run it in a worker thread.
    """

    def __init__(
        self,
        engine_provider: Callable[[], Optional[DriveEngine]] = _default_engine,
        viewer_provider: Callable[[DriveEngine], Optional[str]] = _default_viewer,
    ) -> None:
        self._engine_provider = engine_provider
        self._viewer_provider = viewer_provider

    # ── context ──────────────────────────────────────────────────────────────

    def _context(self) -> Tuple[Optional[DriveEngine], Optional[str], Optional[DriveRefusal]]:
        engine = self._engine_provider()
        if engine is None:
            return None, None, _refusal(DriveRefusalReason.ENGINE_UNAVAILABLE, "the node's store is not up yet")
        viewer = self._viewer_provider(engine)
        if not viewer:
            return None, None, _refusal(DriveRefusalReason.VIEWER_UNRESOLVED, "this node's content key is unknown")
        return engine, viewer, None

    def _owner_identity(self, engine: DriveEngine, viewer: str) -> Optional[str]:
        try:
            raw = engine.lookup_identity_for_occurrence_json(viewer)
        except Exception as exc:
            logger.warning("drive: occurrence lookup failed: %s", _kind_of(exc))
            return None
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        identity = parsed.get("identity_key_id") if isinstance(parsed, dict) else None
        return identity if isinstance(identity, str) and identity else None

    def _member_rooms(self, engine: DriveEngine, identity: str, cohort: DriveCohort) -> Optional[Set[str]]:
        try:
            if cohort is DriveCohort.FAMILY:
                rows = json.loads(engine.list_families_for_member_active_json(identity))
                key = "family_key_id"
            else:
                rows = json.loads(engine.list_communities_for_member_active_json(identity))
                key = "community_key_id"
        except Exception as exc:
            logger.warning("drive: membership read failed: %s", _kind_of(exc))
            return None
        return {str(r[key]) for r in rows if isinstance(r, dict) and r.get(key)}

    def _resolve_room(
        self, engine: DriveEngine, viewer: str, cohort: str, room_id: Optional[str]
    ) -> Tuple[Optional[_Room], Optional[DriveRefusal]]:
        """The room asked for, membership-checked (server `drive.rs:521`
        `require_cohort_member`). Scope never widens: a room the owner is not in
        is refused by name, never shown as empty."""
        try:
            kind = DriveCohort(cohort)
        except ValueError:
            return None, _refusal(DriveRefusalReason.UNKNOWN_COHORT, f"unknown cohort {cohort!r}")
        identity = self._owner_identity(engine, viewer)
        if identity is None:
            return None, _refusal(
                DriveRefusalReason.NOT_AN_OCCURRENCE,
                "this node is not yet a content-KEM occurrence of an owner, so no drive file is addressed "
                "to it; the node provisions that on its first drive write (this reader never writes)",
            )
        if kind is DriveCohort.SELF:
            if room_id and room_id != identity:
                return None, _refusal(DriveRefusalReason.NOT_A_MEMBER, "that is not this node's owner's self room")
            return _Room(cohort=kind, room_id=identity), None
        if not room_id:
            return None, _refusal(DriveRefusalReason.ROOM_ID_REQUIRED, f"a {kind.value} file needs its room_id")
        rooms = self._member_rooms(engine, identity, kind)
        if rooms is None:
            return None, _refusal(DriveRefusalReason.STORE_UNAVAILABLE, "membership could not be read")
        if room_id not in rooms:
            return None, _refusal(
                DriveRefusalReason.NOT_A_MEMBER,
                f"this node's owner is not a member of {kind.value} {room_id!r}",
            )
        return _Room(cohort=kind, room_id=room_id), None

    # ── gated listing ────────────────────────────────────────────────────────

    def _list_rows(
        self,
        engine: DriveEngine,
        viewer: str,
        room: _Room,
        limit: int,
        cursor_json: Optional[str],
        include_withdrawn: bool,
    ) -> Tuple[List[Tuple[object, _FileRow]], Optional[object]]:
        """edge `files::in_room_with` (`files.rs:2118`) over persist's gated door.
        Raises on a substrate fault; callers map it."""
        filt = {"cohort_scope": _ROW_SCOPE_TOKEN[room.cohort], "dimension_exact": FILE_DIMENSION}
        if include_withdrawn:
            filt["lifecycle"] = "IncludeWithdrawn"
        filter_json = json.dumps(filt)
        out: List[Tuple[object, _FileRow]] = []
        cursor: Optional[object] = json.loads(cursor_json) if cursor_json else None
        for _ in range(MAX_LISTING_PAGES):
            need = limit - len(out)
            if need <= 0:
                break
            page = json.loads(
                engine.list_attestations(
                    filter_json,
                    json.dumps(cursor) if cursor is not None else None,
                    min(need, MAX_BACKING_PAGE),
                    viewer,
                )
            )
            for row in page.get("items", []):
                file = _row_from_attestation(row)
                if file is not None and _belongs_to(room, row, file):
                    out.append((row, file))
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        return out, cursor

    def _live_ids(self, engine: DriveEngine, viewer: str, room: _Room) -> Optional[Set[str]]:
        """Every live row id in the room — persist's Live view IS the hide rule, so
        a row in the IncludeWithdrawn view and not here was retracted by a
        `withdraws`. None when the room is too large to scan within edge's bound."""
        rows, cursor = self._list_rows(
            engine, viewer, room, MAX_LISTING_PAGES * MAX_BACKING_PAGE, None, include_withdrawn=False
        )
        if cursor is not None:
            return None
        return {f.attestation_id for _, f in rows}

    # ── byte state and description ───────────────────────────────────────────

    def _probe(self, engine: DriveEngine, viewer: str, file: _FileRow) -> ByteState:
        """server `drive.rs:1797` `probe`: a range read past any end runs the tier
        gate, the withdrawal check and presence, and returns no bytes. From Python
        the refusal carries no size, so a chunk DAG declaring one is checked at its
        last byte too: mid-pull, only the manifest is held and that read fails."""
        aad = _aad_b64(file)
        sha = file.pointer.content_sha256
        try:
            engine.read_blob_range_as(sha, viewer, _PAST_THE_END, _PAST_THE_END, aad)
        except Exception as exc:
            if _kind_of(exc) != _RANGE_NOT_SATISFIABLE:
                return _state_of(exc)
        size = file.pointer.size
        if file.pointer.stream_id is not None and size:
            try:
                engine.read_blob_range_as(sha, viewer, size - 1, size - 1, aad)
            except Exception as exc:
                return ByteState.NOT_FETCHED if _kind_of(exc) == _RANGE_NOT_SATISFIABLE else _state_of(exc)
        return ByteState.HERE

    def _describe(
        self, engine: DriveEngine, viewer: str, file: _FileRow
    ) -> Tuple[Optional[str], Optional[str], DescriptionState]:
        """edge `FileRow::describe` (`files.rs:1759`). Any failure reads `sealed`
        (unknown), as the server's `describe` does — never a guessed name."""
        p = file.pointer
        if p.sealed_descriptor is None:
            return file.filename, p.media_type, DescriptionState.CLEAR
        try:
            raw = engine.open_descriptor_for_blob(p.content_sha256, viewer, p.sealed_descriptor, _aad_b64(file))
            opened = _SealedDescription.model_validate_json(base64.b64decode(raw))
        except Exception as exc:
            logger.debug("drive: descriptor of %s did not open: %s", file.attestation_id, _kind_of(exc))
            return None, None, DescriptionState.SEALED
        if opened.name == "":
            return None, None, DescriptionState.SEALED
        return opened.name, opened.format, DescriptionState.OPENED

    def _entry(
        self,
        engine: DriveEngine,
        viewer: str,
        room: _Room,
        file: _FileRow,
        withdrawn: Optional[bool],
    ) -> DriveEntry:
        state = ByteState.WITHDRAWN if withdrawn else self._probe(engine, viewer, file)
        if state is ByteState.HERE:
            filename, media_type, how = self._describe(engine, viewer, file)
        elif file.pointer.sealed_descriptor is None:
            filename, media_type, how = file.filename, file.pointer.media_type, DescriptionState.CLEAR
        else:
            filename, media_type, how = None, None, DescriptionState.SEALED
        p = file.pointer
        return DriveEntry(
            attestation_id=file.attestation_id,
            cohort=room.cohort,
            room_id=room.room_id,
            author_key_id=file.author_key_id,
            asserted_at=file.asserted_at,
            filename=filename,
            media_type=media_type,
            description=how,
            byte_state=state,
            byte_detail=BYTE_STATE_DETAIL[state],
            size=p.size,
            declared_plaintext_sha256=p.content_digest if p.tier != _CryptoTier.PLAINTEXT else None,
            chunked=p.stream_id is not None,
            withdrawn=withdrawn,
            copies_observable=False if room.cohort in (DriveCohort.SELF, DriveCohort.FAMILY) else None,
        )

    # ── public API ───────────────────────────────────────────────────────────

    def list_files(
        self,
        cohort: str = DriveCohort.SELF.value,
        room_id: Optional[str] = None,
        limit: int = 50,
        after: Optional[str] = None,
        include_withdrawn: bool = False,
    ) -> DrivePage:
        """A page of the room's files, newest first, as this node sees them."""
        engine, viewer, refused = self._context()
        fallback_cohort = DriveCohort.SELF
        try:
            fallback_cohort = DriveCohort(cohort)
        except ValueError:
            pass
        if refused is not None or engine is None or viewer is None:
            return DrivePage(cohort=fallback_cohort, room_id=room_id or "", refusal=refused)
        room, refused = self._resolve_room(engine, viewer, cohort, room_id)
        if refused is not None or room is None:
            return DrivePage(cohort=fallback_cohort, room_id=room_id or "", refusal=refused)
        ok, cursor_json = _decode_cursor(after)
        if not ok:
            return DrivePage(
                cohort=room.cohort,
                room_id=room.room_id,
                refusal=_refusal(DriveRefusalReason.BAD_CURSOR, "`after` is not a cursor this reader handed out"),
            )
        limit = max(1, min(int(limit), 500))
        try:
            rows, resume = self._list_rows(engine, viewer, room, limit, cursor_json, include_withdrawn)
            live = self._live_ids(engine, viewer, room) if include_withdrawn else None
        except Exception as exc:
            logger.warning("drive: listing failed: %s", _kind_of(exc))
            return DrivePage(
                cohort=room.cohort,
                room_id=room.room_id,
                refusal=_refusal(DriveRefusalReason.STORE_UNAVAILABLE, "the drive could not be listed right now"),
            )
        entries: List[DriveEntry] = []
        for _row, file in rows:
            withdrawn: Optional[bool] = False
            if include_withdrawn:
                withdrawn = None if live is None else file.attestation_id not in live
            entries.append(self._entry(engine, viewer, room, file, withdrawn))
        return DrivePage(cohort=room.cohort, room_id=room.room_id, entries=entries, resume=_encode_cursor(resume))

    def _find(
        self, engine: DriveEngine, viewer: str, room: _Room, attestation_id: str
    ) -> Tuple[Optional[_FileRow], bool]:
        """(row, withdrawn). Live view first; then the history view — a row only
        there was withdrawn (server `drive.rs:1315` `find_file`)."""
        for include_withdrawn in (False, True):
            rows, _ = self._list_rows(
                engine, viewer, room, MAX_LISTING_PAGES * MAX_BACKING_PAGE, None, include_withdrawn
            )
            for _row, file in rows:
                if file.attestation_id == attestation_id:
                    return file, include_withdrawn
        return None, False

    def _dag_size(self, engine: DriveEngine, viewer: str, file: _FileRow) -> Optional[int]:
        """edge `FileRow::dag_size`: the pointer's size, else a sealed DAG's manifest."""
        p = file.pointer
        if p.stream_id is None:
            return None
        if p.size is not None:
            return p.size
        if p.tier == _CryptoTier.PLAINTEXT:
            return None
        manifest = json.loads(engine.open_sealed_manifest_json(p.content_sha256, viewer, _aad_b64(file)))
        total = manifest.get("total_size") if isinstance(manifest, dict) else None
        return int(total) if isinstance(total, int) else None

    def open_file(
        self,
        attestation_id: str,
        cohort: str = DriveCohort.SELF.value,
        room_id: Optional[str] = None,
        max_bytes: int = WHOLE_READ_CAP_BYTES,
    ) -> DriveOpenResult:
        """Open one file's plaintext as this node.

        Order (CC 5.3.2.5): size before hash, then hash the PLAINTEXT. The
        at-rest sha addresses the sealed blob and is never compared with it.
        """
        engine, viewer, refused = self._context()
        if refused is not None or engine is None or viewer is None:
            return DriveOpenResult(refusal=refused)
        room, refused = self._resolve_room(engine, viewer, cohort, room_id)
        if refused is not None or room is None:
            return DriveOpenResult(refusal=refused)
        try:
            file, withdrawn = self._find(engine, viewer, room, attestation_id)
        except Exception as exc:
            logger.warning("drive: lookup failed: %s", _kind_of(exc))
            return DriveOpenResult(
                refusal=_refusal(DriveRefusalReason.STORE_UNAVAILABLE, "the drive could not be read right now")
            )
        if file is None:
            return DriveOpenResult(
                refusal=_refusal(DriveRefusalReason.NOT_IN_ROOM, f"no file {attestation_id!r} in this room")
            )
        entry = self._entry(engine, viewer, room, file, withdrawn)
        if entry.byte_state is not ByteState.HERE:
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(DriveRefusalReason.BYTES_NOT_HERE, entry.byte_detail, entry.byte_state),
            )
        cap = min(max_bytes, WHOLE_READ_CAP_BYTES)
        try:
            size = self._dag_size(engine, viewer, file)
        except Exception as exc:
            state = _state_of(exc)
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(DriveRefusalReason.BYTES_NOT_HERE, BYTE_STATE_DETAIL[state], state),
            )
        size = size if size is not None else file.pointer.size
        if size is not None and size > cap:
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(
                    DriveRefusalReason.TOO_LARGE,
                    f"the file is {size} bytes; a whole read here is capped at {cap}",
                ),
            )
        try:
            data = base64.b64decode(engine.read_blob_as(file.pointer.content_sha256, viewer, _aad_b64(file)))
        except Exception as exc:
            state = _state_of(exc)
            logger.info("drive: open of %s refused: %s", attestation_id, _kind_of(exc))
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(DriveRefusalReason.BYTES_NOT_HERE, BYTE_STATE_DETAIL[state], state),
            )
        declared = file.pointer.size
        if declared is not None and len(data) != declared:
            # Size before hash. A chunk DAG mid-pull reads as its manifest: still
            # arriving. An inline file of the wrong length disagrees with its row.
            state = ByteState.NOT_FETCHED if file.pointer.stream_id is not None else ByteState.SEAL_MISMATCH
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(DriveRefusalReason.BYTES_NOT_HERE, BYTE_STATE_DETAIL[state], state),
            )
        if declared is None and len(data) > cap:
            return DriveOpenResult(
                entry=entry,
                refusal=_refusal(DriveRefusalReason.TOO_LARGE, f"the file exceeds the {cap}-byte read cap"),
            )
        digest = hashlib.sha256(data).hexdigest()
        signed = file.pointer.content_digest if file.pointer.tier != _CryptoTier.PLAINTEXT else None
        matches: Optional[bool] = None
        if signed is not None:
            matches = signed.lower() == digest
            if not matches:
                return DriveOpenResult(
                    entry=entry,
                    refusal=_refusal(
                        DriveRefusalReason.BYTES_NOT_HERE,
                        BYTE_STATE_DETAIL[ByteState.SEAL_MISMATCH],
                        ByteState.SEAL_MISMATCH,
                    ),
                )
        filename, media_type, how = self._describe(engine, viewer, file)
        entry = entry.model_copy(update={"filename": filename, "media_type": media_type, "description": how})
        return DriveOpenResult(
            entry=entry,
            opened=OpenedBlob(
                attestation_id=file.attestation_id,
                data=data,
                plaintext_sha256=digest,
                size=len(data),
                declared_size=declared,
                digest_matches_author=matches,
                declared_media_type=media_type,
                declared_filename=filename,
                description=how,
            ),
        )

    def read_for_purpose(
        self,
        attestation_id: str,
        purpose: str,
        cohort: str = DriveCohort.SELF.value,
        room_id: Optional[str] = None,
    ) -> DriveReadResult:
        """Open a file and hand reasoning ONLY what the blob gate admits.

        The gate (``ciris_engine.logic.blobs.gate.admit_blob``) decides tier,
        sniffed-vs-declared type, caps, polyglots and the digest; this method
        never returns bytes, only the gate's admitted text or a reference.
        """
        try:
            # Lazy, and by name: the gate ships separately (another branch), and
            # nothing in this module may hand bytes onward without it.
            gate = importlib.import_module("ciris_engine.logic.blobs.gate")
        except ImportError:
            return DriveReadResult(
                purpose=purpose,
                refusal=_refusal(DriveRefusalReason.GATE_UNAVAILABLE, "the blob gate is not installed"),
            )
        resolved = _resolve_purpose(gate.BlobPurpose, purpose)
        if resolved is None:
            return DriveReadResult(
                purpose=purpose,
                refusal=_refusal(DriveRefusalReason.UNKNOWN_PURPOSE, f"unknown purpose {purpose!r}"),
            )
        result = self.open_file(attestation_id, cohort=cohort, room_id=room_id)
        if result.opened is None or result.entry is None:
            return DriveReadResult(entry=result.entry, purpose=purpose, refusal=result.refusal)
        opened = result.opened
        verdict = gate.admit_blob(
            opened.data,
            purpose=resolved,
            declared_media_type=opened.declared_media_type,
            declared_size=opened.declared_size,
            expected_sha256=opened.plaintext_sha256,
            require_digest=True,
        )
        tier = _token(getattr(verdict, "tier", None))
        sniffed = getattr(verdict, "sniffed_media_type", None)
        base = DriveReadResult(
            entry=result.entry,
            purpose=_token(resolved) or purpose,
            admitted=bool(getattr(verdict, "admitted", False)),
            tier=tier,
            sniffed_media_type=sniffed if isinstance(sniffed, str) else None,
        )
        if not base.admitted:
            return base.model_copy(
                update={
                    "refusal": _refusal(DriveRefusalReason.GATE_REFUSED, "the blob gate refused these bytes"),
                    "gate_reason_id": _token(getattr(verdict, "reason_id", None)),
                    "gate_detail": _token(getattr(verdict, "detail", None)),
                }
            )
        kind = (_token(resolved) or "").lower()
        text = getattr(verdict, "text", None)
        if "vision" in kind:
            return base.model_copy(
                update={
                    "vision_ref": DriveVisionRef(
                        attestation_id=opened.attestation_id,
                        cohort=result.entry.cohort,
                        room_id=result.entry.room_id,
                        plaintext_sha256=opened.plaintext_sha256,
                        media_type=base.sniffed_media_type or opened.declared_media_type or "",
                        size=opened.size,
                    )
                }
            )
        if isinstance(text, str):
            return base.model_copy(update={"text": text})
        if "document" in kind and base.sniffed_media_type:
            extracted = _extract_document_text(opened.data, base.sniffed_media_type)
            if extracted is not None:
                return base.model_copy(update={"text": extracted})
        return base.model_copy(
            update={
                "admitted": False,
                "refusal": _refusal(
                    DriveRefusalReason.NO_READABLE_FORM,
                    "the gate admitted the bytes but produced no readable form for this purpose",
                ),
            }
        )


def _token(value: object) -> Optional[str]:
    if value is None:
        return None
    inner = getattr(value, "value", value)
    return str(inner)


def _resolve_purpose(enum_cls: object, purpose: str) -> Optional[object]:
    """Accept a BlobPurpose member by value or by name (case-insensitive)."""
    members = getattr(enum_cls, "__members__", {})
    wanted = purpose.strip()
    for name, member in members.items():
        if name.lower() == wanted.lower() or str(getattr(member, "value", "")).lower() == wanted.lower():
            found: object = member
            return found
    return None


#: Sniffed media type → the existing parser's extension. Only reached after the
#: gate ADMITTED the bytes for DOCUMENT_TEXT_EXTRACTION.
_DOC_EXT = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}


def _extract_document_text(data: bytes, sniffed_media_type: str) -> Optional[str]:
    ext = _DOC_EXT.get(sniffed_media_type)
    if ext is None:
        return None
    from ciris_engine.logic.adapters.document_parser import DocumentParser

    parser = DocumentParser()
    if not parser.is_available():
        return None
    return parser._extract_text_sync(data, ext)


__all__ = [
    "AAD_DOMAIN",
    "DriveEngine",
    "DriveReader",
    "FILE_DIMENSION",
    "WHOLE_READ_CAP_BYTES",
    "content_aad",
    "render_signed_instant",
]
