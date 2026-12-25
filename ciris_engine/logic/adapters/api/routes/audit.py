"""
Audit service endpoints for CIRIS API v3 (Simplified).

Provides access to the immutable audit trail for system observability.
Simplified to 3 core endpoints: query, get specific entry, and export.
"""

import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from fastapi import APIRouter, HTTPException
from fastapi import Path as FastAPIPath
from fastapi import Query, Request
from pydantic import BaseModel, Field, field_serializer

from ciris_engine.constants import UTC_TIMEZONE_SUFFIX
from ciris_engine.logic.audit.row_integrity import RowVerdict, check_rows
from ciris_engine.logic.persistence.db.paging import next_page_cursor
from ciris_engine.logic.utils.jsondict_helpers import get_str, get_str_optional
from ciris_engine.protocols.services.graph.audit import AuditServiceProtocol
from ciris_engine.schemas.api.audit import AuditContext, EntryVerification
from ciris_engine.schemas.api.responses import ResponseMetadata, SuccessResponse
from ciris_engine.schemas.services.graph.audit import AuditQuery
from ciris_engine.schemas.services.nodes import AuditEntry

from ..constants import DESC_END_TIME, DESC_RESULTS_OFFSET, DESC_START_TIME, ERROR_AUDIT_SERVICE_NOT_AVAILABLE
from ._common import RESPONSES_404_500_503, RESPONSES_500_503, AuthAdminDep

router = APIRouter(prefix="/audit", tags=["audit"])

# Logger for chain integrity warnings
import logging

_audit_logger = logging.getLogger(__name__)


# Internal dataclass for audit entry merging
from dataclasses import dataclass


@dataclass
class _MergedAuditEntry:
    """Internal: Audit entry with source tracking during merge."""

    entry: "AuditEntryResponse"
    sources: List[str]


# Response schemas specific to API


class AuditEntryResponse(BaseModel):
    """Audit entry response with formatted fields."""

    id: str = Field(..., description="Audit entry ID")
    action: str = Field(..., description="Action performed")
    actor: str = Field(..., description="Who performed the action")
    timestamp: datetime = Field(..., description="When action occurred")
    context: AuditContext = Field(..., description="Action context")
    signature: Optional[str] = Field(None, description="Cryptographic signature")
    hash_chain: Optional[str] = Field(None, description="Previous hash for chain")
    storage_sources: List[str] = Field(default_factory=list, description="Storage locations: graph, jsonl, sqlite")
    integrity_valid: Optional[bool] = Field(
        None,
        description="true: this read checked the entry against the signed chain and it is intact; false: it is not, "
        "see integrity_warnings; null: not checked, as for an entry the chain does not hold",
    )
    integrity_warnings: List[str] = Field(default_factory=list, description="Integrity issues detected")

    @field_serializer("timestamp")
    def serialize_timestamp(self, timestamp: datetime, _info: Any) -> Optional[str]:
        return timestamp.isoformat() if timestamp else None


class AuditEntryDetailResponse(BaseModel):
    """Detailed audit entry with verification info."""

    entry: AuditEntryResponse = Field(..., description="The audit entry")
    verification: Optional[EntryVerification] = Field(None, description="Entry verification status")
    chain_position: Optional[int] = Field(None, description="Position in audit chain")
    next_entry_id: Optional[str] = Field(None, description="Next entry in chain")
    previous_entry_id: Optional[str] = Field(None, description="Previous entry in chain")
    integrity_checked: bool = Field(
        True,
        description="This agent checks entries against the signed chain, so `integrity_valid: true` means intact. "
        "Agents before 3.1.0 do not send it, and their `true` was never checked",
    )


class AuditEntriesResponse(BaseModel):
    """List of audit entries."""

    entries: List[AuditEntryResponse] = Field(..., description="Audit entries")
    total: int = Field(..., description="Total matching entries")
    offset: int = Field(0, description=DESC_RESULTS_OFFSET)
    limit: int = Field(100, description="Results limit")
    integrity_checked: bool = Field(
        True,
        description="This agent checks entries against the signed chain, so `integrity_valid: true` means intact. "
        "Agents before 3.1.0 do not send it, and their `true` was never checked",
    )


class AuditExportResponse(BaseModel):
    """Audit export response."""

    format: str = Field(..., description="Export format")
    total_entries: int = Field(..., description="Total entries exported")
    export_url: Optional[str] = Field(None, description="URL to download export")
    export_data: Optional[str] = Field(None, description="Inline export data for small exports")


# Helper functions


def _convert_audit_entry(entry: AuditEntry) -> AuditEntryResponse:
    """Convert AuditEntry to API response format."""
    # Convert context to AuditContext
    ctx = entry.context
    if hasattr(ctx, "model_dump"):
        # Convert AuditEntryContext to dict, then to AuditContext
        ctx_dict = ctx.model_dump()
        additional_data = ctx_dict.get("additional_data", {})

        # Extract outcome from additional_data (stored by audit service)
        outcome = additional_data.get("outcome") if additional_data else None
        # Also check for error field to determine outcome
        error = ctx_dict.get("error")
        if not outcome and error:
            outcome = "failure"
        elif not outcome:
            outcome = "success"

        context = AuditContext(
            entity_id=ctx_dict.get("entity_id"),
            entity_type=ctx_dict.get("entity_type"),
            operation=ctx_dict.get("operation") or ctx_dict.get("method_name"),
            description=ctx_dict.get("description"),
            request_id=ctx_dict.get("request_id"),
            correlation_id=ctx_dict.get("correlation_id"),
            user_id=ctx_dict.get("user_id"),
            ip_address=ctx_dict.get("ip_address"),
            user_agent=ctx_dict.get("user_agent"),
            result=ctx_dict.get("result"),
            error=error,
            outcome=outcome,
            metadata=additional_data,
        )
    else:
        # If it's not an AuditEntryContext, create a minimal AuditContext
        context = AuditContext(description=str(ctx) if ctx else None)

    return AuditEntryResponse(
        id=getattr(entry, "id", f"audit_{entry.timestamp.isoformat()}"),
        action=entry.action,
        actor=entry.actor,
        timestamp=entry.timestamp,
        context=context,
        signature=entry.signature,
        hash_chain=entry.hash_chain,
        storage_sources=["graph"],  # Graph entries come from graph by definition
    )


