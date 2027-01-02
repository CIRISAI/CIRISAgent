"""The audit service: what the agent did, written once, in the signed chain of its store.

Persist keeps the chain. It says where the next entry goes, hashes and signs it, and checks the whole. This service
writes what happened and reads it back; the reading is in `ciris_engine.logic.audit.trail`.
"""

import asyncio
import base64
import json
import logging
import secrets
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union
from uuid import uuid4

from ciris_engine.logic.audit import resolve_tenant_id as _audit_tenant_id
from ciris_engine.logic.audit import trail
from ciris_engine.logic.buses.memory_bus import MemoryBus
from ciris_engine.logic.services.base_graph_service import BaseGraphService
from ciris_engine.protocols.infrastructure.base import RegistryAwareServiceProtocol, ServiceRegistryProtocol
from ciris_engine.protocols.services import AuditService as AuditServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.api.audit import AuditEntryResponse
from ciris_engine.schemas.audit.core import AuditLogEntry, EventPayload, chain_kind
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.runtime.audit import AuditActionContext, AuditRequest
from ciris_engine.schemas.runtime.enums import HandlerActionType, ServiceType
from ciris_engine.schemas.services.graph.audit import AuditEventData, AuditQuery, VerificationReport
from ciris_engine.schemas.services.graph_core import GraphScope
from ciris_engine.schemas.services.nodes import AuditEntry, AuditEntryContext
from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.logic.registries.base import ServiceRegistry

logger = logging.getLogger(__name__)

# Persist seals the entries (engine.audit_seal_entry, one composite signature), so the one failure worth another try
# is a chain position that moved on meanwhile ("sequence gap").
_AUDIT_SIGN_MAX_RETRIES = 3


def _next_chain_position(engine: Any, tenant_id: str) -> Tuple[int, str]:
    """Where the next audit entry goes: ``(sequence_number, prev_hash)``, from persist.

    THE ONE PLACE that reads ``engine.audit_next_chain_position(tenant)``: a JSON string
    ``{"next_sequence_number": <int>, "prev_hash": "<64 hex>"}``; a new tenant gets 1 and 64 zeros (Persist,
    2026-12-04). Anything else raises, and the entry is not recorded: a guessed position would fork the chain.

    The hash is RETURNED AS BASE64 of its 32 bytes: that is how an ``AuditEntry`` carries ``prev_hash`` (and
    ``entry_hash``), and ``audit_seal_entry`` refuses the hex form with ``audit_invalid_argument`` (ciris-server
    0.6.0 candidate, real engine, 2026-12-04).
    """
    read = getattr(engine, "audit_next_chain_position", None)
    if read is None:
        raise RuntimeError(
            "the substrate exposes no audit chain position (audit_next_chain_position); the entry was NOT recorded"
        )
    raw = read(tenant_id)
    try:
        answer = json.loads(raw) if isinstance(raw, (bytes, str)) else None
    except ValueError:
        answer = None
    sequence = answer.get("next_sequence_number") if isinstance(answer, dict) else None
    prev_hash = answer.get("prev_hash") if isinstance(answer, dict) else None
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1 or not isinstance(prev_hash, str):
        raise RuntimeError(
            f"audit_next_chain_position returned {raw!r}, not next_sequence_number and prev_hash; "
            "the entry was NOT recorded"
        )
    try:
        prev_bytes = bytes.fromhex(prev_hash)
    except ValueError:
        prev_bytes = b""
    if len(prev_bytes) != 32:
        raise RuntimeError(
            f"audit_next_chain_position returned prev_hash {prev_hash!r}, not 64 hex characters; "
            "the entry was NOT recorded"
        )
    return sequence, base64.b64encode(prev_bytes).decode("ascii")


