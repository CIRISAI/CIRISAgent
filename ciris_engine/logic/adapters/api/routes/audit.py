"""The audit trail: its entries, one of them, whether one is intact, and all of them as one text.

Everything here takes the ADMIN role: the trail is of everybody, and an entry holds the start of what the agent said.
How an entry is read from the store is in `ciris_engine.logic.audit.trail`.
"""

import asyncio
import csv
import io
import json
import uuid
from datetime import datetime, timezone
from itertools import islice
from typing import List, Optional, Tuple

from fastapi import APIRouter, HTTPException
from fastapi import Path as FastAPIPath
from fastapi import Query, Request

from ciris_engine.logic.audit import trail
from ciris_engine.protocols.services.graph.audit import AuditServiceProtocol
from ciris_engine.schemas.api.audit import (
    AuditEntriesResponse,
    AuditEntryDetailResponse,
    AuditEntryResponse,
    AuditExportResponse,
    EntryVerification,
)
from ciris_engine.schemas.api.responses import ResponseMetadata, SuccessResponse
from ciris_engine.schemas.services.graph.audit import AuditQuery

from ..constants import DESC_END_TIME, DESC_RESULTS_OFFSET, DESC_START_TIME, ERROR_AUDIT_SERVICE_NOT_AVAILABLE
from ._common import RESPONSES_404_500_503, RESPONSES_500_503, AuthAdminDep

router = APIRouter(prefix="/audit", tags=["audit"])

#: How far back one entry is looked for.
_LOOKED_THROUGH = 1000
#: The most entries in one export; ask by dates for the others.
_MOST_EXPORTED = 10_000


def _metadata() -> ResponseMetadata:
    return ResponseMetadata(timestamp=datetime.now(timezone.utc), request_id=str(uuid.uuid4()), duration_ms=0)


def _get_audit_service(request: Request) -> AuditServiceProtocol:
    """Get audit service from app state."""
    audit_service = getattr(request.app.state, "audit_service", None)
    if not audit_service:
        raise HTTPException(status_code=503, detail=ERROR_AUDIT_SERVICE_NOT_AVAILABLE)
    return audit_service  # type: ignore[no-any-return]


def _checked(query: AuditQuery) -> trail.Page:
    page = trail.read(query)
    trail.say_what_is_intact(page)
    return page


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
    severity: Optional[str] = Query(None, description="Filter by severity"),
    outcome: Optional[str] = Query(None, description="Filter by outcome (success, failure)"),
    # Pagination
    limit: int = Query(100, ge=1, le=1000, description="Maximum results"),
    offset: int = Query(0, ge=0, description=DESC_RESULTS_OFFSET),
) -> SuccessResponse[AuditEntriesResponse]:
    """
    Query audit entries, newest first, by time, by what they name and by text.

    With a filter the newest 5000 entries of the time asked for are looked through. Requires ADMIN role or higher.
    """
    _get_audit_service(request)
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
    )
    page = await asyncio.to_thread(_checked, query)
    return SuccessResponse(
        data=AuditEntriesResponse(entries=page.entries, total=page.total, offset=offset, limit=limit),
        metadata=_metadata(),
    )


def _one(entry_id: str) -> Optional[AuditEntryDetailResponse]:
    """An entry with its place in the chain, and what the chain says about it."""
    page = trail.read(AuditQuery(limit=_LOOKED_THROUGH))
    for number, entry in zip(page.rows, page.entries):
        if entry.id == entry_id:
            trail.say_what_is_intact(trail.Page([entry], 1, {number: page.rows[number]}))
            beside = {n: page.rows[n]["entry_id"] for n in (number - 1, number + 1) if n in page.rows}
            return AuditEntryDetailResponse(
                entry=entry,
                chain_position=number,
                previous_entry_id=beside.get(number - 1),
                next_entry_id=beside.get(number + 1),
            )
    return None


def _verification(intact: Optional[bool]) -> EntryVerification:
    """What the chain says about one entry; it checks hash, link and signature under one answer. None: not checked."""
    return EntryVerification(
        signature_valid=intact,
        hash_chain_valid=intact,
        verified_at=datetime.now(timezone.utc) if intact is not None else None,
        verifier="system",
        algorithm="sha256",
        previous_hash_match=intact,
    )


@router.get("/entries/{entry_id}", responses=RESPONSES_404_500_503)
async def get_audit_entry(
    request: Request,
    auth: AuthAdminDep,
    entry_id: str = FastAPIPath(..., description="Audit entry ID"),
    verify: bool = Query(False, description="Include verification information"),
) -> SuccessResponse[AuditEntryDetailResponse]:
    """
    One of the newest 1000 entries, with its place in the chain and the ones before and after it.

    Requires ADMIN role or higher.
    """
    _get_audit_service(request)
    found = await asyncio.to_thread(_one, entry_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Audit entry '{entry_id}' not found")
    if verify:
        found.verification = _verification(found.entry.integrity_valid)
    return SuccessResponse(data=found, metadata=_metadata())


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
    Search the trail by text. The same as `GET /entries`, which also takes times, an actor and an event type.

    Requires ADMIN role or higher.
    """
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

    Every answer is null when the entry was not checked, as for one the chain does not hold among its newest 1000.

    Requires ADMIN role or higher.
    """
    found = await asyncio.to_thread(_one, entry_id)
    return SuccessResponse(data=_verification(found.entry.integrity_valid if found else None), metadata=_metadata())


def _as_text(entries: List[AuditEntryResponse], format: str) -> str:
    """The entries as JSON, as a line of JSON each, or as a table."""
    if format == "json":
        return json.dumps([entry.model_dump(mode="json") for entry in entries])
    if format == "jsonl":
        return "\n".join(entry.model_dump_json() for entry in entries)
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(
        ["id", "timestamp", "action", "actor", "entity_id", "outcome", "details", "signature", "hash_chain"]
    )
    for e in entries:
        details = json.dumps(e.context.metadata, sort_keys=True)
        writer.writerow(
            [e.id, e.timestamp.isoformat(), e.action, e.actor, e.context.entity_id, e.context.outcome, details]
            + [e.signature, e.hash_chain]
        )
    return table.getvalue()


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
    The newest 10,000 entries of the time asked for, as one text in the answer.

    Formats: **jsonl** (an entry on each line), **json** (an array) and **csv**. With `include_verification` a jsonl
    export ends with a line on the whole chain.

    Requires ADMIN role or higher.
    """
    audit_service = _get_audit_service(request)
    asked = AuditQuery(start_time=start_date, end_time=end_date)

    def export() -> Tuple[int, str]:
        entries = [entry for _, entry in islice(trail.walk(asked), _MOST_EXPORTED)]
        return len(entries), _as_text(entries, format)

    count, text = await asyncio.to_thread(export)
    if include_verification and format == "jsonl":
        report = await audit_service.verify_audit_integrity()
        text += "\n" + json.dumps({"_verification": report.model_dump(mode="json")})
    return SuccessResponse(
        data=AuditExportResponse(format=format, total_entries=count, export_data=text), metadata=_metadata()
    )