def _get_audit_service(request: Request) -> AuditServiceProtocol:
    """Get audit service from app state."""
    audit_service = getattr(request.app.state, "audit_service", None)
    if not audit_service:
        raise HTTPException(status_code=503, detail=ERROR_AUDIT_SERVICE_NOT_AVAILABLE)
    return audit_service  # type: ignore[no-any-return]


def _payload_actor(payload_str: object) -> str:
    """The `actor` the audit service wrote into a chain row's payload, or "" when it has none."""
    if not isinstance(payload_str, str) or not payload_str:
        return ""
    try:
        payload = json.loads(payload_str)
    except (ValueError, TypeError):
        return ""
    actor = payload.get("actor") if isinstance(payload, dict) else None
    return actor if isinstance(actor, str) else ""


def _persist_audit_row_to_legacy(row: dict[str, Any]) -> dict[str, object]:
    """Map a persist `cirislens_audit_log` row to the legacy `audit_log` row shape.

    Callers in this route assume the legacy column names. Persist uses
    slightly different field names + adds tenant_id / actor_id / etc.
    We project the persist row onto the legacy shape; `_row_digest` names
    the row's exact contents, for `_check_integrity`.
    """
    payload_str = row.get("payload", "")
    return {
        "event_id": row.get("entry_id", ""),
        "event_timestamp": row.get("recorded_at", ""),
        "event_type": row.get("action_type", "audit_event"),
        # persist sets actor_id to the SEALING engine's key, so it is the agent on every row. Who acted is the
        # payload's `actor` (written by the audit service); the subject is `subject_id`.
        "originator_id": _payload_actor(payload_str) or row.get("actor_id", ""),
        "sealed_by": row.get("actor_id", ""),
        "subject_id": row.get("subject_id", ""),
        "event_payload": payload_str,
        "sequence_number": row.get("sequence_number", 0),
        "previous_hash": row.get("prev_hash", ""),
        "entry_hash": row.get("entry_hash", ""),
        "signature": row.get("signature", ""),
        "signing_key_id": row.get("signing_key_id", ""),
        "_row_digest": hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest(),
    }