class GraphAuditService(BaseGraphService, AuditServiceProtocol, RegistryAwareServiceProtocol):
    """Writes what the agent did into the signed chain, and reads it back."""

    def __init__(
        self,
        memory_bus: Optional[MemoryBus] = None,
        time_service: Optional[TimeServiceProtocol] = None,
    ) -> None:
        if not time_service:
            raise RuntimeError("CRITICAL: TimeService is required for GraphAuditService")
        super().__init__(memory_bus=memory_bus, time_service=time_service, version="2.0.0")
        self._clock = time_service
        self._service_registry: Optional[ServiceRegistryProtocol] = None
        self._start_time: Optional[datetime] = None
        self._written = 0
        self._about_compliance = 0
        # One entry at a time: the chain's next position is the one after the last.
        self._hash_chain_lock = asyncio.Lock()

    async def attach_registry(self, registry: "ServiceRegistryProtocol") -> None:
        """The registry, and by it the memory bus."""
        self._service_registry = registry
        if not self._memory_bus:
            try:
                self._memory_bus = MemoryBus(registry, self._clock)
            except Exception as e:
                logger.error(f"Failed to initialize memory bus: {e}")

    async def start(self) -> None:
        """Nothing to open: the chain, its keys and its state are persist's."""
        self._started = True
        self._start_time = self._clock.now()
        logger.info("Audit service started: every entry goes into the signed chain")

    async def stop(self) -> None:
        """The last entry of this run says that it ends."""
        shutdown = EventPayload(action="shutdown", service_name="audit_service", user_id="system", result="success")
        try:
            await self.log_event("audit_service_shutdown", shutdown)
        except Exception as e:
            logger.warning(f"Failed to log shutdown event: {e}")
        self._started = False
        logger.info("Audit service stopped")

    # ========== Writing ==========

    async def log_action(
        self, action_type: HandlerActionType, context: AuditActionContext, outcome: Optional[str] = None
    ) -> AuditEntryResult:
        """Write down what a handler did. Raises when the entry could not be written."""
        entry = AuditRequest(
            entry_id=str(uuid4()),
            timestamp=self._clock.now(),
            entity_id=context.thought_id,
            event_type=action_type.value,
            actor=context.handler_name or "system",
            details={
                "action_type": action_type.value,
                "thought_id": context.thought_id,
                "task_id": context.task_id,
                "handler_name": context.handler_name,
                "parameters": json.dumps(context.parameters),
            },
            outcome=outcome,
        )
        return await self._write(entry, action_type)

    async def log_event(self, event_type: str, event_data: "EventPayload", **kwargs: object) -> AuditEntryResult:
        """Log a general event.

        Args:
            event_type: Type of event being logged
            event_data: Event data as EventPayload object

        Returns:
            AuditEntryResult with entry_id and hash chain data (if enabled)
        """

        # An AuditEventData is written as the caller gave it. It used to be rebuilt from members it does not
        # have (user_id, service_name, result, error), so every such entry was signed with actor "system",
        # entity "unknown", reason "event_logged" and no metadata: the owner's stop and resume named nobody
        # (0.6 end-to-end run). Any other payload is converted as before.
        if isinstance(event_data, AuditEventData):
            audit_data = event_data
        else:
            audit_data = AuditEventData(
                entity_id=str(getattr(event_data, "user_id", "unknown")),
                actor=str(getattr(event_data, "service_name", "system")),
                outcome=str(getattr(event_data, "result", "success")),
                severity="info",
                action=str(getattr(event_data, "action", event_type)),
                resource=str(getattr(event_data, "service_name", event_type)),
                reason=str(getattr(event_data, "error", "event_logged") or "event_logged"),
                metadata={},
            )
        try:
            # Create audit entry with string-only details
            details_dict = {}
            for key, value in audit_data.model_dump().items():
                if value is None:
                    continue
                if isinstance(value, str):
                    details_dict[key] = value
                elif isinstance(value, (dict, list)):
                    details_dict[key] = json.dumps(value, sort_keys=True, default=str)
                else:
                    details_dict[key] = str(value)

            entry = AuditRequest(
                entry_id=str(uuid4()),
                timestamp=self._clock.now(),
                entity_id=audit_data.entity_id,
                event_type=event_type,
                actor=audit_data.actor,
                details=details_dict,
                outcome=audit_data.outcome,
            )

            # What is no handler's action, as an event of the system or of an account, counts as observed.
            try:
                action_type = HandlerActionType(audit_data.action or event_type)
            except ValueError:
                action_type = HandlerActionType.OBSERVE
            return await self._write(entry, action_type)
        except Exception as e:
            logger.error(f"Failed to log event {event_type}: {e}")
            raise RuntimeError(f"Failed to create audit entry for event {event_type}: {e}") from e

    async def _write(self, entry: AuditRequest, action_type: HandlerActionType) -> AuditEntryResult:
        written = await self._add_to_hash_chain(entry)
        if not written:
            raise RuntimeError(
                f"{entry.event_type}: no entry in the signed chain; this is a critical audit trail failure"
            )
        self._written += 1
        if any(word in entry.event_type.lower() for word in ("compliance", "audit", "verify", "check", "integrity")):
            self._about_compliance += 1
        await self._create_trace_correlation(entry, action_type)
        return AuditEntryResult(
            entry_id=entry.entry_id,
            sequence_number=written["sequence_number"],
            entry_hash=written["entry_hash"],
            previous_hash=written["previous_hash"],
            signature=written["signature"],
            signing_key_id=written["signing_key_id"],
        )

    async def _add_to_hash_chain(self, entry: AuditRequest) -> Optional[JSONDict]:
        """Write the entry as the next of the chain. None when that failed, which the log then says."""
        # The chain position is asked of persist on every write (audit_next_chain_position), so a write that
        # lost a race for the tail is simply asked again.
        async with self._hash_chain_lock:
            for attempt in range(_AUDIT_SIGN_MAX_RETRIES):
                try:
                    return await asyncio.to_thread(self._write_to_persist_chain, entry)
                except Exception as e:
                    last_attempt = attempt >= _AUDIT_SIGN_MAX_RETRIES - 1
                    msg = str(e)
                    is_chain_desync = "chain integrity" in msg or "sequence gap" in msg

                    if last_attempt or not is_chain_desync:
                        logger.exception("Failed to add to persist audit chain")
                        return None

                    logger.warning("audit chain position moved (%s); asking persist again and retrying", msg)
            return None

    def _write_to_persist_chain(self, entry: AuditRequest) -> JSONDict:
        """Synchronous persist-routed write: ask the position, assemble, let persist seal, record.

        Runs in a worker thread (asyncio.to_thread), under the service's async lock. Persist owns the chain: it
        says where the next entry goes, and ``audit_seal_entry`` sets ``actor_id``, truncates ``recorded_at`` to
        microseconds, fills ``entry_hash`` and signs (one composite signature, domain ciris.audit_entry.v1). The
        agent computes no hash, makes no signature and keeps no sequence of its own.
        """
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        if engine is None:
            raise RuntimeError(
                "persist engine not wired — A3 audit cutover requires the "
                "engine to be initialized by ServiceInitializer first"
            )
        seal = getattr(engine, "audit_seal_entry", None)
        if seal is None:
            raise RuntimeError("the substrate exposes no audit sealer (audit_seal_entry); the entry was NOT recorded")

        tenant_id = _audit_tenant_id()
        sequence_number, prev_hash = _next_chain_position(engine, tenant_id)

        recorded_at = entry.timestamp.isoformat().replace("+00:00", "Z")
        if not recorded_at.endswith("Z"):
            recorded_at = recorded_at + "Z" if "T" in recorded_at and "+" not in recorded_at else recorded_at

        payload_obj: JSONDict = {
            "event_type": entry.event_type,
            "actor": entry.actor,
            "details": entry.details,
            "outcome": entry.outcome,
            # The details hold what the agent said and did, and the entry's hash leaves the device in a shared trace
            # (ACTION_RESULT.audit_entry_hash). This value is in no trace, so nobody can try words against that hash.
            # Whoever holds the log has it with the entry, and checks the chain as before.
            "nonce": secrets.token_hex(16),
        }

        # action_type must be one of the 21 AuditEventType values — persist's
        # audit_log CHECK constraint (V018/V020) enforces this on Postgres.
        persist_entry: JSONDict = {
            "entry_id": entry.entry_id,
            "sequence_number": sequence_number,
            "tenant_id": tenant_id,
            "actor_id": "",  # persist sets it to this engine's identity reference when it seals
            "action_type": chain_kind(entry.event_type),
            "subject_kind": "agent_event",
            "subject_id": entry.entity_id,
            "payload": json.dumps(payload_obj, sort_keys=True, separators=(",", ":")),
            "prev_hash": prev_hash,
            "recorded_at": recorded_at,
            "entry_hash": "",
            "signature": "",
        }

        sealed_json = seal(json.dumps(persist_entry))
        sealed_json = sealed_json.decode() if isinstance(sealed_json, bytes) else str(sealed_json)
        sealed = json.loads(sealed_json)
        if not isinstance(sealed, dict):
            raise RuntimeError("audit_seal_entry did not return an entry; the entry was NOT recorded")
        signature_b64, entry_hash_b64 = sealed.get("signature"), sealed.get("entry_hash")
        if not isinstance(signature_b64, str) or not signature_b64:
            raise RuntimeError("audit_seal_entry returned an entry with no signature; the entry was NOT recorded")
        if not isinstance(entry_hash_b64, str) or not entry_hash_b64:
            raise RuntimeError("audit_seal_entry returned an entry with no entry_hash; the entry was NOT recorded")

        engine.audit_record_entry(sealed_json)

        return {
            "sequence_number": sequence_number,
            "entry_hash": entry_hash_b64,
            "previous_hash": prev_hash,
            "signature": signature_b64,
            # An entry names its signer in actor_id (an identity reference); it has no signing_key_id member.
            "signing_key_id": str(sealed.get("actor_id") or ""),
        }

    # ========== Reading ==========

    async def query_audit_trail(self, query: AuditQuery) -> List[AuditEntry]:
        """The entries of the chain that `query` asks for, newest first."""
        page = await asyncio.to_thread(trail.read, query)
        return [_as_node(entry) for entry in page.entries]

    async def query_events(
        self,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[AuditLogEntry]:
        """The same as log entries."""
        query = AuditQuery(event_type=event_type, start_time=start_time, end_time=end_time, limit=limit)
        page = await asyncio.to_thread(trail.read, query)
        return [
            AuditLogEntry(
                event_id=entry.id,
                event_timestamp=entry.timestamp,
                event_type=entry.action,
                originator_id=entry.actor,
                target_id=entry.context.entity_id,
                event_summary=f"{entry.action} by {entry.actor}",
                event_payload=EventPayload(action=entry.action, user_id=entry.actor, service_name="audit_service"),
                thought_id=(entry.context.metadata or {}).get("thought_id"),
                previous_hash=entry.hash_chain,
            )
            for entry in page.entries
        ]

    async def verify_audit_integrity(self) -> VerificationReport:
        """Has persist check the whole chain: every hash, every signature, every link."""
        started = self._clock.now()
        try:
            walked, broken = await asyncio.to_thread(trail.walk_through)
        except Exception as e:
            logger.exception("The audit chain could not be checked")
            walked, broken = 0, f"not checked: {type(e).__name__}: {e}"
        ended = self._clock.now()
        if broken:
            logger.error(f"Audit verification FAILED: {broken}")
        return VerificationReport(
            verified=broken is None,
            total_entries=walked,
            valid_entries=0 if broken else walked,
            invalid_entries=walked if broken else 0,
            chain_intact=broken is None,
            last_valid_entry=None,
            first_invalid_entry=None,
            verification_started=started,
            verification_completed=ended,
            duration_ms=(ended - started).total_seconds() * 1000,
            errors=[broken] if broken else [],
        )

    # ========== What every service says of itself ==========

    def get_node_type(self) -> str:
        return "AUDIT"

    def get_service_type(self) -> ServiceType:
        return ServiceType.AUDIT

    def _get_actions(self) -> List[str]:
        return [
            "log_action",
            "log_event",
            "query_audit_trail",
            "query_events",
            "verify_audit_integrity",
        ]

    async def get_metrics(self) -> Dict[str, float]:
        metrics = self._collect_metrics()
        up = (self._clock.now() - self._start_time).total_seconds() if self._start_time else 0.0
        metrics.update(
            {
                "audit_events_total": float(self._written),
                "audit_events_by_severity": float(self._written),
                "audit_compliance_checks": float(self._about_compliance),
                "audit_uptime_seconds": up,
            }
        )
        return metrics

    async def _create_trace_correlation(self, entry: AuditRequest, action_type: HandlerActionType) -> None:
        """Create a ServiceCorrelation for trace tracking."""
        logger.debug(f"Creating trace correlation for audit event {entry.entry_id}")
        try:
            from ciris_engine.schemas.telemetry.core import (
                CorrelationType,
                ServiceCorrelation,
                ServiceCorrelationStatus,
                ServiceRequestData,
                ServiceResponseData,
                TraceContext,
            )

            # Get telemetry service from runtime
            telemetry_service = None
            if hasattr(self, "_runtime") and self._runtime:
                telemetry_service = getattr(self._runtime, "telemetry_service", None)

            if not telemetry_service:
                # Try to get from service registry
                if self._service_registry:
                    from ciris_engine.schemas.runtime.enums import ServiceType

                    services = self._service_registry.get_services_by_type(ServiceType.TELEMETRY)
                    telemetry_service = services[0] if services else None

            if not telemetry_service:
                logger.debug("Telemetry service not available for trace correlation")
                return

            # Create correlation
            correlation = ServiceCorrelation(
                correlation_id=entry.entry_id,
                correlation_type=CorrelationType.AUDIT_EVENT,
                service_type="audit",
                handler_name=entry.actor,
                action_type=action_type.value,
                request_data=ServiceRequestData(
                    service_type="audit",
                    method_name="log_event",
                    thought_id=entry.details.get("thought_id"),
                    task_id=entry.details.get("task_id"),
                    parameters={
                        "action": action_type.value,
                        "entity_id": entry.entity_id,
                    },
                    request_timestamp=entry.timestamp,
                ),
                response_data=ServiceResponseData(
                    success=True if entry.outcome == "success" else False,
                    execution_time_ms=0,  # We don't track this for audit events
                    response_timestamp=entry.timestamp,  # Use same timestamp for audit events
                ),
                status=ServiceCorrelationStatus.COMPLETED,
                created_at=entry.timestamp,
                updated_at=entry.timestamp,
                timestamp=entry.timestamp,
                trace_context=TraceContext(
                    trace_id=f"trace_{entry.entry_id}",
                    span_id=entry.entry_id,
                    parent_span_id=entry.details.get("thought_id"),
                    span_name=f"audit.{action_type.value}",
                ),
                tags={
                    "action": action_type.value,
                    "actor": entry.actor,
                    "severity": trail.severity_of(action_type.value),
                },
            )

            # Store correlation in telemetry service
            if hasattr(telemetry_service, "_store_correlation"):
                await telemetry_service._store_correlation(correlation)
                logger.debug(f"Successfully stored trace correlation for audit event {entry.entry_id}")
            else:
                logger.warning(f"Telemetry service does not have _store_correlation method")

        except Exception as e:
            logger.error(f"Failed to create trace correlation: {e}", exc_info=True)
            # Don't fail the audit operation if trace creation fails


def _as_node(entry: AuditEntryResponse) -> AuditEntry:
    """An entry in the form its readers in the engine take."""
    said = entry.context.metadata or {}
    added: Dict[str, Union[str, int, float, bool]] = {
        name: value if isinstance(value, (str, int, float, bool)) else json.dumps(value) for name, value in said.items()
    }
    if entry.context.outcome:
        added["outcome"] = entry.context.outcome
    return AuditEntry(
        id=entry.id,
        scope=GraphScope.LOCAL,
        attributes={},
        action=entry.action,
        actor=entry.actor,
        timestamp=entry.timestamp,
        context=AuditEntryContext(
            service_name=str(said.get("handler_name") or ""), correlation_id=entry.id, additional_data=added
        ),
        signature=entry.signature,
        hash_chain=entry.hash_chain,
    )