def _sync_query_sqlite_audit(
    db_path: str,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:
    """Query the audit chain via persist's `audit_list_entries` substrate.

    Post-A3 cutover (CIRISAgent#763 / 2.9.0 Phase 3a): the legacy
    `audit_log` table is empty on every 2.9.0 deployment because the
    write path routes through `cirislens_audit_log`. We read from
    persist's substrate so the API exposes the actual current chain.

    `db_path` is preserved in the signature for backward compatibility;
    persist owns the underlying file.
    """
    try:
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        if engine is None:
            return []

        # Build the persist AuditFilter. Tenant scoping is required by
        # AV-51; resolve the tenant via the SAME source as the audit WRITE
        # path (logic.audit.resolve_tenant_id, which prefers
        # CIRIS_AGENT_ID). Reading CIRIS_AGENT_TENANT here diverged from the
        # writer: with only CIRIS_AGENT_ID set (the common config) the reader
        # queried "agent-default" while entries were tagged with the
        # CIRIS_AGENT_ID tenant — so /v1/audit/entries returned an empty
        # trail even though entries existed.
        from ciris_engine.logic.audit import resolve_tenant_id

        tenant_id = resolve_tenant_id()
        filter_payload: dict[str, Any] = {"tenant_id": tenant_id}
        if start_time:
            filter_payload["recorded_after"] = start_time.isoformat()
        if end_time:
            filter_payload["recorded_before"] = end_time.isoformat()

        # Paginate forward; persist returns newest-first.
        legacy_rows: list[dict[str, object]] = []
        cursor_json: Optional[str] = None
        skipped = 0
        while len(legacy_rows) < limit:
            page_size = min(500, limit + offset)
            raw = engine.audit_list_entries(
                json.dumps(filter_payload), cursor_json, page_size
            )
            parsed = json.loads(raw) if isinstance(raw, (bytes, str)) else raw
            items = parsed.get("items", []) if isinstance(parsed, dict) else []
            if not items:
                break
            for row in items:
                if not isinstance(row, dict):
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                legacy_rows.append(_persist_audit_row_to_legacy(row))
                if len(legacy_rows) >= limit:
                    break
            next_cursor = next_page_cursor(parsed)
            if not next_cursor or len(items) < page_size:
                break
            cursor_json = next_cursor if isinstance(next_cursor, str) else json.dumps(next_cursor)
        return legacy_rows
    except Exception as e:
        _audit_logger.warning(
            "Failed to query persist audit chain via audit_list_entries: %s", e
        )
        return []


async def _query_sqlite_audit(
    db_path: str,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:  # SERIALIZATION BOUNDARY - SQLite database query results
    """Query SQLite audit database directly using async thread pool."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _sync_query_sqlite_audit, db_path, start_time, end_time, limit, offset)


def _sync_check_integrity(rows: list[dict[str, object]], entry_ids: set[str]) -> Dict[str, RowVerdict]:
    from ciris_engine.logic.audit import resolve_tenant_id
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    by_sequence = {n: r for r in rows if isinstance(n := r.get("sequence_number"), int) and n > 0}
    wanted = {n: str(r.get("_row_digest", "")) for n, r in by_sequence.items() if r.get("event_id") in entry_ids}
    engine = get_persist_engine() if wanted else None
    if engine is None:
        return {}
    verdicts = check_rows(engine, resolve_tenant_id(), wanted, by_sequence)
    return {str(by_sequence[n]["event_id"]): v for n, v in verdicts.items()}


async def _check_integrity(rows: list[dict[str, object]], entry_ids: Iterable[str]) -> Dict[str, RowVerdict]:
    """What the chain says about these entries. One it does not hold has no verdict: it is not checked."""
    try:
        return await asyncio.to_thread(_sync_check_integrity, rows, set(entry_ids))
    except Exception as e:
        _audit_logger.warning("audit entries not checked: %s: %s", type(e).__name__, e)
        return {}


def _normalize_timestamp_str(ts_str: str) -> str:
    """Normalize timestamp string to ISO format for consistent deduplication.

    SQLite uses: 2026-03-25T01:25:49.386438+00:00 (with T)
    JSONL uses:  2026-03-25 01:21:00.503015+00:00 (with space)

    Normalizes to ISO format with 'T' separator.
    """
    # Replace space with T for ISO format consistency
    return ts_str.replace(" ", "T")


# =============================================================================
# Helper functions for reducing cognitive complexity
# =============================================================================


def _entry_has_additional_metadata(entry: AuditEntry) -> bool:
    """Check if a graph entry has additional metadata worth merging.

    Graph entries may contain rich metadata from handlers (ponder_questions,
    tool_parameters, etc.) that SQLite entries don't have.
    """
    if not hasattr(entry, "context"):
        return False
    if not hasattr(entry.context, "additional_data"):
        return False
    return bool(entry.context.additional_data)


def _merge_graph_metadata_into_entry(merged_entry: _MergedAuditEntry, graph_ctx: Any) -> None:
    """Merge metadata from a graph entry into an existing merged entry.

    Copies keys from graph's additional_data that don't already exist
    in the merged entry's metadata.
    """
    if merged_entry.entry.context.metadata is None:
        merged_entry.entry.context.metadata = {}

    if hasattr(graph_ctx, "additional_data") and graph_ctx.additional_data:
        for key, value in graph_ctx.additional_data.items():
            if key not in merged_entry.entry.context.metadata:
                merged_entry.entry.context.metadata[key] = value


def _find_sqlite_entry_for_dedup_key(
    merged: Dict[str, _MergedAuditEntry], dedup_key: str
) -> Optional[_MergedAuditEntry]:
    """Find a SQLite entry in merged results that matches the given dedup key.

    Used to merge graph metadata into existing SQLite entries.
    """
    for merged_entry in merged.values():
        sqlite_dedup = (
            f"{_normalize_timestamp_str(merged_entry.entry.timestamp.isoformat())}_{merged_entry.entry.action}"
        )
        if sqlite_dedup == dedup_key:
            return merged_entry
    return None


def _infer_outcome_from_event(outcome: Optional[str], event_type: str) -> str:
    """Infer outcome from event type if not explicitly provided.

    Returns 'failure' if event_type contains 'fail' or 'error', otherwise 'success'.
    """
    if outcome:
        return outcome
    event_lower = event_type.lower()
    if "fail" in event_lower or "error" in event_lower:
        return "failure"
    return "success"


def _extract_handler_metadata(params: Dict[str, Any]) -> Dict[str, Any]:
    """Extract handler-specific metadata fields from parameters.

    Handles DEFER, TOOL, PONDER, SPEAK, TASK_COMPLETE, and REJECT parameters.
    Returns a flat dict of extracted metadata.
    """
    metadata: Dict[str, Any] = {}

    # DEFER params
    if "defer_reason" in params:
        metadata["defer_reason"] = params["defer_reason"]
    if "defer_until" in params:
        metadata["defer_until"] = params["defer_until"]

    # TOOL params
    if "tool_name" in params:
        metadata["tool_name"] = params["tool_name"]
    elif "name" in params:
        metadata["tool_name"] = params["name"]

    if "parameters" in params:
        tool_params = params["parameters"]
        metadata["tool_parameters"] = json.dumps(tool_params) if isinstance(tool_params, dict) else str(tool_params)

    # PONDER params
    if "ponder_questions" in params:
        metadata["ponder_questions"] = params["ponder_questions"]
    elif "questions" in params:
        metadata["ponder_questions"] = params["questions"]

    # SPEAK params
    if "content" in params:
        metadata["content"] = params["content"]

    # TASK_COMPLETE params
    if "completion_reason" in params:
        metadata["completion_reason"] = params["completion_reason"]

    # REJECT params
    if "reason" in params:
        metadata["reject_reason"] = params["reason"]

    return metadata


def _parse_event_payload_metadata(
    event_payload_str: Optional[str],
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Parse event payload JSON and extract metadata and description.

    Returns (metadata dict, description string).
    If parsing fails, returns empty metadata and the original string as description.
    """
    if not event_payload_str:
        return {}, None

    try:
        payload = json.loads(event_payload_str)
    except json.JSONDecodeError:
        return {}, event_payload_str

    if not isinstance(payload, dict):
        return {}, event_payload_str

    metadata: Dict[str, Any] = {}

    # Extract nested parameters
    params_str = payload.get("parameters", "{}")
    if isinstance(params_str, str):
        try:
            params = json.loads(params_str)
            if isinstance(params, dict):
                metadata.update(_extract_handler_metadata(params))
        except json.JSONDecodeError:
            pass

    # Extract direct payload fields
    for key in ["thought_id", "task_id", "handler_name", "action_type"]:
        if key in payload:
            metadata[key] = payload[key]

    # Build description from payload
    description = payload.get("action_type") or payload.get("handler_name") or event_payload_str

    return metadata, description


def _parse_jsonl_entry_timestamp(
    entry: dict[str, object],
) -> Optional[datetime]:  # SERIALIZATION BOUNDARY - JSONL raw entries
    """Parse timestamp from JSONL entry."""
    entry_time_str = get_str_optional(entry, "timestamp") or get_str_optional(entry, "event_timestamp")
    if entry_time_str:
        try:
            return datetime.fromisoformat(entry_time_str.replace("Z", UTC_TIMEZONE_SUFFIX).replace(" ", "T"))
        except ValueError:
            return None
    return None


def _entry_matches_time_filter(
    entry: dict[str, object],
    start_time: Optional[datetime],
    end_time: Optional[datetime],
) -> bool:  # SERIALIZATION BOUNDARY - JSONL raw entries
    """Check if entry matches time filter criteria."""
    if not (start_time or end_time):
        return True

    entry_time = _parse_jsonl_entry_timestamp(entry)
    if not entry_time:
        return True  # Include entries without valid timestamps

    if start_time and entry_time < start_time:
        return False
    if end_time and entry_time > end_time:
        return False

    return True


def _sync_query_jsonl_audit(
    jsonl_path: str,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:  # SERIALIZATION BOUNDARY - JSONL entries
    """Query JSONL audit file directly (synchronous version)."""
    if not Path(jsonl_path).exists():
        return []

    try:
        entries = []
        with open(jsonl_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        entry = json.loads(line)
                        if _entry_matches_time_filter(entry, start_time, end_time):
                            entries.append(entry)
                    except json.JSONDecodeError:
                        continue

        # Sort by timestamp (newest first) and apply pagination
        entries.sort(key=lambda x: x.get("timestamp") or x.get("event_timestamp") or "", reverse=True)
        return entries[offset : offset + limit]
    except Exception:
        return []


async def _query_jsonl_audit(
    jsonl_path: str,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, object]]:  # SERIALIZATION BOUNDARY - JSONL entries
    """Query JSONL audit file directly using async thread pool."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _sync_query_jsonl_audit, jsonl_path, start_time, end_time, limit, offset)


def _process_graph_entries(
    merged: Dict[str, _MergedAuditEntry], graph_entries: List[AuditEntry], seen_timestamps: set[str]
) -> None:
    """Process graph entries and add them to merged results.

    Graph entries contain the full handler action metadata (ponder_questions, tool_parameters, etc.)
    while SQLite entries may only have partial data. We merge graph data INTO existing SQLite
    entries rather than skipping graph entries entirely.
    """
    import logging

    logger = logging.getLogger(__name__)

    for entry in graph_entries:
        normalized_ts = _normalize_timestamp_str(entry.timestamp.isoformat())
        dedup_key = f"{normalized_ts}_{entry.action}"
        entry_id = getattr(entry, "id", f"audit_{entry.timestamp.isoformat()}_{entry.actor}")
        has_metadata = _entry_has_additional_metadata(entry)

        # The same entry in the chain: the graph node's id is "audit_" + the chain entry's id. Matched by id
        # first, because the timestamp key cannot match it: the chain stores the kind ("system_event") as its
        # event type and the graph the event's own name, so every such event was listed twice (0.6 run).
        chain_id = entry_id[len("audit_") :] if isinstance(entry_id, str) and entry_id.startswith("audit_") else None
        if chain_id and chain_id in merged:
            twin = merged[chain_id]
            if has_metadata:
                _merge_graph_metadata_into_entry(twin, entry.context)
            if "graph" not in twin.sources:
                twin.sources.append("graph")
            twin.entry.action = entry.action  # the event's own name, not the chain's kind
            continue

        if dedup_key in seen_timestamps:
            _handle_duplicate_graph_entry(merged, entry, dedup_key, has_metadata, logger)
            continue

        _add_new_graph_entry(merged, entry, entry_id, dedup_key, seen_timestamps, logger)


def _handle_duplicate_graph_entry(
    merged: Dict[str, _MergedAuditEntry],
    entry: AuditEntry,
    dedup_key: str,
    has_metadata: bool,
    logger: Any,
) -> None:
    """Handle a graph entry that duplicates an existing SQLite entry.

    If the graph entry has metadata, merge it into the existing SQLite entry.
    """
    if not has_metadata:
        return

    matched_entry = _find_sqlite_entry_for_dedup_key(merged, dedup_key)
    if matched_entry:
        _merge_graph_metadata_into_entry(matched_entry, entry.context)
        matched_entry.sources.append("graph")
    else:
        logger.warning(f"[AUDIT API] No matching SQLite entry found for dedup_key={dedup_key}")


def _add_new_graph_entry(
    merged: Dict[str, _MergedAuditEntry],
    entry: AuditEntry,
    entry_id: str,
    dedup_key: str,
    seen_timestamps: set[str],
    logger: Any,
) -> None:
    """Add a new graph entry to merged results."""
    logger.debug(f"[AUDIT API]   Adding new entry with id={entry_id}")
    if entry_id not in merged:
        merged[entry_id] = _MergedAuditEntry(entry=_convert_audit_entry(entry), sources=["graph"])
        seen_timestamps.add(dedup_key)
    else:
        merged[entry_id].sources.append("graph")


def _process_sqlite_entries(
    merged: Dict[str, _MergedAuditEntry],
    sqlite_entries: list[dict[str, object]],
    seen_timestamps: set[str],
    dedup_to_entry: Dict[str, str],
) -> None:  # SERIALIZATION BOUNDARY - SQLite query results
    """Process SQLite entries and add them to merged results.

    SQLite entries are the authoritative source with the hash chain.
    Track timestamps for deduplication with graph entries.
    """
    for sqlite_entry in sqlite_entries:
        entry_info = _extract_sqlite_entry_info(sqlite_entry)
        _track_sqlite_dedup_key(entry_info, seen_timestamps, dedup_to_entry)

        if entry_info["entry_id"] in merged:
            merged[entry_info["entry_id"]].sources.append("sqlite")
        else:
            _add_new_sqlite_entry(merged, sqlite_entry, entry_info)


def _extract_sqlite_entry_info(sqlite_entry: dict[str, object]) -> Dict[str, str]:
    """Extract basic info from a SQLite audit entry."""
    event_timestamp = get_str(sqlite_entry, "event_timestamp", "")
    originator_id = get_str(sqlite_entry, "originator_id", "unknown")
    event_type = get_str(sqlite_entry, "event_type", "unknown")
    entry_id = get_str_optional(sqlite_entry, "event_id") or f"audit_{event_timestamp}_{originator_id}"
    normalized_ts = _normalize_timestamp_str(event_timestamp)
    dedup_key = f"{normalized_ts}_{event_type}"

    return {
        "event_timestamp": event_timestamp,
        "originator_id": originator_id,
        "event_type": event_type,
        "entry_id": entry_id,
        "dedup_key": dedup_key,
    }


def _track_sqlite_dedup_key(
    entry_info: Dict[str, str], seen_timestamps: set[str], dedup_to_entry: Dict[str, str]
) -> None:
    """Track dedup key for later source merging with graph/jsonl entries."""
    seen_timestamps.add(entry_info["dedup_key"])
    dedup_to_entry[entry_info["dedup_key"]] = entry_info["entry_id"]


def _add_new_sqlite_entry(
    merged: Dict[str, _MergedAuditEntry], sqlite_entry: dict[str, object], entry_info: Dict[str, str]
) -> None:
    """Add a new SQLite entry to merged results."""
    timestamp = datetime.fromisoformat(entry_info["event_timestamp"].replace("Z", UTC_TIMEZONE_SUFFIX))
    outcome = _infer_outcome_from_event(get_str_optional(sqlite_entry, "outcome"), entry_info["event_type"])

    event_payload_str = get_str_optional(sqlite_entry, "event_payload")
    metadata, description = _parse_event_payload_metadata(event_payload_str)
    if description is None:
        description = event_payload_str

    context = AuditContext(
        description=description,
        entity_id=get_str_optional(sqlite_entry, "subject_id") or get_str_optional(sqlite_entry, "originator_id"),
        outcome=outcome,
        metadata=metadata if metadata else None,
    )

    merged[entry_info["entry_id"]] = _MergedAuditEntry(
        entry=AuditEntryResponse(
            id=entry_info["entry_id"],
            action=get_str(sqlite_entry, "event_type", "unknown"),
            actor=entry_info["originator_id"],
            timestamp=timestamp,
            context=context,
            signature=get_str_optional(sqlite_entry, "signature"),
            hash_chain=get_str_optional(sqlite_entry, "previous_hash"),
            storage_sources=["sqlite"],
        ),
        sources=["sqlite"],
    )


def _process_jsonl_entries(
    merged: Dict[str, _MergedAuditEntry],
    jsonl_entries: list[dict[str, object]],
    seen_timestamps: set[str],
    dedup_to_entry: Dict[str, str],
) -> None:  # SERIALIZATION BOUNDARY - JSONL raw entries
    """Process JSONL entries and add them to merged results.

    If entry already exists from SQLite/graph (by timestamp+action), just add 'jsonl' to sources.
    """
    for jsonl_entry in jsonl_entries:
        timestamp_str = get_str(jsonl_entry, "timestamp", "") or get_str(jsonl_entry, "event_timestamp", "")
        actor_str = get_str(jsonl_entry, "actor", "")
        action = get_str_optional(jsonl_entry, "action") or get_str(jsonl_entry, "event_type", "unknown")
        # The export writes AuditRequest, whose id is `entry_id`: the same id as the chain row (event_id), so the
        # twin is found by id and not by a timestamp the chain truncates and writes with another suffix.
        entry_id = (
            get_str_optional(jsonl_entry, "id")
            or get_str_optional(jsonl_entry, "entry_id")
            or f"audit_{timestamp_str}_{actor_str}"
        )
        if entry_id in merged:
            if "jsonl" not in merged[entry_id].sources:
                merged[entry_id].sources.append("jsonl")
            continue

        # Check timestamp-based deduplication - add source to existing entry
        # Normalize timestamp format for consistent matching with SQLite
        normalized_ts = _normalize_timestamp_str(timestamp_str)
        dedup_key = f"{normalized_ts}_{action}"
        if dedup_key in seen_timestamps:
            # Find the existing entry and add jsonl to its sources
            # First check dedup_to_entry (populated by SQLite entries)
            existing_entry_id = dedup_to_entry.get(dedup_key)
            if existing_entry_id and existing_entry_id in merged:
                if "jsonl" not in merged[existing_entry_id].sources:
                    merged[existing_entry_id].sources.append("jsonl")
            else:
                # dedup_to_entry may not have this key if entry came from graph
                # Search merged entries by matching dedup_key
                for merged_id, merged_entry in merged.items():
                    entry_dedup = f"{_normalize_timestamp_str(merged_entry.entry.timestamp.isoformat())}_{merged_entry.entry.action}"
                    if entry_dedup == dedup_key:
                        if "jsonl" not in merged_entry.sources:
                            merged_entry.sources.append("jsonl")
                        break
            continue

        if entry_id not in merged:
            # Convert JSONL entry to AuditEntryResponse format
            ts_str = get_str_optional(jsonl_entry, "timestamp") or get_str_optional(jsonl_entry, "event_timestamp")
            timestamp = (
                datetime.fromisoformat(ts_str.replace("Z", UTC_TIMEZONE_SUFFIX))
                if ts_str
                else datetime.now(timezone.utc)
            )

            description = get_str_optional(jsonl_entry, "description") or get_str_optional(jsonl_entry, "event_payload")
            # Extract outcome from JSONL entry
            outcome = get_str_optional(jsonl_entry, "outcome")
            if not outcome:
                # Try to infer from action or event_type
                action = get_str_optional(jsonl_entry, "action") or get_str(jsonl_entry, "event_type", "")
                if "fail" in action.lower() or "error" in action.lower():
                    outcome = "failure"
                else:
                    outcome = "success"
            context = AuditContext(description=description, outcome=outcome)

            merged[entry_id] = _MergedAuditEntry(
                entry=AuditEntryResponse(
                    id=entry_id,
                    action=get_str_optional(jsonl_entry, "action") or get_str(jsonl_entry, "event_type", "unknown"),
                    actor=get_str_optional(jsonl_entry, "actor") or get_str(jsonl_entry, "originator_id", "unknown"),
                    timestamp=timestamp,
                    context=context,
                    signature=get_str_optional(jsonl_entry, "signature"),
                    hash_chain=get_str_optional(jsonl_entry, "hash_chain")
                    or get_str_optional(jsonl_entry, "previous_hash"),
                    storage_sources=["jsonl"],
                ),
                sources=["jsonl"],
            )
        else:
            merged[entry_id].sources.append("jsonl")


async def _merge_audit_sources(
    graph_entries: List[AuditEntry],
    sqlite_entries: list[dict[str, object]],
    jsonl_entries: list[dict[str, object]],
) -> List[AuditEntryResponse]:  # SERIALIZATION BOUNDARY - Raw database results
    """Merge audit entries from all sources and track storage locations.

    Each event should appear ONCE with storage_sources showing which backends have it.
    SQLite entries are the authoritative source with the hash chain.
    Graph entries provide rich metadata (ponder_questions, tool_result, etc.).
    JSONL provides backup logging.
    """
    merged: Dict[str, _MergedAuditEntry] = {}  # Track entries by ID with their sources
    seen_timestamps: set[str] = set()  # Track timestamp+action for deduplication
    dedup_to_entry: Dict[str, str] = {}  # Map dedup_key -> entry_id for source tracking

    # Process SQLite entries FIRST (authoritative source with hash chain)
    _process_sqlite_entries(merged, sqlite_entries, seen_timestamps, dedup_to_entry)

    # Process graph entries - merge metadata into SQLite entries, add 'graph' source
    _process_graph_entries(merged, graph_entries, seen_timestamps)

    # Process JSONL - just add 'jsonl' source to existing entries
    _process_jsonl_entries(merged, jsonl_entries, seen_timestamps, dedup_to_entry)

    # Update storage_sources for all merged entries and build result
    result = []
    for entry_data in merged.values():
        entry_data.entry.storage_sources = sorted(entry_data.sources)
        result.append(entry_data.entry)

    # Sort by timestamp (newest first)
    result.sort(key=lambda x: x.timestamp, reverse=True)
    return result


def _entry_matches(
    entry: AuditEntryResponse,
    *,
    actor: Optional[str],
    event_type: Optional[str],
    entity_id: Optional[str],
    search: Optional[str],
    severity: Optional[str],
    outcome: Optional[str],
) -> bool:
    """Whether a merged entry passes the request's filters.

    The chain and file sources are read by time range only, so the filters are applied here, to every source alike.
    Before this, ``event_type`` and ``search`` returned the unfiltered list (0.6 end-to-end run). A chain entry's
    action is the stored kind ("system_event") and its event type, actor, severity and outcome sit in the
    description's JSON, so each filter looks at the entry's own member and at that text. The signature is not
    searched.
    """
    context = entry.context
    text = " ".join(
        str(v) for v in (entry.action, entry.actor, context.model_dump_json(exclude_none=True))
    ).lower()

    def named(member: str, value: str) -> bool:
        return f'"{member}":"{value.lower()}"' in text.replace('\\"', '"').replace('": "', '":"')

    if event_type and entry.action != event_type and not named("event_type", event_type):
        return False
    if actor and entry.actor != actor and not named("actor", actor):
        return False
    if entity_id and getattr(context, "entity_id", None) != entity_id and not named("entity_id", entity_id):
        return False
    if outcome and getattr(context, "outcome", None) != outcome and not named("outcome", outcome):
        return False
    if severity and not named("severity", severity):
        return False
    if search and search.lower() not in text:
        return False
    return True


# Endpoints


@router.get("/entries", responses=RESPONSES_500_503)
async def query_audit_entries(
    request: Request,
    auth: AuthAdminDep,
    # Time range filters
    start_time: Optional[datetime] = Query(None, description=DESC_START_TIME),
    end_time: Optional[datetime] = Query(None, description=DESC_END_TIME),
    # Entity filters
    actor: Optional[str] = Query(None, description="Filter by actor"),
    event_type: Optional[str] = Query(None, description="Filter by event type"),
    entity_id: Optional[str] = Query(None, description="Filter by entity ID"),
    # Search and additional filters
    search: Optional[str] = Query(None, description="Search in audit details"),
    severity: Optional[str] = Query(None, description="Filter by severity (info, warning, error)"),
    outcome: Optional[str] = Query(None, description="Filter by outcome (success, failure)"),
    # Pagination
    limit: int = Query(100, ge=1, le=1000, description="Maximum results"),
    offset: int = Query(0, ge=0, description=DESC_RESULTS_OFFSET),
) -> SuccessResponse[AuditEntriesResponse]:
    """
    Query audit entries with flexible filtering.

    Combines time-based queries, entity filtering, and text search into a single endpoint.
    Returns paginated results sorted by timestamp (newest first).

    Requires ADMIN role or higher: the trail is of everybody, and an entry holds the start of what the agent said.
    """
    audit_service = _get_audit_service(request)

    # Build unified query
    query = AuditQuery(
        start_time=start_time,
        end_time=end_time,
        actor=actor,
        event_type=event_type,
        entity_id=entity_id,
        search_text=search,
        severity=severity,
        outcome=outcome,
        limit=limit,
        offset=offset,
        order_by="timestamp",
        order_desc=True,
    )

    try:
        # Query all 3 audit sources concurrently

        # Query graph memory (existing functionality)
        graph_entries = await audit_service.query_audit_trail(query)

        # Get the proper data directory for SQLite path
        from ciris_engine.logic.utils.path_resolution import get_data_dir

        data_dir = get_data_dir()
        sqlite_path = str(data_dir / "ciris_audit.db")
        jsonl_path = str(data_dir / "audit_logs.jsonl")

        # Query SQLite database directly
        sqlite_task = _query_sqlite_audit(
            sqlite_path,
            start_time=start_time,
            end_time=end_time,
            limit=limit * 3,  # Get more to account for merging
            offset=0,  # We'll handle pagination after merging
        )

        # Query JSONL file directly
        jsonl_task = _query_jsonl_audit(
            jsonl_path,
            start_time=start_time,
            end_time=end_time,
            limit=limit * 3,  # Get more to account for merging
            offset=0,  # We'll handle pagination after merging
        )

        # Execute SQLite and JSONL queries concurrently
        sqlite_entries, jsonl_entries = await asyncio.gather(sqlite_task, jsonl_task)

        # Merge all sources and track storage locations
        response_entries = await _merge_audit_sources(graph_entries, sqlite_entries, jsonl_entries)
        response_entries = [
            e
            for e in response_entries
            if _entry_matches(
                e, actor=actor, event_type=event_type, entity_id=entity_id, search=search, severity=severity, outcome=outcome
            )
        ]

        # Apply final pagination after merging
        paginated_entries = response_entries[offset : offset + limit]
        total = len(response_entries)

        verdicts = await _check_integrity(sqlite_entries, (e.id for e in paginated_entries))
        for entry in paginated_entries:
            verdict = verdicts.get(entry.id)
            if verdict:
                entry.integrity_valid = verdict.intact
                entry.integrity_warnings = [verdict.reason] if verdict.reason else []

        return SuccessResponse(
            data=AuditEntriesResponse(entries=paginated_entries, total=total, offset=offset, limit=limit),
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _find_audit_entry(entries: List[Any], entry_id: str) -> Tuple[Optional[Any], int]:
    """Find audit entry by ID with fallback to generated ID pattern."""
    for i, entry in enumerate(entries):
        if hasattr(entry, "id") and entry.id == entry_id:
            return entry, i
        # Also check if entry_id matches a generated ID pattern
        elif hasattr(entry, "timestamp") and hasattr(entry, "actor"):
            generated_id = f"audit_{entry.timestamp.strftime('%Y%m%d_%H%M%S')}_{entry.actor}"
            if generated_id == entry_id:
                return entry, i
    return None, -1


def _build_verification_info(verdict: Optional[RowVerdict]) -> EntryVerification:
    """What the chain says about one entry; the chain checks hash, link and signature under one answer."""
    intact = verdict.intact if verdict else None
    return EntryVerification(
        signature_valid=intact,
        hash_chain_valid=intact,
        verified_at=datetime.now(timezone.utc) if intact is not None else None,
        verifier="system",
        algorithm="sha256",
        previous_hash_match=intact,
    )


def _add_chain_navigation(response: AuditEntryDetailResponse, entries: List[Any], entry_index: int) -> None:
    """Add chain position and navigation links to response."""
    response.chain_position = entry_index

    if entry_index > 0:
        prev_entry = entries[entry_index - 1]
        response.previous_entry_id = getattr(
            prev_entry, "id", f"audit_{prev_entry.timestamp.strftime('%Y%m%d_%H%M%S')}_{prev_entry.actor}"
        )

    if entry_index < len(entries) - 1:
        next_entry = entries[entry_index + 1]
        response.next_entry_id = getattr(
            next_entry, "id", f"audit_{next_entry.timestamp.strftime('%Y%m%d_%H%M%S')}_{next_entry.actor}"
        )


@router.get("/entries/{entry_id}", responses=RESPONSES_404_500_503)
async def get_audit_entry(
    request: Request,
    auth: AuthAdminDep,
    entry_id: str = FastAPIPath(..., description="Audit entry ID"),
    verify: bool = Query(False, description="Include verification information"),
) -> SuccessResponse[AuditEntryDetailResponse]:
    """
    Get specific audit entry by ID with optional verification.

    Returns the audit entry and optionally includes:
    - Verification status of the entry's signature and hash
    - Position in the audit chain
    - Links to previous and next entries

    Requires ADMIN role or higher: the trail is of everybody, and an entry holds the start of what the agent said.
    """
    audit_service = _get_audit_service(request)

    try:
        # Get recent entries to search within
        query = AuditQuery(limit=1000, order_by="timestamp", order_desc=True)
        entries = await audit_service.query_audit_trail(query)

        # Find the target entry
        target_entry, entry_index = _find_audit_entry(entries, entry_id)
        if not target_entry:
            raise HTTPException(status_code=404, detail=f"Audit entry '{entry_id}' not found")

        # Build base response
        response = AuditEntryDetailResponse(entry=_convert_audit_entry(target_entry))

        # Add verification info if requested
        if verify:
            rows = await _query_sqlite_audit("", limit=1000)
            verdict = (await _check_integrity(rows, [response.entry.id])).get(response.entry.id)
            response.verification = _build_verification_info(verdict)
            if verdict:
                response.entry.integrity_valid = verdict.intact
                response.entry.integrity_warnings = [verdict.reason] if verdict.reason else []
            _add_chain_navigation(response, entries, entry_index)

        return SuccessResponse(
            data=response,
            metadata=ResponseMetadata(
                timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
            ),
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/search", responses=RESPONSES_500_503)
async def search_audit_trails(
    request: Request,
    auth: AuthAdminDep,
    search_text: Optional[str] = Query(None, description="Text to search for"),
    entity_id: Optional[str] = Query(None, description="Filter by entity ID"),
    severity: Optional[str] = Query(None, description="Filter by severity"),
    outcome: Optional[str] = Query(None, description="Filter by outcome"),
    limit: int = Query(100, ge=1, le=1000, description="Maximum results"),
    offset: int = Query(0, ge=0, description=DESC_RESULTS_OFFSET),
) -> SuccessResponse[AuditEntriesResponse]:
    """
    Search audit trails with text search and filters.

    This is a convenience endpoint that focuses on search functionality.
    For more complex queries, use the /entries endpoint.

    Requires ADMIN role or higher: the trail is of everybody, and an entry holds the start of what the agent said.
    """
    # Delegate to the main query endpoint logic
    return await query_audit_entries(
        request=request,
        auth=auth,
        start_time=None,
        end_time=None,
        actor=None,
        event_type=None,
        entity_id=entity_id,
        search=search_text,
        severity=severity,
        outcome=outcome,
        limit=limit,
        offset=offset,
    )


@router.post("/verify/{entry_id}", responses=RESPONSES_500_503)
async def verify_audit_entry(
    request: Request,
    auth: AuthAdminDep,
    entry_id: str = FastAPIPath(..., description="Audit entry ID to verify"),
) -> SuccessResponse[EntryVerification]:
    """
    Check one audit entry against the signed chain: its hash, its signature and its link to the entry before it.

    Every answer is null when the entry was not checked: only the chain can vouch for an entry, so one it does not
    hold, or one older than the newest 1000, is "not checked", never intact.

    Requires ADMIN role or higher.
    """
    try:
        rows = await _query_sqlite_audit("", limit=1000)
        verdict = (await _check_integrity(rows, [entry_id])).get(entry_id)
        return SuccessResponse(data=_build_verification_info(verdict))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/export", responses=RESPONSES_500_503)
async def export_audit_data(
    request: Request,
    auth: AuthAdminDep,
    start_date: Optional[datetime] = Query(None, description="Export start date"),
    end_date: Optional[datetime] = Query(None, description="Export end date"),
    format: str = Query("jsonl", pattern="^(json|jsonl|csv)$", description="Export format"),
    include_verification: bool = Query(False, description="Include verification data in export"),
) -> SuccessResponse[AuditExportResponse]:
    """
    Export audit data for compliance and analysis.

    Exports audit entries in the specified format. For small datasets (< 1000 entries),
    data is returned inline. For larger datasets, a download URL is provided.

    Formats:
    - **jsonl**: JSON Lines format (one entry per line)
    - **json**: Standard JSON array
    - **csv**: CSV format with standard audit fields

    Requires ADMIN role or higher.
    """
    audit_service = _get_audit_service(request)

    try:
        # Export data
        export_data = await audit_service.export_audit_data(start_time=start_date, end_time=end_date, format=format)

        # Add verification data if requested
        if include_verification and format == "jsonl":
            # Get verification report
            verification_report = await audit_service.get_verification_report()
            # Append verification summary to export
            verification_summary = {
                "_verification": {
                    "verified": verification_report.verified,
                    "total_entries": verification_report.total_entries,
                    "valid_entries": verification_report.valid_entries,
                    "chain_intact": verification_report.chain_intact,
                    "verification_timestamp": verification_report.verification_completed.isoformat(),
                }
            }
            export_data += "\n" + json.dumps(verification_summary)

        # Count entries for response
        lines = export_data.split("\n")
        total_entries = len([l for l in lines if l.strip() and not l.startswith('{"_verification"')])

        if total_entries > 1000:
            # For large exports, would typically upload to storage
            # In production, this would upload to S3/cloud storage and return a signed URL
            return SuccessResponse(
                data=AuditExportResponse(
                    format=format,
                    total_entries=total_entries,
                    export_url=f"/v1/audit/export/download/{format}",  # Placeholder URL
                    export_data=None,
                ),
                metadata=ResponseMetadata(
                    timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
                ),
            )
        else:
            return SuccessResponse(
                data=AuditExportResponse(
                    format=format, total_entries=total_entries, export_url=None, export_data=export_data
                ),
                metadata=ResponseMetadata(
                    timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0
                ),
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
