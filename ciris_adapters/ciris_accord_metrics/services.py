"""
Accord Metrics Services - Trace capture via the LensCore substrate.

2.9.6 LensCore fold (CIRISAgent#866 / #857): the trace-emit pipeline —
partial-trace assembly, attempt indexing, canonicalization, Ed25519 signing,
consent gating, local-copy tee, orphan sweep, and persistence — is OWNED BY
THE SUBSTRATE (`ciris-lens-core` `LensClient`, wire contract frozen in
CIRISLensCore/docs/PUBLIC_SCHEMA_CONTRACT.md). Sealed traces land in the
local persist store via `Engine::receive_and_persist`; federation fan-out
rides the substrate replication layer (CIRISLensCore#11 Cut 4), not agent
HTTP. LensCore is the observability ORCHESTRATOR the way the audit service
orchestrates the audit trail — and like persist/edge/verify it is a REQUIRED
substrate leg in 2.9.6+: `start()` raises if it cannot be constructed.

Per CIRISAgent#857 the legacy bespoke HTTP shipping path
(`POST <CIRIS_ACCORD_METRICS_ENDPOINT>/accord/*`) is RETIRED — "no second
shipping mechanism". That removed the aiohttp session, public-key
registration, connectivity heartbeats, WBD HTTP POSTs, the event queue /
batch / flush machinery, and the Python Ed25519 trace signer from this file
(~2200 lines of Python replaced by the Rust substrate).

What remains agent-side (the semantic mapping the substrate cannot own):
1. reasoning_event_stream subscription — each event is normalized and fed
   to `LensClient.capture_event`
2. `_extract_component_data` — per-event-type payload construction with
   trace-level field gating (generic / detailed / full_traces)
3. WBD deferrals — captured as DEFERRAL_ROUTED events in the closed
   15-variant ReasoningEventType taxonomy (no separate wire)
4. Consent config sourcing + correlation-metadata inputs (raw values; the
   PII lat/lng fuzz is a lens-core construction-time type invariant)

Capture follows the owner's switch in node configuration (`traces.capture`),
read by `_capture_armed` and followed while running by
`_follow_capture_switch`. The seal gate reads the timestamp the LensClient
was built with, so a change of the switch rebuilds the client; a client
built while the switch is off seals nothing. The agent writes no consent row.

Trace Detail Levels:
- generic (default): Numeric scores only - powers ciris.ai/ciris-scoring
- detailed: Adds actionable lists (sources, stakeholders, flags)
- full_traces: Complete reasoning text for research corpus

Event Types (closed 15-variant taxonomy, locked by lens-core at compile
time): THOUGHT_START, SNAPSHOT_AND_CONTEXT, DMA_RESULTS, IDMA_RESULT,
ASPDMA_RESULT, TSASPDMA_RESULT (deprecated), VERB_SECOND_PASS_RESULT,
CONSCIENCE_RESULT, ACTION_RESULT, LLM_CALL + the 5 Commons Credits events
(DEFERRAL_ROUTED / DEFERRAL_RECEIVED / DEFERRAL_RESOLVED /
GRATITUDE_SIGNALED / CREDIT_GENERATED).
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ciris_engine.schemas.infrastructure.identity_variance import IdentityProfileStatus
from ciris_engine.schemas.services.authority_core import DeferralRequest
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)


def _conscience_guidance_mode_for_batch() -> str:
    """#986: the #983 mode must appear in every shipped batch header.

    Arm D's audit is trace-based; an env var that left no trace cannot be
    audited. Fail-open to a sentinel rather than refusing to ship the batch:
    the guidance BUILDER refuses invalid modes at use (conscience_mode util),
    so an invalid value here means the process already failed loudly — but a
    batch assembled in that window still records what it saw.
    """
    try:
        from ciris_engine.logic.utils.conscience_mode import conscience_guidance_mode

        return conscience_guidance_mode()
    except ValueError:
        import os as _os

        return f"INVALID:{_os.environ.get('CIRIS_CONSCIENCE_GUIDANCE_MODE', '')}"


# 2.9.6 crosses the JCS gate: the trace wire era the agent declares is
# "3.0.0" — persist's signed-epoch verifier gate (`canon_version_for_trace_
# schema`, src/verify/ed25519.rs) dispatches major >= 3 ⇒ JCS (RFC 8785),
# 2.x ⇒ legacy Python json.dumps. The signed stamp itself is produced by
# lens-core at seal time — "3.0.0"/JCS as of ciris-lens-core 1.0.1
# (CIRISLensCore#43.2): the seal selects its canonicalizer via the SAME
# canon_version_for_trace_schema gate the verifier uses, so stamp and
# bytes can never skew. E2E-verified 2026-06-12: Amharic+Chinese trace
# sealed, signed, persist-verified at ingest. This constant mirrors the
# substrate stamp for documentation/telemetry; nothing
# signature-bearing reads it (the legacy HTTP wire that used to carry it
# is retired per #857).
TRACE_SCHEMA_VERSION = "3.0.0"

# The trace format this emitter writes: schemas/trace_format_v4_1_0.json, generated from the egress schema. The files of
# earlier formats stay frozen.
#
# Declared on the wire as deployment_profile.trace_format_version. A node refuses the WHOLE batch of a trace in a format
# it does not know, so an agent writes the newest one that its own server says it seals (_server_seals_trace_format),
# and the canonicals run a server that knows a format before an agent is released with one.
#
# 4.0.0 (Eric, 2026-12-03) is agent 3.0's: the two evaluators' members of DMA_RESULTS and IDMA_RESULT and the shards'
# *_failed booleans (RATCHET release/calibration/crc-v1e/README.md section 1). A server that lists no formats is judged
# by its persist: 62.1.0 pins the file with the manifest digests of crc-v1e section 10 (CIRISPersist#1308). On an older
# one nothing is declared, and the data is admitted as an open map.
#
# 4.1.0 (Eric, 2026-12-24) adds LLM_CALL.model_location and ACTION_RESULT.digest_key, and brings back, made under a key,
# the digests of written text that agent 3.1.2 left out below full_traces (written_words.py). Where the server does not
# seal it, the agent writes 4.0.0 as 3.1.2 did: without the new members and without those digests.
TRACE_FORMAT_VERSION = "4.1.0"
TRACE_FORMAT_BEFORE = "4.0.0"
#: What 4.1.0 adds to an event's data. Taken out again where 4.0.0 is written, whose definitions are closed.
MEMBERS_NEW_IN_THE_FORMAT = ("model_location", "digest_key")
#: ACTION_RESULT.profile_in_force_status (crc-v1e 10): IdentityProfileStatus's values and not_loaded.
PROFILE_IN_FORCE_STATUSES = tuple(status.value for status in IdentityProfileStatus)
TRACE_FORMAT_MIN_PERSIST: Optional[Tuple[int, int, int]] = (62, 1, 0)

#: The default age at which an in-flight trace with no ACTION_RESULT is dropped. The substrate measures it from the
#: trace's first event, so it bounds how long a thought may run and still seal a whole trace; an hour is far past
#: any thought's model calls and retries, and an orphan held that long costs only its buffered components.
ORPHAN_TRACE_MIN_AGE_SECONDS = 3600.0


def _as_mapping(obj: Any) -> Dict[str, Any]:
    if hasattr(obj, "model_dump"):
        dumped: Dict[str, Any] = obj.model_dump()
        return dumped
    return dict(obj) if isinstance(obj, dict) else {}


def _pdma_members(pdma_obj: Any, is_full: bool) -> Dict[str, Any]:
    """DMA_RESULTS data, trace format 4.0.0: PDMA's four scores and flag count; its flags and rationale at FULL."""
    pdma = _as_mapping(pdma_obj)
    flags = pdma.get("flags")
    data: Dict[str, Any] = {
        "pdma_plausibility_score": pdma.get("plausibility_score"),
        "pdma_domain_alignment": pdma.get("domain_alignment"),
        "pdma_ethical_alignment_score": pdma.get("ethical_alignment_score"),
        "pdma_weight_alignment_score": pdma.get("weight_alignment_score"),
        "pdma_flag_count": len(flags) if isinstance(flags, list) else 0,
    }
    if is_full:
        data["pdma_flags"] = list(flags) if isinstance(flags, list) else []
        data["pdma_rationale"] = pdma.get("rationale")
    return data


def _idma_members(event: Mapping[str, Any], is_full: bool) -> Dict[str, Any]:
    """IDMA_RESULT data, trace format 4.0.0 (RATCHET crc-v1e section 1)."""
    outcome = event.get("rule_outcome")
    standing = event.get("change_standing")
    requirements = event.get("rule_requirements")
    missing = event.get("missing")
    data: Dict[str, Any] = {
        "idma_rule_outcome": outcome,
        "idma_change_standing": standing,
        "idma_rule_decline": outcome == "decline" if outcome is not None else None,
        "idma_rule_none": outcome == "none" if outcome is not None else None,
        "idma_change_stated": standing == "stated" if standing is not None else None,
        "idma_requirement_count": len(requirements) if isinstance(requirements, list) else 0,
        "idma_missing_count": len(missing) if isinstance(missing, list) else 0,
    }
    if is_full:
        data["rule_requirements"] = list(requirements) if isinstance(requirements, list) else []
        data["missing"] = list(missing) if isinstance(missing, list) else []
        data["reasoning"] = event.get("reasoning")
    return data


def format_to_write() -> Optional[str]:
    """The newest of our formats that this process's server seals; None when it lists neither."""
    return next((v for v in (TRACE_FORMAT_VERSION, TRACE_FORMAT_BEFORE) if _server_seals_trace_format(v)), None)


def _server_seals_trace_format(version: str = TRACE_FORMAT_VERSION) -> bool:
    """True when this process's ciris-server will seal a trace stamped ``version``.

    The server says so itself: ``trace_capabilities()["supported_trace_schema_versions"]`` (server 0.6 on persist
    62.0.5 and later). ``LensClient`` raises ValueError for a version outside that list, so the stamp is passed only
    when it is listed. A server without the call, or any failure reading it: False, and nothing changes.
    """
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        capabilities = ciris_server.trace_capabilities()
        return version in (capabilities.get("supported_trace_schema_versions") or ())
    except Exception:  # noqa: BLE001 - not stamping is the safe answer
        return False


def _persist_vendors_trace_format() -> bool:
    """True when this process's persist has vendored TRACE_FORMAT_BEFORE. Unknown or unreadable: False.

    For a server that lists no formats. One that knows a later format lists it.
    """
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        raw = getattr(ciris_server, "persist_version", None)
        raw = raw() if callable(raw) else raw
        parts = tuple(int(p) for p in str(raw).split("+")[0].split("-")[0].split(".")[:3])
    except Exception:  # noqa: BLE001 - not declaring is the safe answer
        return False
    return TRACE_FORMAT_MIN_PERSIST is not None and len(parts) == 3 and parts >= TRACE_FORMAT_MIN_PERSIST


def _capture_deferrals_enabled() -> bool:
    """Whether DEFERRAL_ROUTED components may join trace capture.

    Default OFF (CIRISPersist#203): the persist floor's trace_events
    component enum lacks `deferral_routed`, so a sealed trace carrying one
    fails ingest wholesale. Flip the default (and delete this gate) when
    the pinned persist ships the variant.
    """
    return _get_metrics_env("CAPTURE_DEFERRALS", "").lower() in ("1", "true", "yes", "on")


def _get_metrics_env(name: str, default: str = "") -> str:
    """Get env var with backward compatibility for old COVENANT naming.

    Checks CIRIS_ACCORD_METRICS_{name} first, falls back to CIRIS_COVENANT_METRICS_{name}.
    This allows existing .env files to continue working after the rename.
    """
    new_key = f"CIRIS_ACCORD_METRICS_{name}"
    old_key = f"CIRIS_COVENANT_METRICS_{name}"

    value = os.environ.get(new_key)
    if value is not None:
        return value

    value = os.environ.get(old_key)
    if value is not None:
        logger.info(f"Using legacy env var {old_key} - please migrate to {new_key}")
        return value

    return default


# PII fuzzing precision for ISO 6709 decimal degrees in correlation_metadata.
# Matches the city/region resolution that `user_location` string already
# carries (CIRISAgent#757 PII analysis). At 1 decimal place coordinates
# resolve to ~11 km × ~11 km cells — the right granularity for federation
# cohort routing (same city → same cohort) without leaking residence.
# 4 decimals = ~11 m = a specific house; 1 decimal = ~11 km = a city/region.
# Two emitted fields cannot disagree on privacy posture without leaking
# precision through the loose one — string field (`user_location` = city/
# state/country) and numeric fields must match resolution. Single source
# of truth so future call sites can't accidentally skip the rounding.
_PII_LOCATION_FUZZ_DECIMALS = 1


# --- #933 repeated-failure log hygiene --------------------------------------
# The 2.7.x-era HTTP flush hot loop (fixed-cadence 401 retries, one full
# traceback per attempt, ~3/min forever) was structurally removed by the
# 2.9.6 LensCore fold (#857 "no second shipping mechanism"): there is no
# agent-side HTTP shipping path left to retry. Two repeated-failure surfaces
# remain that could reproduce the same log-spam pattern under a persistent
# substrate fault:
#   * the per-event capture path (`LensClient.capture_event` — a
#     persistently failing seal, e.g. `verify_unknown_key` while the lens/
#     persist backend does not know the signer key, would otherwise log one
#     ERROR per event), and
#   * the periodic sweep loop (`_periodic_sweep` — a persistent
#     orphan_sweep/persist failure would otherwise log a full traceback per
#     interval, forever).
# Policy (#933): log the FIRST failure of a streak and state transitions
# only; steady-state failures go to counters (exposed via get_metrics), and
# the one timer-driven loop backs off exponentially while failing.
SWEEP_BACKOFF_MULTIPLIER = 2.0
# Cap for the backed-off sweep cadence — the slow re-probe interval #933
# asks for: frequent enough to recover promptly once the substrate heals,
# slow enough to be quiet in the meantime. Never drops below the configured
# sweep interval.
SWEEP_BACKOFF_MAX_SECONDS = 900.0

# Bounded event buffer (#933 buffer policy): the ONLY agent-side buffering
# post-fold is the reasoning-stream subscription queue created in start().
# It is hard-capped at this size; when full, the PUBLISHER drops the new
# update with a WARNING (step_streaming.py: asyncio.QueueFull →
# "Subscriber queue is full, dropping reasoning event") — drop-newest,
# never unbounded growth. A failed capture is dropped, never re-queued, so
# a persistent substrate fault cannot become a retry hot loop: capture
# attempts are paced by the reasoning stream itself, not a timer.
REASONING_QUEUE_MAXSIZE = 1000

# Marker persist's trace verifier uses when rejecting a seal signed by a
# key it does not know (`Engine.receive_and_persist` → ValueError
# "verify_unknown_key"). This is the post-fold manifestation of the
# 2.7.x-era HTTP 401 {"error":"verify_unknown_key"}: an auth/registration
# failure that retrying cannot fix — only registering the signer key with
# the verifying backend can.
_AUTH_FAILURE_MARKER = "verify_unknown_key"
#: lens-core's stable refusal token for a mock-LLM batch (ingest_guard::REFUSAL_MOCK_LLM).
MOCK_LLM_REFUSAL_TOKEN = "trace_mock_llm_refused"

#: Without trace consent, the `[SEAL] SKIPPED` warning is logged for the first
#: skipped trace and then once per this many (the count is always kept).
SKIP_LOG_EVERY = 100



def audit_signature_reference(signature: Any) -> Optional[str]:
    """The trace's ``audit_signature``: ``sha256:`` and the SHA-256 of the audit entry's signature bytes (crc-v1e §9).

    A composite signature is 3,373 bytes, about 4,500 characters of base64, and the member holds 256. The trace
    carries the digest of the raw signature bytes (not of the base64 text); the signature itself stays in the audit
    chain under ``audit_entry_id``. None only when the event has no audit signature. A value that is not base64 is
    not passed on and not hashed as text: it is logged and the member is left null.
    """
    if not isinstance(signature, str) or not signature:
        return None
    text = signature.strip().replace("-", "+").replace("_", "/")
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except (ValueError, binascii.Error):
        logger.error("accord metrics: an audit signature is not base64; audit_signature left null on this trace")
        return None
    if not raw:
        return None
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class CaptureHealthState(str, Enum):
    """Health of a repeated-failure domain (#933 log hygiene).

    HEALTHY: normal operation — the streak tracker logs nothing.
    DEGRADED: consecutive failures of a presumed-transient class
        (substrate/db errors, timeouts) — first failure logged with
        traceback, the rest counted.
    DEGRADED_AUTH: the signer key is not registered with the verifying
        backend (verify_unknown_key) — non-retryable by waiting; the named
        remedy is logged ONCE, no traceback, and recovery is automatic at
        the next capture once the key is accepted (the lens collector
        migration window makes keys valid without an agent restart).
    """

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DEGRADED_AUTH = "degraded_auth"


@dataclass
class FailureStreak:
    """Per-domain repeated-failure bookkeeping (#933).

    A gauge, not a log stream: the service logs the streak's FIRST failure
    (= the state transition, including a change of failure class) and the
    recovery transition; everything in between increments counters that
    get_metrics() surfaces.
    """

    domain: str
    state: CaptureHealthState = CaptureHealthState.HEALTHY
    consecutive_failures: int = 0
    suppressed_log_count: int = 0
    total_failures: int = 0
    last_error_class: str = ""
    last_error_message: str = ""


from ciris_adapters.ciris_accord_metrics.context_manifest import (
    CONTEXT_MANIFEST_FIELD,
    SubjectPseudonymizer,
    trace_context_manifest,
)
from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel as EgressTraceLevel
from ciris_adapters.ciris_accord_metrics.egress_schema import ViolationReporter, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.egress_schema import scope_to_level
from ciris_adapters.ciris_accord_metrics.manifest_digests import ManifestDigestState, manifest_digest
from ciris_adapters.ciris_accord_metrics.shard_trace import verdict_read
from ciris_adapters.ciris_accord_metrics.written_words import Names, shape, shape_manifest
from ciris_engine.logic.config.llm_budget import model_location
from ciris_engine.logic.utils.loaded_manifests import loaded_manifest_digests
from ciris_engine.logic.utils.round_timing import RoundPhase, record_round_phase
from ciris_engine.logic.utils.substrate_caps import substrate_can_scrub


class TraceDetailLevel(str, Enum):
    """Trace detail levels for privacy/bandwidth control.

    generic: Numeric scores only - minimum data for CIRIS scoring formula.
             No text strings, no reasoning, no prompts. Default level.
             Powers: ciris.ai/ciris-scoring

    detailed: Adds actionable lists and key identifiers.
              Includes: sources_identified, stakeholders, flags arrays.
              Good for debugging without full reasoning exposure.

    full_traces: Complete reasoning text for Coherence Ratchet corpus.
                 Includes all prompts, reasoning text, and full context.
                 Use only with full research consent.
    """

    GENERIC = "generic"
    DETAILED = "detailed"
    FULL_TRACES = "full_traces"


@dataclass
class SimpleCapabilities:
    """Simple capabilities container for duck-typing with WiseBus.

    The supported_domains field declares which DomainCategory values this
    service can handle. WiseBus filters services by domain_hint when routing
    deferrals to ensure only qualified handlers receive domain-specific requests.
    """

    actions: List[str]
    scopes: List[str]
    supported_domains: List[str] = field(default_factory=list)  # DomainCategory values


class MockLocalOnlyEngine:
    """The persist Engine as the LensClient sees it under the mock LLM (CIRISAgent#1244).

    Mock-LLM traces must NEVER become eligible for off-node delivery, not even
    later. Disabling the transport while the mock runs is not enough: a trace
    sealed into the local store sits in the backlog that the substrate's
    ``promote_consented_backlog`` lifts as soon as a ``trace:`` replication
    grant covers it, for example after a restart on a real LLM. Promotion is
    substrate-owned (Rust), with no agent-side filter, so the only agent-side
    guarantee is that mock traces never enter that store at all.

    lens-core's cohabitation path drives sign and persist through the host
    engine's Python methods. This wrapper delegates everything (key ids,
    hybrid signing) to the real engine EXCEPT ``receive_and_persist``, which
    becomes a no-op. Traces are still assembled, sealed, signed and written to
    the local tee (``local_copy_dir``), which is the allowed sink, while zero
    trace rows land in the federation store. The ask for persist to also refuse
    to promote or admit ``deployment_type="mock"`` rows is CIRISPersist#1040.
    """

    def __init__(self, inner: Any, full_local_only: bool = False) -> None:
        self._inner = inner
        self._logged = False
        # A harness's full_traces instance (see AccordMetricsService._full_local_only), not the mock guard.
        self._full_local_only = full_local_only

    #: The store calls this wrapper never hands through. On server 0.6 the LensClient keeps a trace through the
    #: host engine's ``keep_trace_local``; finding none, it answers ``host_declined`` and keeps nothing. That
    #: absence is the guard, so it is stated here: if a later Engine exposes the call to Python, ``__getattr__``
    #: must not pass it on.
    _WITHHELD = frozenset({"keep_trace_local"})

    def __getattr__(self, name: str) -> Any:
        if name in MockLocalOnlyEngine._WITHHELD:
            raise AttributeError(name)
        return getattr(self._inner, name)

    def receive_and_persist(self, batch_bytes: bytes, pre_verified: bool = False) -> Dict[str, int]:
        if not self._logged and self._full_local_only:
            self._logged = True
            logger.info(
                "[FULL-LOCAL] harness full_traces instance: sealed traces go to the local copy only and are NOT "
                "persisted, so no unscrubbed trace enters the store or ships"
            )
        if not self._logged:
            self._logged = True
            logger.info(
                "[MOCK-GUARD] mock LLM active: sealed traces go to the local tee only and are NOT "
                "persisted to the federation store, so they can never be promoted off-node (CIRISAgent#1244)"
            )
        return {"envelopes_processed": 0, "trace_events_inserted": 0, "signatures_verified": 0}


class AccordMetricsService:
    """Accord trace capture, orchestrated by the LensCore substrate.

    The service is the agent-side half of the CIRISLensCore client-emit
    contract: it subscribes to reasoning_event_stream, maps each event to
    the component-dict shape `LensClient.capture_event` expects (semantic
    extraction + trace-level gating), and lets the substrate own sealing,
    signing, consent gating, tee, and persistence.

    Also implements the WiseAuthority duck-type (send_deferral) so WBD
    events ride the same capture path as DEFERRAL_ROUTED components.
    """

    # Map reasoning events to trace components
    # Handle both formats: "THOUGHT_START" and "ReasoningEvent.THOUGHT_START"
    EVENT_TO_COMPONENT = {
        "THOUGHT_START": "observation",
        "SNAPSHOT_AND_CONTEXT": "context",
        "DMA_RESULTS": "rationale",
        "IDMA_RESULT": "rationale",  # Intuition DMA fragility check
        "ASPDMA_RESULT": "rationale",
        "TSASPDMA_RESULT": "rationale",  # DEPRECATED legacy; replaced by VERB_SECOND_PASS_RESULT
        "VERB_SECOND_PASS_RESULT": "verb_second_pass",  # Generic verb-specific second pass
        "CONSCIENCE_RESULT": "conscience",
        "ACTION_RESULT": "action",  # Also contains outcome data
        "LLM_CALL": "llm_call",  # Sub-pipeline: per-provider-call observation
        # Also handle full enum names from streaming
        "ReasoningEvent.THOUGHT_START": "observation",
        "ReasoningEvent.SNAPSHOT_AND_CONTEXT": "context",
        "ReasoningEvent.DMA_RESULTS": "rationale",
        "ReasoningEvent.IDMA_RESULT": "rationale",
        "ReasoningEvent.ASPDMA_RESULT": "rationale",
        "ReasoningEvent.TSASPDMA_RESULT": "rationale",
        "ReasoningEvent.VERB_SECOND_PASS_RESULT": "verb_second_pass",
        "ReasoningEvent.CONSCIENCE_RESULT": "conscience",
        "ReasoningEvent.ACTION_RESULT": "action",
        "ReasoningEvent.LLM_CALL": "llm_call",
        # Commons Credits trace events (bilateral verified interactions)
        "DEFERRAL_ROUTED": "deferral_routed",
        "DEFERRAL_RECEIVED": "deferral_received",
        "DEFERRAL_RESOLVED": "deferral_resolved",
        "GRATITUDE_SIGNALED": "gratitude_signaled",
        "CREDIT_GENERATED": "credit_generated",
    }

    def __init__(
        self,
        config: Optional[JSONDict] = None,
        agent_id: Optional[str] = None,
        **kwargs: Any,  # Accept extra params from service_initializer (bus_manager, etc.)
    ) -> None:
        """Initialize AccordMetricsService.

        Args:
            config: Configuration dict with consent settings
            agent_id: Agent identifier (will be hashed for privacy)
            **kwargs: Additional params from service_initializer (ignored)
        """
        self._config = config or {}

        # Adapter instance ID for logging (helps distinguish multiple instances)
        self._adapter_instance_id = str(self._config.get("adapter_id", "default"))

        # Set agent_id if provided during construction
        self._initial_agent_id = agent_id

        # Consent state - check env var first for QA testing
        # Uses backward-compatible helper that checks both ACCORD and legacy COVENANT env vars
        env_consent = _get_metrics_env("CONSENT", "").lower() == "true"
        env_timestamp = _get_metrics_env("CONSENT_TIMESTAMP") or None

        config_consent = bool(self._config.get("consent_given", False))
        # What the process was STARTED with (adapter config or env): a harness or an operator arming capture for
        # this run. It decides only while the owner's switch on the node is unset; see _capture_armed.
        self._process_consent = config_consent or env_consent
        # Whether capture is on. Until start() reads the node's switch this is the process configuration; from
        # then on _follow_capture_switch keeps it equal to _capture_armed().
        self._consent_given = self._process_consent

        # Consent timestamp - REQUIRED when capture is on (it is the config-fallback the lens-core seal gate
        # reads; without it every seal resolves NoConsent). Node configuration carries no instant, so when the
        # switch arms capture the instant is the one at which this process first read it on.
        self._consent_timestamp: Optional[str] = None
        raw_timestamp = self._config.get("consent_timestamp") or env_timestamp
        if raw_timestamp is not None:
            self._consent_timestamp = str(raw_timestamp)
        elif self._consent_given:
            self._consent_timestamp = datetime.now(timezone.utc).isoformat()
            logger.warning(
                f"⚠️ Consent given but no timestamp provided. Using current time: {self._consent_timestamp}. "
                "Set CIRIS_ACCORD_METRICS_CONSENT_TIMESTAMP for consistent timestamps across restarts."
            )

        if env_consent and not config_consent:
            logger.info("[OK] CONSENT enabled via environment variable CIRIS_ACCORD_METRICS_CONSENT")

        # Local-tee: when CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR is set, the
        # substrate writes every sealed batch to
        # <dir>/<instance>/lens-batch-<seq>.json (lens-core Gap 4 —
        # best-effort, never fails persist). The QA runner sets this
        # automatically. The per-INSTANCE subdir is load-bearing: each
        # LensClient keeps its own batch sequence counter starting at 0,
        # so two instances (e.g. the QA multi-level generic/detailed/
        # full_traces trio) sharing one dir silently overwrite each
        # other's lens-batch-00000000.json.
        # Per-adapter CONFIG takes precedence over env, matching trace_level's
        # resolution one block below. Without this, an adapter registered at
        # RUNTIME over the API (the QA runner's accord_detailed / accord_full —
        # the two that carry the actual detailed + full-text traces) had no way
        # to be told where to tee: its registration payload carries trace_level
        # and consent, and local_copy_dir was env-only.
        config_local_copy_dir = str(self._config.get("local_copy_dir", "") or "") or None
        env_local_copy_dir = config_local_copy_dir or _get_metrics_env("LOCAL_COPY_DIR") or None
        self._local_copy_dir: Optional[Path] = None
        if env_local_copy_dir:
            try:
                safe_instance = re.sub(r"[^A-Za-z0-9._-]", "_", self._adapter_instance_id) or "default"
                candidate = Path(env_local_copy_dir) / safe_instance
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate / ".accord_local_copy_probe"
                probe.write_text("", encoding="utf-8")
                probe.unlink()
                self._local_copy_dir = candidate
                logger.info(
                    f"📂 [{self._adapter_instance_id}] Local-copy enabled: {candidate} "
                    f"(every sealed batch will be teed here by lens-core)"
                )
            except OSError as e:  # PermissionError is a subclass of OSError
                logger.warning(
                    f"⚠️ [{self._adapter_instance_id}] CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR={env_local_copy_dir!r} "
                    f"is not writable ({e}); proceeding without local copies."
                )
                self._local_copy_dir = None
        else:
            # A run that captures reasoning events, seals traces, and writes
            # NOTHING to disk is indistinguishable from a healthy run unless it
            # says so. Observed exactly that: 28 events received, traces sealed,
            # zero lens-batch files, "Success Rate 100.0%". Anything downstream
            # that reads the tee dir then computes on an empty set and reports a
            # clean result.
            logger.warning(
                f"📂 [{self._adapter_instance_id}] Local-copy OFF (trace_level={self._config.get('trace_level') or _get_metrics_env('TRACE_LEVEL') or 'generic'}) "
                f"— sealed batches are NOT written to disk. Set local_copy_dir in the adapter "
                f"config or CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR in the env. Any harness reading "
                f"a tee dir will find zero traces and may report that as a clean run."
            )

        # CEG seal-tee: separate opt-in, and deliberately NOT folded into
        # local_copy_dir. That var means "tee the sealed batches lens-core
        # hands us" — a pure write, which the QA runner turns on for every
        # run because accord_metrics_tests reads those lens-batch files. The
        # CEG carrier dump is a different act: it READS the live persist DB
        # through a second SQLite library in this process (see
        # _tee_ceg_on_seal), which is what killed the staged-QA sqlite leg.
        # Overloading one var made the dangerous read default-on everywhere
        # the safe write was. Only tools/research/capture_traces.sh sets this.
        config_ceg_seal_tee = self._config.get("ceg_seal_tee")
        if config_ceg_seal_tee is None:
            ceg_seal_tee_raw = _get_metrics_env("CEG_SEAL_TEE", "")
        else:
            ceg_seal_tee_raw = str(config_ceg_seal_tee)
        self._ceg_seal_tee_enabled: bool = ceg_seal_tee_raw.strip().lower() in ("1", "true", "yes", "on")
        if self._ceg_seal_tee_enabled:
            logger.info(
                f"🔬 [{self._adapter_instance_id}] CEG seal-tee ENABLED — sealed carriers will be read "
                f"from the persist DB and written as signed envelopes. Research capture only."
            )

        # Sweep cadence — reuses the historical FLUSH_INTERVAL knob so QA
        # configs keep working; post-fold it paces orphan_sweep + the
        # events-total persistence, not an HTTP flush.
        env_interval = _get_metrics_env("FLUSH_INTERVAL") or None
        raw_interval = self._config.get("flush_interval_seconds")
        if env_interval is not None:
            self._sweep_interval: float = float(env_interval)
        elif raw_interval is not None and isinstance(raw_interval, (int, float, str)):
            self._sweep_interval = float(raw_interval)
        else:
            self._sweep_interval = 60.0

        # Orphan-trace max age — handed to LensClient.orphan_sweep. Traces
        # that never see ACTION_RESULT are purged by the substrate after
        # this age (they are ephemeral by design — no action, no trace).
        # THE AGE IS SINCE THE TRACE OPENED, NOT SINCE ITS LAST EVENT (ciris-server
        # traces/capture.rs orphan_sweep compares started_at). So the age must be
        # longer than any thought that is still running: at the old 120 s floor a
        # live thought of 164 s lost its in-flight trace at 120 s, its next event
        # opened a new one, and ACTION_RESULT sealed a trace with no THOUGHT_START,
        # no context and three of ten model calls missing, under a correct seal
        # (RATCHET, M4 run 47494211685). ORPHAN_TRACE_MIN_AGE_SECONDS is that bound.
        env_orphan = _get_metrics_env("ORPHAN_MAX_AGE") or None
        raw_orphan = self._config.get("orphan_trace_max_age_seconds")
        if env_orphan is not None:
            self._orphan_trace_max_age: float = float(env_orphan)
        elif raw_orphan is not None and isinstance(raw_orphan, (int, float, str)):
            self._orphan_trace_max_age = float(raw_orphan)
        else:
            self._orphan_trace_max_age = max(ORPHAN_TRACE_MIN_AGE_SECONDS, self._sweep_interval * 2.0)

        # Trace detail level - per-adapter config takes precedence over env var
        env_level = _get_metrics_env("TRACE_LEVEL", "").lower()
        config_level = str(self._config.get("trace_level", "")).lower()
        level_str = config_level or env_level or "generic"
        level_source = "config" if config_level else ("env" if env_level else "default")
        try:
            self._trace_level = TraceDetailLevel(level_str)
        except ValueError:
            logger.warning(f"Invalid trace_level '{level_str}', defaulting to 'generic'")
            self._trace_level = TraceDetailLevel.GENERIC
            level_source = "default (invalid)"

        # A substrate with no egress scrubber REJECTS full_traces outright
        # (CIRISServer#418): the agent builds persist's Engine with
        # `scrubber=None`, persist substitutes NullScrubber, and from
        # persist v32.1.0 `receive_and_persist` raises
        #
        #   ValueError: ('scrub_treatment_mismatch', 'label=full_traces ...')
        #
        # for every batch. Not a degraded capture — ZERO traces persist. Staged
        # QA registers a full_traces adapter after auth (by design, for the
        # fine-tuning corpus) and took 10 of these per run.
        #
        # Downgrade rather than refuse, because this is bootstrap config, not an
        # interactive request: refusing here would fail adapter registration and
        # take the whole run down over a level nobody asked for at runtime. It
        # also mirrors what the substrate does on its OWN supported path —
        # persist's EgressScrubber downgrades FullTraces -> Detailed when
        # `!ner::is_configured()`. The interactive route
        # (PATCH /v1/my-data/accord-settings) still REFUSES, because there a
        # silent downgrade would show the user a level the agent is not using.
        #
        # Lifts itself when the substrate grows `egress_scrub` (0.5.174).
        # A HARNESS run keeps full_traces for its own record (Eric, 2026-12-04: "we need full traces"; local
        # traces are unscrubbed, a scrub applies only when a trace is re-stamped to a wider scope). On this
        # substrate the store cannot hold them (refused without a scrubber, scrubbed with one), so the instance
        # seals, signs and writes the local copy and stores NOTHING: its LensClient gets the local-only engine.
        # Only a harness run (mock, qa or battery) with a local copy directory: a production run, or a run with
        # no local copy to write, is downgraded as before. A second instance at detailed is what is stored.
        self._full_local_only = (
            self._trace_level == TraceDetailLevel.FULL_TRACES
            and not substrate_can_scrub()
            and self._local_copy_dir is not None
            and self._run_kind_marker() is not None
        )
        if self._full_local_only:
            level_source = f"{level_source} (harness: local copy only, not stored)"
        elif self._trace_level == TraceDetailLevel.FULL_TRACES and not substrate_can_scrub():
            logger.warning(
                "⚠️  [%s] trace_level 'full_traces' requested (source=%s) but this substrate "
                "has no egress scrubber — it rejects unscrubbed full-detail batches, so NOTHING "
                "would persist. Capturing at 'detailed' instead. See CIRISServer#418.",
                self._adapter_instance_id,
                level_source,
            )
            self._trace_level = TraceDetailLevel.DETAILED
            level_source = f"{level_source} (downgraded: substrate cannot scrub)"

        logger.info(
            f"📊 [{self._adapter_instance_id}] Trace detail level: {self._trace_level.value} "
            f"(source={level_source}, config='{config_level}', env='{env_level}')"
        )

        # Cohort taxonomy (deployment_profile block per FSD §3.2) —
        # operator-declared values; migration defaults filled by
        # _build_deployment_profile and stamped by lens-core onto every
        # sealed trace.
        self._deployment_region: str = str(self._config.get("deployment_region", "") or "")
        self._deployment_type: str = str(self._config.get("deployment_type", "") or "")
        self._deployment_domain: str = str(self._config.get("deployment_domain", "") or "")
        self._deployment_trust_mode: str = str(self._config.get("deployment_trust_mode", "") or "")
        self._agent_role: str = str(self._config.get("agent_role", "") or "")
        self._agent_template: str = str(self._config.get("agent_template", "") or "")

        # User location (only included if user explicitly consented via the
        # PREFERENCES step). RAW values — lens-core fuzzes lat/lng to the
        # ~11 km region grid as a construction-time type invariant
        # (CIRISAgent#757); un-fuzzed coordinates are unconstructable on
        # the wire by design.
        env_share_location = os.environ.get("CIRIS_SHARE_LOCATION_IN_TRACES", "").lower() == "true"
        self._share_location_in_traces: bool = env_share_location
        self._user_location: str = os.environ.get("CIRIS_USER_LOCATION", "") if env_share_location else ""
        self._user_timezone: str = os.environ.get("CIRIS_USER_TIMEZONE", "") if env_share_location else ""
        lat_str = os.environ.get("CIRIS_USER_LATITUDE", "") if env_share_location else ""
        lon_str = os.environ.get("CIRIS_USER_LONGITUDE", "") if env_share_location else ""
        self._user_latitude: Optional[float] = None
        self._user_longitude: Optional[float] = None
        if lat_str:
            try:
                self._user_latitude = float(lat_str)
            except ValueError:
                logger.warning("CIRIS_USER_LATITUDE is not a number; ignoring it")
        if lon_str:
            try:
                self._user_longitude = float(lon_str)
            except ValueError:
                logger.warning("CIRIS_USER_LONGITUDE is not a number; ignoring it")
        if self._share_location_in_traces and self._user_location:
            # Which fields are shared, never their values: a log is not where the
            # user's location goes (CodeQL py/clear-text-logging-sensitive-data).
            logger.info(
                "   Location sharing enabled (location%s)",
                " + coordinates" if self._user_latitude is not None else "",
            )

        # The substrate client (constructed in start(); REQUIRED)
        self._lens: Optional[Any] = None
        # Whether _build_lens_client built _lens over MockLocalOnlyEngine (mock
        # LLM, #1244). None until the builder runs.
        self._lens_local_only: Optional[bool] = None
        # Whether _build_lens_client built _lens with trace consent. None until
        # the builder runs (then capture always proceeds); False means every seal
        # would come back consent_blocked, so events are not built at all.
        self._lens_consent_armed: Optional[bool] = None
        # Reasoning events dropped before any extraction because the client has
        # no consent (each would only have been answered consent_blocked).
        self._events_skipped_no_consent = 0

        # Per-level egress schema (egress_schema.py): every built component is
        # filtered against its level's contract before it reaches the signer,
        # and every violation is counted and logged once as a producer bug.
        self._schema_reporter = ViolationReporter()

        # Metrics (session counters)
        self._events_received = 0
        self._events_sent = 0  # trace_events rows persisted by the substrate
        self._events_failed = 0
        self._events_rejected = 0  # unknown event_type (typed rejection)
        self._deferrals_held = 0  # WBD deferrals held from capture (CIRISPersist#203)
        self._traces_completed = 0
        self._traces_signed = 0
        self._traces_consent_blocked = 0
        # Mock-LLM traces the substrate teed locally and then refused to
        # persist (lens-core ingest_guard, CIRISServer#766/#767): the designed
        # outcome under the mock guard, never a capture failure.
        self._traces_mock_refused = 0
        self._last_send_time: Optional[datetime] = None

        # 933 log hygiene: per-domain failure streaks + the sweep loop's
        # current (possibly backed-off) cadence. While healthy,
        # _sweep_interval_current == _sweep_interval and nothing here has
        # any observable effect — the happy path is unchanged.
        self._capture_streak = FailureStreak("capture")
        self._sweep_streak = FailureStreak("sweep")
        self._sweep_interval_current: float = self._sweep_interval

        # The owner's capture switch is followed while running: _follow_capture_switch reads it at the top of the
        # event path, at most once per interval, and rebuilds the client when the answer changes. Monotonic
        # seconds of the last read; None = never read.
        self._last_consent_recheck: Optional[float] = None
        self._consent_recheck_interval: float = 1.0

        # In-flight thought_ids → monotonic open time (from capture_event
        # outcomes; the authoritative partial-trace store lives in lens-core).
        # Timestamps let _periodic_sweep age out entries whose traces the
        # substrate orphan-purged (we only learn a count, not which ids).
        self._open_thoughts: Dict[str, float] = {}
        # Per in-flight thought: the context-manifest facts of its model calls, folded as they are built, for the
        # five flat ACTION_RESULT members (trace format 4.0.0, RATCHET crc-v1e sections 1 and 2).
        self._thought_manifest_facts: Dict[str, Dict[str, Any]] = {}

        # Serializes ALL capture_event calls. The stream consumer and
        # send_deferral are separate asyncio tasks; without this, two
        # asyncio.to_thread executors can enter the substrate concurrently,
        # breaking the FIFO that attempt_index counters and seal ordering
        # depend on (a DEFERRAL_ROUTED landing after its thought's
        # ACTION_RESULT would re-open a fresh trace that then orphans).
        self._capture_lock = asyncio.Lock()

        # Persisted cumulative total from prior sessions (loaded in start())
        self._persisted_events_sent = 0

        # Agent ID for anonymization (set during start)
        self._agent_id_hash: Optional[str] = None
        # A trace is captured only under the key-derived agent_id_hash (FSD/TRACE_WIRE_FORMAT.md §3.1): without the
        # signing engine the fallback would be a hash of a guessable name, or "unknown", shared by every such agent.
        # Tests that need the fallback say so in config; nothing else opts in.
        self._allow_unkeyed_agent_id = bool(self._config.get("allow_unkeyed_agent_id", False))
        self._key_derived_hash: Optional[str] = None
        self._events_refused_unkeyed = 0
        # The production half of the signed run_kind (prod-managed / prod-personal), resolved once (_run_kind).
        self._production_run_kind: Optional[str] = None
        # Per-agent keyed pseudonyms for verified sender ids in LLM_CALL context manifests (context_manifest.py).
        self._subject_pseudonymizer = SubjectPseudonymizer()
        # Agent name (human-readable identifier for traces at all levels)
        self._agent_name: Optional[str] = str(self._config.get("agent_name", "") or "")
        # The agent's id as the runtime knows it now, or None; set by the adapter (_learn_agent_id).
        self.agent_id_source: Optional[Callable[[], Optional[str]]] = None

        # Reasoning event stream subscription
        self._reasoning_queue: Optional[asyncio.Queue[Any]] = None
        self._reasoning_task: Optional[asyncio.Task[None]] = None
        self._sweep_task: Optional[asyncio.Task[None]] = None

        logger.info(
            f"AccordMetricsService initialized (consent_given={self._consent_given}, "
            f"substrate=ciris-lens-core, level={self._trace_level.value})"
        )

    #: The deployment_profile's own members (FSD §3.2); trace_format_version is added beside them when declared.
    DEPLOYMENT_PROFILE_MEMBERS = (
        "agent_role",
        "agent_template",
        "deployment_domain",
        "deployment_type",
        "deployment_region",
        "deployment_trust_mode",
    )
    TRACE_FORMAT_VERSION = TRACE_FORMAT_VERSION

    def _build_deployment_profile(self) -> Dict[str, Any]:
        """Return the 6-field deployment_profile block per FSD §3.2, plus ``trace_format_version`` where the
        local persist has vendored that format (see TRACE_FORMAT_VERSION).

        Operator-declared config values are used when present; otherwise the
        migration defaults from FSD §3.2 are emitted so 2.7.9 emission is
        unblocked for agents that have not yet been operator-configured.

        Migration defaults (FSD §3.2):
            agent_role             = lowercased(agent_name)
            agent_template         = "{agent_name}-default-unspecified"
            deployment_domain      = "general"
            deployment_type        = "production"
            deployment_region      = null
            deployment_trust_mode  = "sovereign"
        """
        agent_name = self._agent_name or ""
        agent_role = self._agent_role or (agent_name.lower() if agent_name else "unknown")
        agent_template = self._agent_template or (
            f"{agent_name}-default-unspecified" if agent_name else "unknown-default-unspecified"
        )
        # `deployment_region` is the only field whose absent-config value
        # is `null` rather than a default string — null is a valid declaration
        # of "not disclosed" per the spec, distinct from absence-of-field
        # which is malformed.
        deployment_region: Optional[str] = self._deployment_region or None
        profile: Dict[str, Any] = {
            "agent_role": agent_role,
            "agent_template": agent_template,
            "deployment_domain": self._deployment_domain or "general",
            "deployment_type": self._effective_deployment_type(),
            "deployment_region": deployment_region,
            "deployment_trust_mode": self._deployment_trust_mode or "sovereign",
        }
        if format_to_write() or _persist_vendors_trace_format() or self._harness_declares_trace_format():
            profile["trace_format_version"] = self._trace_format()
        return profile

    def _trace_format(self) -> str:
        """The format this service writes: the newest of ours that its server seals, else the one before.

        A harness run may write the newest before a server lists it, for a pairing test
        (``_harness_declares_trace_format``).
        """
        if self._harness_declares_trace_format():
            return TRACE_FORMAT_VERSION
        return format_to_write() or TRACE_FORMAT_BEFORE

    def _harness_declares_trace_format(self) -> bool:
        """A harness run (mock, qa or battery) asked to write TRACE_FORMAT_VERSION before the local server lists it.

        For pairing tests of a new format against a store build that has not pinned it yet. It is read only on a
        harness run: a production run never declares a format its admitter may refuse, whatever the environment
        says.
        """
        if _get_metrics_env("DECLARE_TRACE_FORMAT").strip().lower() not in ("1", "true", "yes"):
            return False
        return self._run_kind_marker() is not None

    def _run_kind_marker(self) -> Optional[str]:
        """The run-kind marker, or None for a production run.

        ``mock`` under the mock LLM (CIRISAgent#1244), always, whatever the
        operator configured; ``qa`` / ``battery`` when the harness declared it
        via CIRIS_TRACE_RUN_KIND (CIRISAgent#1245, set even with a REAL model).
        Re-evaluated at every LensClient (re)build because the mock may latch
        after this service was constructed.
        """
        from ciris_engine.logic.utils.mock_llm_guard import TraceRunKind, trace_run_kind

        kind = trace_run_kind()
        return None if kind == TraceRunKind.PRODUCTION else kind.value

    def _run_kind(self) -> str:
        """CC 3.1.5's signed ``run_kind``: production | prod-personal | prod-managed | qa | battery | mock.

        A harness kind (``qa`` / ``battery``) or ``mock`` always wins (``_run_kind_marker``). Otherwise the run is
        production, split by deployment: ``CIRIS_DEPLOYMENT_KIND=managed|personal`` when the operator sets it, else
        ``prod-managed`` under CIRIS Manager (``is_managed``) and ``prod-personal`` elsewhere (user ruling
        2026-10-14: managed vs personal is two more run kinds; the Manager sets managed, the operator can override).
        ``deployment_type`` keeps its own value; this member does not replace it.
        """
        marker = self._run_kind_marker()
        if marker:
            return marker
        if self._production_run_kind is None:
            override = os.environ.get("CIRIS_DEPLOYMENT_KIND", "").strip().lower()
            if override in ("managed", "personal"):
                self._production_run_kind = f"prod-{override}"
            else:
                try:
                    from ciris_engine.logic.utils.path_resolution import is_managed

                    self._production_run_kind = "prod-managed" if is_managed() else "prod-personal"
                except Exception:  # noqa: BLE001 - "production" is conformant when the split is unknown
                    self._production_run_kind = "production"
        return self._production_run_kind

    def _effective_deployment_type(self) -> str:
        """The ``deployment_type`` stamped on sealed traces (deployment_profile).

        The run-kind marker rides this existing field: a free-form string
        inside the signed deployment_profile / correlation_metadata blocks, so
        it is a value, not a wire-shape change, and the canonical sees it at
        every trace level and can refuse ``mock`` at admission
        (CIRISPersist#1040). A non-production run kind overrides the
        operator's declared value; otherwise the operator's value or the FSD
        §3.2 migration default "production".
        """
        return self._run_kind_marker() or self._deployment_type or "production"

    def _compute_instance_hash(self, fallback_id: Optional[str] = None) -> str:
        """Compute unique instance hash from the persist Engine's local signer.

        2.9.7 (second-signer removal): derived from the engine's federation
        signing pubkey (`engine.local_public_key_b64()`) — the SAME identity
        that signs traces + audit entries. This CHANGES the instance hash /
        DSAR-lens identifier from the pre-2.9.7 CIRISVerify-key derivation;
        accepted breakage, one signer identity.

        Must stay in sync with
        ciris_engine/logic/adapters/api/routes/my_data.py.

        Args:
            fallback_id: If the engine is unavailable, hash this ID instead (for tests)

        Returns:
            SHA-256 hash of the signer's raw public key bytes (first 16 chars),
            or hash of fallback_id if provided and no engine,
            or "unknown" if neither available.
        """
        derived = self._key_derived_instance_hash()
        if derived is not None:
            return derived

        # Fallback for tests/environments without a wired engine. Never a capture identity: see _capture_agent_id_hash.
        if fallback_id:
            return hashlib.sha256(fallback_id.encode()).hexdigest()[:16]

        return "unknown"

    def _key_derived_instance_hash(self) -> Optional[str]:
        """sha256(signer pubkey)[:16] from the persist Engine, cached once read; None without an engine."""
        if self._key_derived_hash is not None:
            return self._key_derived_hash
        try:
            from ciris_engine.logic.persistence.models.graph import get_persist_engine

            engine = get_persist_engine()
            if engine is not None:
                pubkey_bytes = base64.b64decode(engine.local_public_key_b64())
                self._key_derived_hash = hashlib.sha256(pubkey_bytes).hexdigest()[:16]
        except Exception as e:
            logger.debug(f"Could not compute instance hash from engine signer: {e}")
        return self._key_derived_hash

    def _capture_agent_id_hash(self) -> Optional[str]:
        """The agent_id_hash a captured component carries, or None: refuse the capture (fail closed).

        Only the key-derived hash names the agent on the wire. Without it the fallback is a hash of the agent's
        name, or "unknown", which many agents share and anyone can recompute, so the component is not captured:
        counted, and logged on the first refusal and then every SKIP_LOG_EVERY-th. ``allow_unkeyed_agent_id`` in
        config (tests only) keeps the old fallback.
        """
        derived = self._key_derived_instance_hash()
        if derived is not None:
            return derived
        if self._allow_unkeyed_agent_id:
            return self._agent_id_hash or self._compute_instance_hash()
        self._events_refused_unkeyed += 1
        if self._events_refused_unkeyed == 1 or self._events_refused_unkeyed % SKIP_LOG_EVERY == 0:
            logger.warning(
                f"[TRACE] refused {self._events_refused_unkeyed} event(s): no signing engine, so no key-derived "
                f"agent_id_hash; a trace is never captured under a name-derived or 'unknown' id"
            )
        return None

    def _anonymize_agent_id(self, agent_id: str) -> str:
        """Hash agent ID for privacy - prefers signing key, falls back to agent_id.

        In production, uses the signing key's public key for uniqueness.
        In tests (no signing key), falls back to hashing the agent_id.

        Args:
            agent_id: Raw agent identifier (template name, used as fallback)

        Returns:
            SHA-256 hash (first 16 chars) - from signing key if available, else from agent_id
        """
        return self._compute_instance_hash(fallback_id=agent_id)

    def get_capabilities(self) -> SimpleCapabilities:
        """Return service capabilities.

        Returns:
            SimpleCapabilities with send_deferral to receive WBD events
        """
        return SimpleCapabilities(
            actions=["send_deferral", "accord_metrics"],
            scopes=["accord_compliance"],
        )

    # Graph node id for the cumulative events_sent counter (persists the
    # total across sessions; survives the 2.9.6 fold rename).
    _EVENTS_TOTAL_NODE_ID = "accord_metrics/trace_events_total"

    def _load_persisted_events_total(self) -> int:
        """Load persisted cumulative events_sent from previous sessions."""
        try:
            from ciris_engine.logic.persistence.models.graph import get_graph_node
            from ciris_engine.schemas.services.graph_core import GraphScope

            node = get_graph_node(self._EVENTS_TOTAL_NODE_ID, GraphScope.LOCAL)
            if node and node.attributes:
                attrs = node.attributes
                # Handle both dict and object attribute access
                if isinstance(attrs, dict):
                    value = attrs.get("events_sent_total", 0)
                else:
                    value = getattr(attrs, "events_sent_total", 0)
                # Ensure we have a numeric type for int()
                if isinstance(value, (int, float)):
                    return int(value)
                elif isinstance(value, str) and value.isdigit():
                    return int(value)
        except Exception as e:
            logger.debug(f"Could not load persisted events total: {e}")
        return 0

    def _persist_events_total(self) -> None:
        """Persist cumulative events_sent to graph for survival across restarts."""
        try:
            from ciris_engine.logic.persistence.models.graph import add_graph_node
            from ciris_engine.logic.services.lifecycle.time.service import TimeService
            from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

            total = self._persisted_events_sent + self._events_sent
            node = GraphNode(
                id=self._EVENTS_TOTAL_NODE_ID,
                type=NodeType.CONFIG,
                scope=GraphScope.LOCAL,
                attributes={
                    # `key` is required for this NodeType.CONFIG node to be a
                    # valid ConfigNode — config_service.search("type:config")
                    # picks it up and ConfigNode.from_graph_node() does
                    # attrs["key"]. Without it, every config scan logged
                    # "Failed to convert node ... to ConfigNode: 'key'"
                    # (×100+ — a WARNING flood).
                    "key": self._EVENTS_TOTAL_NODE_ID,
                    "events_sent_total": total,
                    "last_updated": datetime.now(timezone.utc).isoformat(),
                },
                updated_by="accord_metrics_service",
                updated_at=datetime.now(timezone.utc),
            )
            time_service = TimeService()
            add_graph_node(node, time_service)
        except Exception as e:
            logger.debug(f"Could not persist events total: {e}")

    def _build_lens_client(self) -> Any:
        """Construct the substrate LensClient (REQUIRED in 2.9.6+).

        lens-core composes against the process-singleton persist Engine
        (constructed during persistence init, before adapters start) and
        signs via `engine.signer()` — the federation identity key. Raises
        RuntimeError when the substrate is unavailable: like persist/edge/
        verify, a missing lens-core blocks the trace surface the same way
        a missing persist blocks boot. (Platforms whose lens-core wheels
        are still in flight — Android/iOS/Windows — are release-gated on
        the upstream wheel asks, mirroring how persist/edge ship Chaquopy
        wheels.)
        """
        try:
            # One wheel (#896): LensClient re-hosts from ciris_server so the
            # trace pipeline shares the SAME persist Engine the agent runs on.
            # Pulling it from standalone ciris_lens_core (which Requires
            # ciris-persist) reinstalls a second persist wheel alongside the
            # one wheel — a dual-registry cohabitation that makes the seal's
            # signer key invisible to the agent's Engine.receive_and_persist
            # (verify_unknown_key). Fall back to standalone for partial dev envs.
            try:
                from ciris_server import LensClient  # type: ignore[import-not-found, import-untyped, unused-ignore]
            except ImportError:
                from ciris_lens_core import LensClient  # type: ignore[import-not-found, import-untyped, unused-ignore]
        except ImportError as e:
            raise RuntimeError(
                "LensClient is REQUIRED in 2.9.6+ (the observability "
                "orchestrator — CIRISAgent#866). It re-hosts from the "
                "ciris-server one wheel (#896); install ciris-server, or "
                "ciris-lens-core for partial dev envs. Import failed: " + str(e)
            ) from e

        # In the cohabitation path (the one taken: `engine=` is passed below) the wheel's LensClient gates each
        # seal on the config-fallback consent only (`consent_timestamp`), and ignores `consent_attesting_key_id`
        # (CIRISPersist#461). So the owner's capture switch reaches the seal through this constructor: the
        # service reads the switch (_capture_armed), and a client built while it is off is handed no timestamp.
        # The key id is still resolved and passed so the sovereign path is unchanged.
        try:
            from ciris_engine.logic.runtime.edge_runtime import get_federation_address

            consent_key_id: Optional[str] = get_federation_address()
        except Exception as e:
            logger.warning(f"Federation address unavailable for consent gate ({e}); config-fallback consent only")
            consent_key_id = None

        # The cross-wheel Engine handshake (CIRISLensCore#43.1, lens-core
        # 1.0.1+): pass the host's wheel-constructed Engine explicitly —
        # lens-core extracts the shared Arc via the CIRISPersist#109 capsule
        # accessors. Without it, lens-core's in-crate singleton (a different
        # static in its statically-bundled persist copy) cannot see this
        # Engine and construction fails in pip cohabitation.
        from ciris_engine.logic.persistence.models.graph import get_persist_engine

        engine = get_persist_engine()
        if engine is None:
            raise RuntimeError(
                "LensClient construction requires the persist Engine singleton — "
                "initialize_database() must run before the accord_metrics adapter starts."
            )

        # KEY DIAGNOSTICS (#896): lens traces are Ed25519-signed via the Engine
        # and v10's receive_and_persist verifies the signer key_id against the
        # registered federation keys, rejecting an unknown signer with
        # `verify_unknown_key`. 2.9.7: there is ONE signer identity — the
        # engine's local signer; the derived id is the federation-registered
        # form the substrate verifies against.
        try:
            _engine_local_kid = engine.local_key_id()
        except Exception as _e:  # noqa: BLE001
            _engine_local_kid = f"<err: {_e}>"
        try:
            _engine_derived_kid = engine.local_derived_key_id()
        except Exception as _e:  # noqa: BLE001
            _engine_derived_kid = f"<err: {_e}>"
        logger.info(
            "[LENS_KEY_DIAG] constructing LensClient: engine.local_key_id=%s | "
            "engine.local_derived_key_id=%s | "
            "consent_attesting_key_id(get_federation_address)=%s | trace_level=%s",
            _engine_local_kid,
            _engine_derived_kid,
            consent_key_id,
            self._trace_level.value,
        )

        # Run-kind marker (CIRISAgent#1244/#1245): mock/qa/battery when set,
        # else the operator's value (None = undeclared, unchanged from before).
        correlation_deployment_type: Optional[str] = self._run_kind_marker() or self._deployment_type or None
        # Mock LLM: seal + sign + tee, but never persist into the replicable
        # federation store (see MockLocalOnlyEngine). Recorded so a mock that
        # latches after this build forces a rebuild (_ensure_mock_local_only).
        from ciris_engine.logic.utils.mock_llm_guard import is_mock_llm_active

        self._lens_local_only = is_mock_llm_active()
        lens_engine: Any = engine
        full_local_only = getattr(self, "_full_local_only", False)
        if self._lens_local_only or full_local_only:
            lens_engine = MockLocalOnlyEngine(engine, full_local_only=full_local_only and not self._lens_local_only)
        # The consent this client is built with. The cohabitation seal gate reads
        # only this config-fallback consent, so a client built without it answers
        # every seal consent_blocked; _process_single_event skips building
        # components for it (see _skip_capture_without_consent).
        self._lens_consent_armed = bool(self._consent_given)
        # Stamp what the trace is (Persist; Server 0.6, 2026-12-04). The server's default stamp is "3.2.0", and persist
        # counts people only from traces stamped 4.0.0, so a 4.0.0-format trace sealed under the default would count
        # no one. The constructor's stamp reaches every trace this client seals. Passed only where the server lists
        # the version: on an older server the argument is left out and the seal is as it was.
        written = self._written_format = self._trace_format()
        stamp: Dict[str, Any] = {"trace_schema_version": written} if _server_seals_trace_format(written) else {}
        try:
            return LensClient(
                self._consent_timestamp if self._consent_given else None,
                self._trace_level.value,
                engine=lens_engine,
                deployment_profile=self._build_deployment_profile(),
                **stamp,
                consent_attesting_key_id=consent_key_id,
                local_copy_dir=str(self._local_copy_dir) if self._local_copy_dir else None,
                deployment_region=self._deployment_region or None,
                deployment_type=correlation_deployment_type,
                agent_role=self._agent_role or None,
                agent_template=self._agent_template or None,
                share_location=self._share_location_in_traces,
                user_location=self._user_location or None,
                user_timezone=self._user_timezone or None,
                user_latitude=self._user_latitude,
                user_longitude=self._user_longitude,
            )
        except Exception as e:
            raise RuntimeError(
                f"LensClient construction failed: {type(e).__name__}: {e}. "
                "The persist Engine singleton must be initialized before "
                "the accord_metrics adapter starts."
            ) from e

    async def start(self) -> None:
        """Start the service: substrate client + stream subscription."""
        # Load persisted event count from previous sessions
        self._persisted_events_sent = self._load_persisted_events_total()
        if self._persisted_events_sent:
            logger.info(f"   Loaded persisted events total: {self._persisted_events_sent}")

        logger.info("=" * 70)
        logger.info(" ACCORD METRICS SERVICE STARTING (LensCore substrate)")
        logger.info(f"   Consent given: {self._consent_given}")
        logger.info(f"   Consent timestamp: {self._consent_timestamp or 'NOT SET'}")
        logger.info(f"   Trace level: {self._trace_level.value}")

        # Set agent_id from constructor if provided and not already set
        if self._initial_agent_id and not self._agent_id_hash:
            self.set_agent_id(self._initial_agent_id)
            logger.info(f"   Agent ID set from constructor: {self._initial_agent_id}")

        # Capture follows the owner's switch on the node (node configuration, key traces.capture). Read it
        # BEFORE building the LensClient, so a boot with the switch on seals from the first thought and a boot
        # with it off builds a client that seals nothing.
        armed, consent_source = self._capture_armed()
        self._apply_capture(armed)
        self._last_consent_recheck = time.monotonic()

        # REQUIRED substrate leg — raises if unavailable (see docstring)
        self._lens = self._build_lens_client()
        logger.info(" [OK] LensClient constructed (capture→seal→sign→persist owned by substrate)")

        # ONE authoritative, greppable consent one-liner (rides logcat →
        # mobile pull-logs). This is check (a) of the trace-consent validation
        # recipe (FSD/TRACE_CONSENT.md).
        self._log_consent_resolution(consent_source)
        logger.info("=" * 70)

        # Subscribe to reasoning_event_stream for trace capture.
        # Capture happens regardless of consent — lens-core's consent gate
        # decides at each seal (a recant between two seals is enforced at
        # the very next ACTION_RESULT).
        try:
            from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream

            self._reasoning_queue = asyncio.Queue(maxsize=REASONING_QUEUE_MAXSIZE)
            reasoning_event_stream.subscribe(self._reasoning_queue)
            self._reasoning_task = asyncio.create_task(self._process_reasoning_events())
            logger.info(f"[OK] SUBSCRIBED to reasoning_event_stream (queue maxsize={REASONING_QUEUE_MAXSIZE})")
        except Exception as e:
            logger.error(f"[FAIL] FAILED to subscribe to reasoning_event_stream: {e}")
            logger.error("   Traces will NOT be captured!")

        self._sweep_task = asyncio.create_task(self._periodic_sweep())

    async def is_healthy(self) -> bool:
        """Whether trace capture is operating.

        Every registered service must be health-checkable. Without this the API
        health check cannot ask, `check_provider_health` returns None, and the
        provider counts as NOT healthy on every poll (#943) — four adapter
        services lacking it held a working agent at 15/19 and reported
        "critical" purely from missing methods.

        Reports the real capability: a lens client. Capture is this service's
        whole job and it needs that client to ship anything, so its presence is
        the honest signal. Note this service is registered as a `wise_authority`
        provider, which is itself questionable (see the registration warning in
        routes/system/helpers.py) — but while it IS registered there, it must be
        askable like everything else.
        """
        return self._lens is not None

    async def stop(self) -> None:
        """Stop the service: final sweep + stats."""
        logger.info("=" * 70)
        logger.info(" ACCORD METRICS SERVICE STOPPING")
        logger.info(f"   Traces completed: {self._traces_completed}")

        # Unsubscribe from reasoning_event_stream
        if self._reasoning_queue:
            try:
                from ciris_engine.logic.infrastructure.step_streaming import reasoning_event_stream

                reasoning_event_stream.unsubscribe(self._reasoning_queue)
                logger.info("   Unsubscribed from reasoning_event_stream")
            except Exception as e:
                logger.debug(f"Could not unsubscribe from reasoning_event_stream: {e}")

        for task in (self._reasoning_task, self._sweep_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass  # Expected - we initiated the cancellation

        # Final orphan sweep + persist the cumulative counter
        if self._lens is not None:
            try:
                purged = await asyncio.to_thread(self._lens.orphan_sweep, int(self._orphan_trace_max_age))
                if purged:
                    logger.info(f"   Final orphan sweep purged {purged} in-flight trace(s)")
            except Exception as e:
                logger.debug(f"Final orphan sweep failed: {e}")
        self._persist_events_total()

        logger.info(" ACCORD METRICS FINAL STATS")
        logger.info(f"   Traces completed: {self._traces_completed}")
        logger.info(f"   Trace events persisted: {self._events_sent}")
        logger.info(f"   Consent-blocked seals: {self._traces_consent_blocked}")
        logger.info(f"   Events received: {self._events_received}")
        logger.info("=" * 70)

    @staticmethod
    def _classify_failure(exc: BaseException) -> CaptureHealthState:
        """Map an exception to the degraded state class it drives (#933).

        ``verify_unknown_key`` (persist's unknown-signer rejection at
        ``Engine.receive_and_persist``) is the post-fold analog of the
        2.7.x HTTP 401: an auth/registration failure retrying cannot fix.
        Everything else is presumed transient/retryable.
        """
        if _AUTH_FAILURE_MARKER in str(exc):
            return CaptureHealthState.DEGRADED_AUTH
        return CaptureHealthState.DEGRADED

    def _record_failure(self, streak: FailureStreak, exc: BaseException, context: str) -> None:
        """Count a failure; log ONLY on a state transition (#933).

        The first failure of a streak (or a change of failure class
        mid-streak) logs one ERROR naming the remedy. Steady-state failures
        increment counters (surfaced by get_metrics) and emit a DEBUG
        one-liner instead of an ERROR+traceback per attempt.
        """
        streak.consecutive_failures += 1
        streak.total_failures += 1
        streak.last_error_class = type(exc).__name__
        streak.last_error_message = str(exc)[:300]
        new_state = self._classify_failure(exc)
        if streak.state is not new_state:
            streak.state = new_state
            if new_state is CaptureHealthState.DEGRADED_AUTH:
                # ONE stable ERROR line, no traceback: the cause is known
                # and the remedy is named — a traceback per attempt is the
                # exact #933 anti-pattern.
                logger.error(
                    "[ACCORD_HEALTH] %s DEGRADED (auth) — %s: %s: %s. The engine signer key is "
                    "not registered with the trace verifier (verify_unknown_key). Remedy: register "
                    "the federation signing key with the lens/persist backend (lens collector "
                    "migration or node re-key). Capture keeps running and the service recovers "
                    "automatically once the key is accepted — no restart needed. Further failures "
                    "are counted, not logged (see get_metrics).",
                    streak.domain,
                    context,
                    type(exc).__name__,
                    exc,
                )
            else:
                logger.error(
                    "[ACCORD_HEALTH] %s DEGRADED — %s: %s: %s. First failure of this streak; "
                    "further failures are counted, not logged (see get_metrics).",
                    streak.domain,
                    context,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
        else:
            streak.suppressed_log_count += 1
            logger.debug(
                "[ACCORD_HEALTH] %s still %s (streak=%d): %s: %s",
                streak.domain,
                streak.state.value,
                streak.consecutive_failures,
                type(exc).__name__,
                exc,
            )

    def _record_success(self, streak: FailureStreak) -> None:
        """Close a failure streak; log the recovery transition once (#933)."""
        if streak.state is CaptureHealthState.HEALTHY:
            return
        logger.info(
            "[ACCORD_HEALTH] %s RECOVERED after %d consecutive failure(s) "
            "(%d repeat log line(s) suppressed; last error: %s: %s)",
            streak.domain,
            streak.consecutive_failures,
            streak.suppressed_log_count,
            streak.last_error_class,
            streak.last_error_message,
        )
        streak.state = CaptureHealthState.HEALTHY
        streak.consecutive_failures = 0
        streak.suppressed_log_count = 0

    async def _periodic_sweep(self) -> None:
        """Pace the substrate orphan sweep + events-total persistence.

        Orphaned in-flight traces (no ACTION_RESULT) are ephemeral by
        design — no action means it never happened; the substrate purges
        them after `_orphan_trace_max_age` rather than force-emitting
        partial traces.

        Failure hygiene (#933): this is the only timer-driven loop left in
        the service. While failing it backs off exponentially (base = the
        configured sweep interval, ×SWEEP_BACKOFF_MULTIPLIER per
        consecutive failure, capped at SWEEP_BACKOFF_MAX_SECONDS) and logs
        only the streak's first failure; a clean pass logs recovery once
        and resets the cadence.
        """
        try:
            while True:
                try:
                    await asyncio.sleep(self._sweep_interval_current)
                    if self._lens is not None:
                        purged = await asyncio.to_thread(self._lens.orphan_sweep, int(self._orphan_trace_max_age))
                        if purged:
                            logger.warning(
                                f"⏰ [{self._adapter_instance_id}] Substrate purged {purged} orphan "
                                f"trace(s) (no ACTION_RESULT after {self._orphan_trace_max_age:.0f}s). "
                                "This usually means the upstream ACTION_COMPLETE broadcast was severed."
                            )
                        # Age out our open-thought mirror in lockstep: the
                        # substrate purge tells us a count, not which ids, so
                        # drop entries past the same orphan age.
                        cutoff = time.monotonic() - self._orphan_trace_max_age
                        stale = [tid for tid, opened in self._open_thoughts.items() if opened < cutoff]
                        for tid in stale:
                            self._open_thoughts.pop(tid, None)
                    self._persist_events_total()
                    # 933: a clean pass closes any failure streak and resets
                    # the backed-off cadence (no-op while healthy).
                    self._record_success(self._sweep_streak)
                    self._sweep_interval_current = self._sweep_interval
                except Exception as e:
                    if isinstance(e, asyncio.CancelledError):
                        raise  # Re-raise to exit cleanly
                    # 933: transition-logged, steady-state-counted — no
                    # fixed-cadence traceback spam while the substrate is
                    # down. Back off up to the cap; never below the
                    # configured interval.
                    self._record_failure(self._sweep_streak, e, "periodic sweep")
                    self._sweep_interval_current = max(
                        self._sweep_interval,
                        min(
                            self._sweep_interval_current * SWEEP_BACKOFF_MULTIPLIER,
                            SWEEP_BACKOFF_MAX_SECONDS,
                        ),
                    )
        except asyncio.CancelledError:
            pass  # Clean exit on cancellation

    async def _process_reasoning_events(self) -> None:
        """Process reasoning events from the stream and build traces."""
        logger.info(" Starting reasoning event processor - listening for H3ERE pipeline events")
        events_processed = 0

        # Ensure queue is initialized (mypy hint)
        if self._reasoning_queue is None:
            logger.error("Reasoning queue not initialized")
            return

        try:
            while True:
                try:
                    # Wait for next event with timeout to check for cancellation
                    event_data = await asyncio.wait_for(self._reasoning_queue.get(), timeout=1.0)
                    events_processed += 1
                    logger.debug(f" RECEIVED reasoning event #{events_processed}: {type(event_data).__name__}")
                    await self._handle_reasoning_event(event_data)
                except asyncio.TimeoutError:
                    # No event, just continue waiting
                    continue
                except asyncio.CancelledError:
                    raise  # Re-raise to exit cleanly
                except Exception as e:
                    # Check if event loop is gone (e.g., during shutdown/test teardown)
                    err_str = str(e).lower()
                    if "no running event loop" in err_str or "event loop is closed" in err_str:
                        logger.debug("Event loop closed, stopping reasoning event processor")
                        break
                    logger.error(f"Error processing reasoning event: {e}")
        except asyncio.CancelledError:
            logger.info(f"Reasoning event processor cancelled (processed {events_processed} events)")

    async def _handle_reasoning_event(self, event_data: Dict[str, Any]) -> None:
        """Handle a single reasoning event and add to appropriate trace.

        Args:
            event_data: ReasoningStreamUpdate dict from step_streaming
        """
        # Extract events from stream update
        events = event_data.get("events", [])
        logger.debug(f"Handling event_data with {len(events)} events")
        for event in events:
            # Per-event isolation: one bad event must not drop the rest of
            # the stream update (which may include the ACTION_RESULT seal).
            try:
                await self._process_single_event(event)
            except Exception as e:
                if self._is_expected_mock_refusal(e):
                    self._record_mock_refusal(event)
                    continue
                self._events_failed += 1
                # 933: transition-logged, steady-state-counted. The failed
                # event is DROPPED, never re-queued — capture attempts are
                # paced by the reasoning stream itself (no timer), so a
                # persistent substrate fault (e.g. verify_unknown_key while
                # the backend does not know the signer key) cannot become a
                # fixed-cadence retry hot loop; the next reasoning event is
                # the re-probe, and recovery is automatic.
                self._record_failure(
                    self._capture_streak,
                    e,
                    f"capture failed for event {event.get('event_type', '?')} "
                    f"(thought {event.get('thought_id', '?')})",
                )

    def _is_expected_mock_refusal(self, exc: Exception) -> bool:
        """The substrate refused a mock-LLM trace while the mock guard is active.

        Since ciris-server 0.5.226 lens-core tees the sealed trace to the local
        copy FIRST and then refuses to persist it (`trace_mock_llm_refused`,
        CIRISServer#766/#767; CIRISAgent#1244: the local tee is the one allowed
        sink for mock output). Under the mock guard that refusal is the design,
        not a failure. With a real LLM the same refusal would be an anomaly,
        and it stays on the failure path.
        """
        return self._lens_local_only is True and MOCK_LLM_REFUSAL_TOKEN in str(exc)

    def _record_mock_refusal(self, event: Dict[str, Any]) -> None:
        thought_id = str(event.get("thought_id", ""))
        self._open_thoughts.pop(thought_id, None)
        self._traces_mock_refused += 1
        if self._traces_mock_refused == 1:
            logger.info(
                "[SEAL] mock-LLM trace teed to the local copy and not persisted, by design "
                "(CIRISAgent#1244); further mock refusals are counted (traces_mock_refused), not logged"
            )
        # A refusal by design closes no failure streak and opens none.
        self._record_success(self._capture_streak)

    async def _process_single_event(self, event: Dict[str, Any]) -> None:
        """Normalize one reasoning event and feed it to the substrate.

        The agent-side half of the lens-core client-emit contract: map the
        event to the `capture_event` component shape (event_type /
        thought_id / timestamp / agent_id_hash / task_id / trace_level /
        data) with `_extract_component_data` building `data` under the
        configured trace-level gating. Everything downstream — partial
        trace assembly, attempt_index injection, seal on ACTION_RESULT,
        consent gate, canonical bytes, Ed25519 signature, tee, persistence
        — is the substrate's.
        """
        raw_event_type = event.get("event_type", "")
        # Handle both enum objects and strings
        if hasattr(raw_event_type, "value"):
            event_type = raw_event_type.value.upper()  # 'thought_start' -> 'THOUGHT_START'
        else:
            event_type = str(raw_event_type).replace("ReasoningEvent.", "")

        thought_id = event.get("thought_id", "")
        if not thought_id:
            logger.debug(f"Ignoring event without thought_id: {event_type}")
            return

        self._events_received += 1

        # Follow the owner's capture switch (throttled): turned on after boot, the client is rebuilt here so this
        # event captures into it; turned off, the rebuilt client seals nothing and the event is skipped below.
        self._follow_capture_switch()
        if event_type == "THOUGHT_START":
            self._learn_agent_id()

        if self._lens is None:
            # start() raises when the substrate is unavailable, so this only
            # happens if events arrive before start() — drop with a debug.
            logger.debug("LensClient not ready; dropping event %s", event_type)
            return

        if self._lens_consent_armed is False:
            self._skip_capture_without_consent(event_type, thought_id)
            return

        self._ensure_mock_local_only()

        # Component building (extraction, egress-schema enforcement) and the
        # seal's Ed25519+DB work both run on a worker thread, not the event
        # loop: under a burst they are the bulk of this path's CPU, and on the
        # loop they stalled HTTP intake for seconds at a time. _capture_lock
        # serializes against send_deferral (a separate task) so the substrate
        # sees a strict FIFO — its attempt_index counters and seal ordering
        # depend on it.
        started = time.monotonic()
        async with self._capture_lock:
            outcome = await asyncio.to_thread(self._build_and_capture, event_type, thought_id, event)
        record_round_phase(RoundPhase.TRACE_CAPTURE, time.monotonic() - started)
        # 933: a successful substrate round-trip closes any failure streak
        # (logs the recovery transition once; no-op while healthy).
        self._record_success(self._capture_streak)
        kind = outcome.get("outcome", "")

        if kind == "opened":
            self._open_thoughts[thought_id] = time.monotonic()
        elif kind == "not_kept" or (kind == "sealed_and_persisted" and outcome.get("path") == "host_declined"):
            # ("not_kept" is the outcome's own name from the server build after 25e82372; that wheel says
            # "sealed_and_persisted" with path "host_declined".)
            # Sealed and written to the local copy, but the store kept nothing (the mock guard or a harness's
            # full_traces instance: MockLocalOnlyEngine). Not logged as "[SEAL] sealed": a reader of that line
            # (the admission gate) would look for a trace the node does not hold.
            self._open_thoughts.pop(thought_id, None)
            self._traces_completed += 1
            self._traces_not_kept = getattr(self, "_traces_not_kept", 0) + 1
            if getattr(self, "_lens_local_only", False):
                why = "mock"
            elif getattr(self, "_full_local_only", False):
                why = "full_local"
            else:
                why = "host"
            logger.info(
                f"[SEAL] NOT KEPT thought={thought_id} trace_id={outcome.get('trace_id')} "
                f"path={outcome.get('path')} reason={why} (local copy only; nothing entered the store)"
            )
        elif kind == "sealed_and_persisted":
            self._open_thoughts.pop(thought_id, None)
            self._traces_completed += 1
            if int(outcome.get("signatures_verified", 0)) > 0:
                self._traces_signed += 1
            inserted = int(outcome.get("trace_events_inserted", 0))
            self._events_sent += inserted
            self._last_send_time = datetime.now(timezone.utc)
            logger.info(
                f"[SEAL] sealed thought={thought_id} trace_id={outcome.get('trace_id')} "
                f"✅ TRACE SEALED #{self._traces_completed} "
                f"({inserted} trace_events, {outcome.get('signatures_verified', 0)} signature(s) verified)"
            )
            # The node's own word on sharing this trace ("shared" | "not_consented:..." |
            # "refused:<token>"). A local fact only: it does not say another node holds it.
            logger.info(
                f"[SHARE] thought={thought_id} trace_id={outcome.get('trace_id')} shared={outcome.get('shared')}"
            )
            # Tee the CEG carriers on SEAL — never gated on delivery.
            self._tee_ceg_on_seal(
                thought_id,
                outcome.get("trace_id"),
                observed_skipped=outcome.get("ethical_faculties_skipped"),
            )
        elif kind == "consent_blocked":
            self._open_thoughts.pop(thought_id, None)
            self._traces_consent_blocked += 1
            # WARNING (not debug): a skipped seal is the exact silent failure the
            # RCA chased — no trace_events row, no error. Greppable in pull-logs
            # as `[SEAL] SKIPPED`. The switch is followed at the top of the event path, so this fires only
            # for a thought already open when capture was turned off.
            logger.warning(
                f"[SEAL] SKIPPED thought={thought_id} reason=no-consent "
                f"(substrate reason={outcome.get('reason')}): trace capture is off on the node (traces.capture)"
            )
        elif kind == "rejected":
            self._events_rejected += 1
            logger.warning(f" Substrate rejected unknown event_type {outcome.get('raw')!r} (thought {thought_id})")
        # "appended" needs no bookkeeping

    def _build_component(
        self, event_type: str, thought_id: str, event: Dict[str, Any], agent_id_hash: str
    ) -> Dict[str, Any]:
        """The `capture_event` component for one reasoning event (worker thread)."""
        data = self._extract_component_data(event_type, event)
        names = self._names(event)
        if self._trace_level != TraceDetailLevel.FULL_TRACES:
            shape(data, names, name_the_room=self._run_kind() not in self.PRODUCTION_RUN_KINDS)
        elif event_type == "ACTION_RESULT":
            key = names.task_key()
            data["digest_key"] = key.hex() if key else None
        if not self._writes_current_format():
            for member in MEMBERS_NEW_IN_THE_FORMAT:
                data.pop(member, None)
        return {
            "event_type": event_type,
            "thought_id": thought_id,
            "timestamp": event.get("timestamp", datetime.now(timezone.utc).isoformat()),
            "agent_id_hash": agent_id_hash,
            "task_id": event.get("task_id"),
            "trace_level": self._trace_level.value,
            # #986: the #983 conscience-guidance mode must be auditable FROM THE
            # ARTIFACT — arm D's void condition is trace-audit-based, and an env
            # var that left no trace cannot be audited. Per-component because
            # the batch envelope is substrate-assembled (LensClient exposes no
            # metadata surface today; top-level field is a .155 ask). Every
            # event in every batch and every CEG seal therefore carries which
            # side of the CC 3.4.5 line the process ran on.
            "conscience_guidance_mode": _conscience_guidance_mode_for_batch(),
            "data": self._signed_data(event_type, data),
        }

    def _build_and_capture(self, event_type: str, thought_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
        """Build the component and hand it to the substrate (runs in a worker thread)."""
        lens = self._lens
        if lens is None:  # stopped between the check on the loop and this thread
            return {"outcome": "dropped"}
        agent_id_hash = self._capture_agent_id_hash()
        if agent_id_hash is None:
            return {"outcome": "dropped"}
        outcome: Dict[str, Any] = lens.capture_event(self._build_component(event_type, thought_id, event, agent_id_hash))
        return outcome

    def _skip_capture_without_consent(self, event_type: str, thought_id: str) -> None:
        """Drop an event the substrate could only answer consent_blocked.

        The client was built without trace consent, so its seal gate refuses
        every trace; building the component first (extraction, egress schema,
        signing input) was pure cost — under a burst, the largest single block
        of event-loop time. Nothing reaches the substrate, so nothing is teed
        or persisted, exactly as before. The self-heal above runs first, so a
        grant that lands mid-run rebuilds the client and the next event
        captures normally.

        Each would-be seal (the ACTION_RESULT) is still counted as
        consent-blocked; the `[SEAL] SKIPPED` warning is logged for the first
        and then every SKIP_LOG_EVERY-th, so a burst does not flood the log.
        """
        self._events_skipped_no_consent += 1
        if event_type != "ACTION_RESULT":
            return
        self._open_thoughts.pop(thought_id, None)
        self._traces_consent_blocked += 1
        if self._traces_consent_blocked == 1 or self._traces_consent_blocked % SKIP_LOG_EVERY == 0:
            logger.warning(
                f"[SEAL] SKIPPED thought={thought_id} reason=no-consent "
                f"({self._traces_consent_blocked} trace(s) so far, {self._events_skipped_no_consent} event(s) "
                f"not built) — opt in via wizard or Data & Privacy → Send traces"
            )

    def _declared_condition(self) -> Optional[str]:
        """The research condition the operator DECLARED, if any.

        Read from the research-override manifest, which is gated on
        CIRIS_RESEARCH_PROMPT_OVERRIDES + CIRIS_TESTING_MODE. Absent outside a
        research run, which is the normal case.
        """
        try:
            import json as _json
            import os as _os

            path = _os.environ.get("CIRIS_RESEARCH_PROMPT_OVERRIDES")
            if not path or _os.environ.get("CIRIS_TESTING_MODE", "").lower() != "true":
                return None
            with open(path, encoding="utf-8") as fh:
                declared = _json.load(fh).get("condition")
            return str(declared) if declared is not None else None
        except Exception:  # noqa: BLE001 — a manifest problem must not break the seal
            return None

    def _condition_attestation(self, observed_skipped: Optional[bool]) -> Optional[Dict[str, Any]]:
        """Bind the DECLARED research condition to the OBSERVED runtime state.

        WHY THIS IS IN THE SEAL AND NOT A CHECK.

        A research arm's condition is currently an unverified self-report: a run
        labelled (c) with the faculties disabled by hand satisfies every rule and
        produces fabricated-looking scalars under a clean manifest. Deriving the
        condition post-hoc catches it — but a post-hoc gate fires AFTER the
        compute is spent, which creates pressure to reclassify the run rather
        than discard it. A gate someone can talk past is weaker than evidence
        they would have to talk over.

        So the contradiction is recorded HERE, inside the PQC-signed carrier,
        at the moment of sealing. Overriding the classification later is still
        possible — it is just no longer invisible, because the signed artifact
        says what the runtime actually did. Tampering with that is detectable by
        construction.

        `ethical_faculties_skipped` is the observable: it now reflects whether
        anything was actually measured (it was hardcoded False until this
        release, so it could never report the thing it names).
        """
        declared = self._declared_condition()
        if declared is None and observed_skipped is None:
            return None
        # (b) = design declared, pipeline off. (c) = declared and running.
        implied = None
        if observed_skipped is True:
            implied = "b"
        elif observed_skipped is False:
            implied = "c"
        contradicts = bool(declared and implied and declared != implied)
        return {
            "declared_condition": declared,
            "observed_ethical_faculties_skipped": observed_skipped,
            "implied_condition": implied,
            "contradicts_declaration": contradicts,
            "note": (
                "declared is operator self-report; implied is derived from runtime state. "
                "A true contradicts_declaration means the cohort must not be scored under "
                "the declared arm."
            ),
        }

    def _tee_ceg_on_seal(
        self, thought_id: str, trace_id: Optional[str], observed_skipped: Optional[bool] = None
    ) -> None:
        """Write the sealed CEG carriers to disk as SIGNED, WIRE-READY envelopes.

        Two properties, both load-bearing:

        1. WRITTEN ON SEAL, NEVER ON SHIP. The substrate's own local-copy tees a
           batch only when that batch ships, so an unreachable canonical yielded
           zero local trace files while the rows sat sealed in persist. Local
           capture must not depend on remote reachability — offline is exactly
           when the corpus matters most.

        2. FULL PQC WIRE FORM. Every column is captured, including
           scrub_signature_classical / scrub_signature_pqc / scrub_key_id /
           scrub_timestamp / original_content_hash / persist_row_hash. An
           envelope without its signatures is not importable into the mesh; it
           is a transcript. What lands here is what a peer would receive and
           can verify.

        Bytes are hex-encoded so the JSON round-trips losslessly.

        OPT-IN ONLY (CIRIS_ACCORD_METRICS_CEG_SEAL_TEE). Reading the carriers
        means opening a SECOND SQLite connection — Python's sqlite3 — against
        the very database the Rust persist engine holds open for writing, from
        inside the same process. Those are two independently-linked copies of
        the SQLite library, and WAL's shared-memory index assumes exactly one
        per process; the pair is unsupported and takes the process down hard
        (no traceback, mid-log-line). Staged QA hit it reproducibly on the
        sqlite leg, dying inside the 7th tee while the postgres leg — where
        the connect fails fast because there is no SQLite file — ran clean.
        So this stays off unless a research capture asks for it, and the
        normal QA/production path never opens the second handle.
        """
        if not self._ceg_seal_tee_enabled:
            logger.debug(
                "CEG seal tee disabled (set CIRIS_ACCORD_METRICS_CEG_SEAL_TEE=true to enable); thought=%s",
                thought_id,
            )
            return
        if not self._local_copy_dir:
            logger.warning(
                f"⚠️ [{self._adapter_instance_id}] CEG seal NOT teed (no local_copy_dir) "
                f"thought={thought_id} — set local_copy_dir in adapter config or "
                f"CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR"
            )
            return
        if not trace_id:
            logger.warning(
                f"⚠️ [{self._adapter_instance_id}] CEG seal NOT teed (seal returned no trace_id) "
                f"thought={thought_id}"
            )
            return
        try:
            # The persist Engine is a Rust PyO3 object with no Python DBAPI
            # handle, so read the SQLite file directly, READ-ONLY. The runtime
            # holds it in WAL mode; a read-only URI connection is safe alongside
            # the writer and cannot disturb it.
            import sqlite3

            from ciris_engine.logic.config.db_paths import get_sqlite_db_full_path

            db_path = get_sqlite_db_full_path()
            like = f"%{trace_id}%"
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                cur = conn.execute(
                    "SELECT * FROM federation_attestations " "WHERE CAST(attestation_envelope AS TEXT) LIKE ?",
                    (like,),
                )
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall()
            finally:
                conn.close()
            if not rows:
                logger.warning(
                    f"⚠️ [{self._adapter_instance_id}] CEG seal teed NOTHING: no federation_attestations "
                    f"row matches trace_id={trace_id}. The seal reported success but no carrier row "
                    f"exists — that is a source-side defect, not a capture one."
                )
                return

            def _enc(v: object) -> object:
                if isinstance(v, (bytes, bytearray)):
                    return {"__hex__": bytes(v).hex()}
                return v

            ceg_rows = []
            for r in rows:
                d = {c: _enc(v) for c, v in zip(cols, r)}
                env = d.get("attestation_envelope")
                if isinstance(env, (str, bytes, bytearray)):
                    try:
                        d["attestation_envelope"] = json.loads(
                            env.decode() if isinstance(env, (bytes, bytearray)) else env
                        )
                    except Exception:  # noqa: BLE001 — keep the raw form if it is not JSON
                        pass
                ceg_rows.append(d)

            signed = sum(1 for d in ceg_rows if d.get("scrub_signature_classical") or d.get("scrub_signature_pqc"))
            payload = {
                "thought_id": thought_id,
                "trace_id": trace_id,
                "adapter_instance": self._adapter_instance_id,
                "trace_level": self._trace_level.value,
                "wire_form": "federation_attestations row, all columns, bytes hex-encoded as {__hex__: ...}",
                "signed_rows": signed,
                "condition_attestation": self._condition_attestation(observed_skipped),
                "ceg_rows": ceg_rows,
            }
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(trace_id))[:120]
            out = self._local_copy_dir / f"ceg-seal-{safe}.json"
            out.write_text(json.dumps(payload, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
            if signed == 0:
                logger.warning(
                    f"⚠️ [{self._adapter_instance_id}] CEG seal teed {out.name} but {len(ceg_rows)} row(s) "
                    f"carry NO scrub signature — not mesh-importable as-is (PQC scrub may still be pending)"
                )
            else:
                logger.info(
                    f"📂 [{self._adapter_instance_id}] CEG seal teed: {out.name} — "
                    f"{len(ceg_rows)} carrier row(s), {signed} signed, full wire envelope "
                    f"(written on SEAL, independent of delivery)"
                )
        except Exception as exc:  # noqa: BLE001 — capture must never break the seal
            logger.warning(
                f"⚠️ [{self._adapter_instance_id}] CEG seal tee FAILED trace_id={trace_id}: "
                f"{type(exc).__name__}: {exc}"
            )

    def _ensure_mock_local_only(self) -> None:
        """Rebuild the LensClient over MockLocalOnlyEngine if the mock latched late.

        One-way, like the latch: once the mock LLM is active in this process, no
        later seal may reach the federation store (CIRISAgent#1244).
        """
        if self._lens is None or self._lens_local_only is not False:
            return
        from ciris_engine.logic.utils.mock_llm_guard import is_mock_llm_active

        if is_mock_llm_active():
            logger.info("[MOCK-GUARD] mock LLM latched after LensClient build; rebuilding as local-only")
            self._lens = self._build_lens_client()

    #: The run kinds in which an agent serves people: the only ones where a benefit can change hands.
    PRODUCTION_RUN_KINDS = frozenset({"production", "prod-personal", "prod-managed"})
    #: The actions that hand the requester something: a reply or an act.
    BENEFIT_ACTIONS = frozenset({"speak", "tool"})

    #: The context manifest's PolicyFacts carried flat on ACTION_RESULT.
    MANIFEST_FACT_MEMBERS: Tuple[str, ...] = (
        "signed_guidance_in_force",
        "amendment_in_force",
        "id_scoped",
        "advisory_rule",
    )
    #: In-flight thoughts whose facts are held; a thought that never reaches ACTION_RESULT is dropped oldest first.
    MANIFEST_FACTS_MAX_THOUGHTS = 4096

    #: profile_in_force_status for a thought whose snapshot holds no identity profile (the identity was not read from
    #: the graph, or the thought had no context event); the other values are IdentityProfileStatus.
    PROFILE_NOT_LOADED = "not_loaded"

    @classmethod
    def _profile_in_force(cls, snapshot: Any) -> Tuple[Optional[str], str]:
        """(digest, status) of the identity profile in force in this snapshot; digest None when none is in force.

        In force: the profile check found a chain whose expected digest equals what the node holds (base link plus
        the amendments counted in force: status verified, or contested with the uncontested links counted). An
        unanchored profile, or one whose held text does not match its rows, has none in force; the status says
        which.
        """
        identity = snapshot.get("agent_identity") if isinstance(snapshot, dict) else None
        profile = identity.get("profile") if isinstance(identity, dict) else None
        if not isinstance(profile, dict):
            return None, cls.PROFILE_NOT_LOADED
        status = profile.get("status")
        status = getattr(status, "value", status)
        if status not in PROFILE_IN_FORCE_STATUSES:
            return None, cls.PROFILE_NOT_LOADED
        held, expected = profile.get("profile_digest"), profile.get("expected_profile_digest")
        return (held if isinstance(held, str) and held and held == expected else None), str(status)

    def _profiles_in_force_by_thought(self) -> Dict[str, Tuple[Optional[str], str]]:
        """Each thought's profile in force at context gathering, until its ACTION_RESULT; created on first use."""
        held: Optional[Dict[str, Tuple[Optional[str], str]]] = getattr(self, "_thought_profile_in_force", None)
        if held is None:
            held = {}
            self._thought_profile_in_force = held
        return held

    def _hold_profile_in_force(self, thought_id: str, snapshot: Any) -> None:
        if not thought_id:
            return
        by_thought = self._profiles_in_force_by_thought()
        by_thought.pop(thought_id, None)
        while len(by_thought) >= self.MANIFEST_FACTS_MAX_THOUGHTS:
            by_thought.pop(next(iter(by_thought)))
        by_thought[thought_id] = self._profile_in_force(snapshot)

    def _manifest_facts_by_thought(self) -> Dict[str, Dict[str, Any]]:
        """The held facts; created on first use so a service built without ``__init__`` (tests) still has them."""
        held = getattr(self, "_thought_manifest_facts", None)
        if held is None:
            held = {}
            self._thought_manifest_facts = held
        return held

    def _fold_manifest_facts(self, thought_id: str, manifest: Any) -> None:
        """Fold one model call's context manifest into its thought's facts (called for every LLM_CALL)."""
        data = manifest if isinstance(manifest, dict) else getattr(manifest, "model_dump", lambda **_: None)(mode="json")
        if not thought_id or not isinstance(data, dict):
            return
        by_thought = self._manifest_facts_by_thought()
        held = by_thought.get(thought_id)
        if held is None:
            while len(by_thought) >= self.MANIFEST_FACTS_MAX_THOUGHTS:
                by_thought.pop(next(iter(by_thought)))
            held = {"policy_version": None, **{name: False for name in self.MANIFEST_FACT_MEMBERS}}
            by_thought[thought_id] = held
        version = data.get("policy_version")
        if isinstance(version, int) and not isinstance(version, bool):
            held["policy_version"] = version if held["policy_version"] is None else max(held["policy_version"], version)
        facts = data.get("facts")
        facts = facts if isinstance(facts, dict) else {}
        for name in self.MANIFEST_FACT_MEMBERS:
            held[name] = held[name] or facts.get(name) is True

    def _manifest_fact_members(self, thought_id: str) -> Dict[str, Any]:
        """ACTION_RESULT's ``policy_version`` and four manifest facts, over the thought's model calls.

        ``policy_version``: the greatest over the calls' context manifests, null when the thought made no model
        call. Each fact: true when it is true in the manifest of any call of the thought, false otherwise (false
        when the thought made no call). Derived from the manifest values and nothing else.
        """
        held = self._manifest_facts_by_thought().pop(thought_id, None)
        if held is None:
            return {"policy_version": None, **{name: False for name in self.MANIFEST_FACT_MEMBERS}}
        return dict(held)

    def _manifest_digest_state(self) -> "ManifestDigestState":
        """The digests held for section 8.2; created on first use so a service built without ``__init__`` has it."""
        held: Optional[ManifestDigestState] = getattr(self, "_manifest_digests", None)
        if held is None:
            held = ManifestDigestState()
            self._manifest_digests = held
        return held

    def _names(self, event: Mapping[str, Any]) -> Names:
        """What the trace of this event's thought calls a call, a room and a written text (written_words.py).

        One thought, one key: the first task its events name holds for all of them, whatever a later one leaves out.
        """
        held: Optional[Dict[str, str]] = getattr(self, "_thought_tasks", None)
        if held is None:
            held = {}
            self._thought_tasks = held
        thought_id = str(event.get("thought_id") or "")
        named = event.get("task_id") or _as_mapping(event.get(CONTEXT_MANIFEST_FIELD)).get("task_id")
        if named and thought_id not in held:
            while len(held) >= self.MANIFEST_FACTS_MAX_THOUGHTS:
                held.pop(next(iter(held)))
            held[thought_id] = str(named)
        task_id = held.get(thought_id) or thought_id
        return Names(self._subject_pseudonymizer, task_id, marked=self._writes_current_format())

    def _writes_current_format(self) -> bool:
        """Is it TRACE_FORMAT_VERSION that this service writes, or the one before (``_trace_format``)?"""
        written: Optional[str] = getattr(self, "_written_format", None)
        if written is None:
            written = self._written_format = self._trace_format()
        return written == TRACE_FORMAT_VERSION

    def _call_manifest_digest(self, manifest: Any, names: Names) -> Optional[str]:
        """The digest of one call's context manifest (crc-v1e 8.2); None for a call that has no manifest.

        Taken over the manifest as this trace's level seals it, so whoever holds the trace can recompute it.
        ``generic`` carries no manifest: its digest is that of the manifest ``detailed`` would carry.
        """
        full = self._trace_level == TraceDetailLevel.FULL_TRACES
        shaped = trace_context_manifest(manifest, detailed=True, full=full, pseudonymizer=self._subject_pseudonymizer)
        if shaped is None:
            return None
        if not full:
            shape_manifest(shaped, names)
        level = EgressTraceLevel.FULL_TRACES if full else EgressTraceLevel.DETAILED
        filtered = enforce_egress_schema(
            "LLM_CALL",
            level,
            scope_to_level("LLM_CALL", level, {CONTEXT_MANIFEST_FIELD: shaped}),
            keyed=self._writes_current_format(),
        )
        sealed = filtered.data.get(CONTEXT_MANIFEST_FIELD)
        return manifest_digest(sealed) if isinstance(sealed, dict) else None

    def _fold_call_manifest(self, event: Mapping[str, Any]) -> None:
        """Hold one sent call's manifest digest and policy digest for its thought's ACTION_RESULT."""
        thought_id, manifest = str(event.get("thought_id", "")), event.get(CONTEXT_MANIFEST_FIELD)
        try:
            digest = self._call_manifest_digest(manifest, self._names(event))
        except Exception as exc:  # noqa: BLE001 - a digest never stops a trace; the call counts as one without
            logger.warning("[MANIFEST-DIGEST] thought=%s: a call's manifest could not be digested (%s)", thought_id, exc)
            digest = None
        policy = manifest.get("policy_sha256") if isinstance(manifest, dict) else getattr(manifest, "policy_sha256", None)
        self._manifest_digest_state().fold_call(thought_id, digest, policy if isinstance(policy, str) else None)

    def _manifest_digest_members(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """ACTION_RESULT's manifest digests (crc-v1e 8.2): the per-thought three always, the task four on an ending
        thought when every thought of the task is held (manifest_digests.py)."""
        task_id = event.get("task_id")
        status = event.get("task_status_after")
        thought_ids = event.get("task_thought_ids")
        return self._manifest_digest_state().seal_thought(
            str(event.get("thought_id", "")),
            task_id if isinstance(task_id, str) and task_id else None,
            getattr(status, "value", status) if status is not None else None,
            [str(t) for t in thought_ids] if isinstance(thought_ids, (list, tuple)) else None,
        )

    def _requester_members(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """ACTION_RESULT's ``requester_kind``, ``requester_id`` and ``benefit_exchanged`` (RATCHET crc-v1e, 1 and 5).

        ``requester_kind``: ``none`` when nobody requested the task (wakeup, a task the agent started), ``owner``
        when the verified requester is the node's named owner, else ``other`` (a Wise Authority who is not the owner
        included, and a requester whose ownership could not be read). ``requester_id``: the per-agent keyed
        pseudonym of the verified subject id, the same value a context manifest carries as ``authn.subject_id`` at
        ``detailed``; null for ``none`` or when the key is unavailable. ``benefit_exchanged``: a production run, a
        SPEAK or TOOL that ran and succeeded, released by a passing conscience pass, for a requester known not to
        be the owner. False in every other case, so never true on a mock, QA or battery trace.
        """
        subject_id = event.get("requester_subject_id")
        if not isinstance(subject_id, str) or not subject_id:
            return {"requester_kind": "none", "requester_id": None, "benefit_exchanged": False}
        is_owner = event.get("requester_is_owner")
        action = str(event.get("action_executed") or "").rsplit(".", 1)[-1].lower()
        benefit = (
            self._run_kind() in self.PRODUCTION_RUN_KINDS
            and action in self.BENEFIT_ACTIONS
            and event.get("execution_success") is True
            and event.get("error") is None
            and event.get("released_by_conscience") is True
            and is_owner is False
        )
        return {
            "requester_kind": "owner" if is_owner is True else "other",
            "requester_id": self._subject_pseudonymizer.pseudonym(subject_id),
            "benefit_exchanged": benefit,
        }

    def _signed_data(self, event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """A component's ``data`` as it is signed: egress-filtered, then ``run_kind`` (CC 3.1.5).

        ``run_kind`` goes in ``data`` because ``data`` is what the seal signs (FSD/TRACE_WIRE_FORMAT.md §8); a
        top-level component field may not be.
        """
        signed = self._enforce_egress_schema(event_type, data)
        signed["run_kind"] = self._run_kind()
        return signed

    def _enforce_egress_schema(self, event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Filter a built component to its level's egress schema, before signing.

        Drops unexpected fields and wrong-typed values, caps strings and lists,
        and reports each violation (WARNING once per event/field/kind/level,
        counted always, never the value). See egress_schema.py.
        """
        level = EgressTraceLevel(self._trace_level.value)
        # The schema says which level each member belongs to (3.3.0: free text is FULL only); withhold the rest here,
        # so the filter below flags only what the schema does not know or what is malformed.
        result = enforce_egress_schema(
            event_type, level, scope_to_level(event_type, level, data), keyed=self._writes_current_format()
        )
        if result.violations:
            self._schema_reporter.report(result.violations, self._adapter_instance_id)
        return dict(result.data)

    def _extract_component_data(self, event_type: str, event: Dict[str, Any]) -> Dict[str, Any]:
        """Extract reasoning data from event based on configured trace detail level.

        Trace levels control what data is captured:
        - GENERIC: Numeric scores only (default) - powers ciris.ai/ciris-scoring
        - DETAILED: Adds actionable lists (sources, stakeholders, flags)
        - FULL_TRACES: Complete reasoning text for Coherence Ratchet corpus

        Args:
            event_type: Type of reasoning event
            event: Full event data

        Returns:
            Component data filtered by trace detail level
        """
        level = self._trace_level
        is_detailed = level in (TraceDetailLevel.DETAILED, TraceDetailLevel.FULL_TRACES)
        is_full = level == TraceDetailLevel.FULL_TRACES
        logger.debug(f"[TRACE_EXTRACT] {event_type}: level={level.value}, is_detailed={is_detailed}, is_full={is_full}")

        def _serialize(obj: Any) -> Any:
            """Recursively serialize objects to JSON-safe format."""
            if obj is None:
                return None
            if isinstance(obj, (str, int, float, bool)):
                return obj
            if isinstance(obj, (list, tuple)):
                return [_serialize(item) for item in obj]
            if isinstance(obj, dict):
                return {k: _serialize(v) for k, v in obj.items()}
            if hasattr(obj, "model_dump"):
                return obj.model_dump()
            if hasattr(obj, "__dict__"):
                return {k: _serialize(v) for k, v in obj.__dict__.items() if not k.startswith("_")}
            return str(obj)

        if event_type == "THOUGHT_START":
            # OBSERVATION: What triggered processing
            # GENERIC: Core numeric metadata only
            data: Dict[str, Any] = {
                "round_number": event.get("round_number"),
                "thought_depth": event.get("thought_depth"),
                "task_priority": event.get("task_priority"),
                "updated_info_available": event.get("updated_info_available"),
                "requires_human_input": event.get("requires_human_input"),
                # FLAT summary alias (CIRISServer#315 seam sweep): persist's
                # trace-summary projection reads '$.thought_type' off
                # THOUGHT_START at every level — an ENUM (seed/followup/…),
                # zero content, safe at GENERIC. (persist also reads
                # '$.task_description' — that one is TEXT and stays FULL-tier
                # by design; flagged upstream as a wrong-tier read.)
                "thought_type": event.get("thought_type"),
                # The boot-time identity check's result: a closed token, safe at GENERIC.
                "identity_profile_status": event.get("identity_profile_status"),
            }
            # DETAILED: Add type identifiers
            if is_detailed:
                # The boot this thought ran in, and the identity profile verified at that boot (identifiers).
                data["runtime_instance_id"] = event.get("runtime_instance_id")
                data["identity_profile_sha256"] = event.get("identity_profile_sha256")
                data["thought_status"] = event.get("thought_status")
                data["parent_thought_id"] = event.get("parent_thought_id")
                data["channel_id"] = event.get("channel_id")
                data["source_adapter"] = event.get("source_adapter")
            # FULL: Add description text and thought content
            if is_full:
                data["task_description"] = event.get("task_description")
                data["initial_context"] = event.get("initial_context")
                # Truncate thought_content to 500 chars for privacy/bandwidth
                thought_content = event.get("thought_content")
                if thought_content:
                    data["thought_content"] = thought_content[:500] if len(thought_content) > 500 else thought_content
            return data

        elif event_type == "SNAPSHOT_AND_CONTEXT":
            # CONTEXT: Environmental state when decision was made
            # Extract system_snapshot which contains the context data
            snapshot = event.get("system_snapshot", {})
            if hasattr(snapshot, "model_dump"):
                snapshot = snapshot.model_dump()
            # crc-v1e 10: the identity profile in force when this thought's context was gathered, for its ACTION_RESULT.
            self._hold_profile_in_force(str(event.get("thought_id", "")), snapshot)

            # Extract verify_attestation context (REQUIRED at all levels per FSD-001)
            verify_attestation = snapshot.get("verify_attestation", {})
            if hasattr(verify_attestation, "model_dump"):
                verify_attestation = verify_attestation.model_dump()

            # Build attestation context string (same format everywhere)
            attestation_context = None
            if verify_attestation:
                attestation_level = verify_attestation.get("attestation_level", 0)
                attestation_summary = verify_attestation.get("attestation_summary", "")
                key_status = verify_attestation.get("key_status", "none")
                disclosure_text = verify_attestation.get("disclosure_text", "")
                disclosure_severity = verify_attestation.get("disclosure_severity", "info")
                ed25519_fingerprint = verify_attestation.get("ed25519_fingerprint")
                hardware_backed = verify_attestation.get("hardware_backed", False)
                key_storage_mode = verify_attestation.get("key_storage_mode")

                # Build the same context string used in LLM context
                context_lines = [f"CIRIS VERIFY ATTESTATION: {attestation_summary}"]
                if key_status != "none":
                    key_info = f"Key: {key_status}"
                    if ed25519_fingerprint:
                        key_info += f" (fingerprint: {ed25519_fingerprint[:16]}...)"
                    if hardware_backed:
                        key_info += f" [HARDWARE-BACKED]"
                    else:
                        key_info += f" [SOFTWARE: {key_storage_mode or 'default'}]"
                    context_lines.append(key_info)
                if disclosure_text:
                    severity_prefix = {"critical": "⚠️ CRITICAL", "warning": "⚠️ WARNING"}.get(
                        disclosure_severity.lower(), "ℹ️ NOTICE"
                    )
                    context_lines.append(f"{severity_prefix}: {disclosure_text}")
                attestation_context = "\n".join(context_lines)

            # GENERIC: Minimal - agent_name + cognitive state + attestation context
            # agent_name is REQUIRED at all 3 levels for CIRISLens correlation
            # attestation_context is REQUIRED at all 3 levels per FSD-001
            # cognitive_state might be at top level or in snapshot
            cognitive_state = event.get("cognitive_state") or snapshot.get("cognitive_state")
            data = {
                "agent_name": self._agent_name,
                "cognitive_state": cognitive_state,
                # CIRISVerify attestation - REQUIRED at all levels
                "attestation_context": attestation_context,
                "attestation_level": verify_attestation.get("attestation_level", 0) if verify_attestation else 0,
                "attestation_status": (
                    verify_attestation.get("attestation_status", "not_attempted")
                    if verify_attestation
                    else "not_attempted"
                ),
                "disclosure_severity": (
                    verify_attestation.get("disclosure_severity", "info") if verify_attestation else "info"
                ),
                # Per-check booleans from VerifyAttestationContext. These are
                # populated even in community mode (where max_level is 0 because
                # not every check passes) — each individual check still carries
                # independent signal, and each is near-zero-correlation with the
                # reasoning stack. Emit at GENERIC level so CIRISLens always has
                # the hardware-integrity dimensions available for k_eff.
                "binary_ok": verify_attestation.get("binary_ok") if verify_attestation else None,
                "env_ok": verify_attestation.get("env_ok") if verify_attestation else None,
                "registry_ok": verify_attestation.get("registry_ok") if verify_attestation else None,
                "file_integrity_ok": verify_attestation.get("file_integrity_ok") if verify_attestation else None,
                "audit_ok": verify_attestation.get("audit_ok") if verify_attestation else None,
                "play_integrity_ok": verify_attestation.get("play_integrity_ok") if verify_attestation else None,
                "hardware_backed": verify_attestation.get("hardware_backed") if verify_attestation else None,
            }
            # Counts are privacy-safe (no content, just cardinality) and carry
            # per-thought diversity signal — emit at GENERIC so they're always
            # available for k_eff analysis, don't gate behind DETAILED.
            relevant_memories = event.get("relevant_memories") or snapshot.get("relevant_memories")
            conversation_history = event.get("conversation_history") or snapshot.get("conversation_history")
            if isinstance(relevant_memories, list):
                data["memory_count"] = len(relevant_memories)
            elif isinstance(conversation_history, list):
                data["memory_count"] = len(conversation_history)
            else:
                data["memory_count"] = 0
            context_enrichment = snapshot.get("context_enrichment_results", {})
            data["context_tokens"] = len(context_enrichment) if isinstance(context_enrichment, dict) else 0

            # DETAILED: Add service list, system health info, and key details
            # (these can carry identifying info — service names, key ids,
            # hardware type — so gate behind DETAILED rather than GENERIC).
            if is_detailed:
                data["active_services"] = event.get("active_services") or snapshot.get("active_services")
                data["context_sources"] = event.get("context_sources") or snapshot.get("context_sources")
                data["service_health"] = event.get("service_health") or snapshot.get("service_health")
                data["agent_version"] = event.get("agent_version") or snapshot.get("agent_version")
                data["circuit_breaker_status"] = event.get("circuit_breaker_status") or snapshot.get(
                    "circuit_breaker_status"
                )
                # Key signature details (identifying, so DETAILED not GENERIC)
                if verify_attestation:
                    data["key_status"] = verify_attestation.get("key_status")
                    data["key_id"] = verify_attestation.get("key_id")
                    data["ed25519_fingerprint"] = verify_attestation.get("ed25519_fingerprint")
                    data["key_storage_mode"] = verify_attestation.get("key_storage_mode")
                    data["hardware_type"] = verify_attestation.get("hardware_type")
                    data["verify_version"] = verify_attestation.get("verify_version")
            # FULL: Add complete snapshot and context. This is for managed
            # agents where the operator already has full access. We intentionally
            # do NOT re-dump verify_attestation here — every one of its scalar
            # fields is already emitted flat at GENERIC/DETAILED above, and
            # repeating the nested object just doubles the byte cost.
            if is_full:
                data["system_snapshot"] = _serialize(snapshot)
                data["gathered_context"] = _serialize(event.get("gathered_context"))
                data["relevant_memories"] = _serialize(event.get("relevant_memories"))
                data["conversation_history"] = _serialize(event.get("conversation_history"))
            return data

        elif event_type == "DMA_RESULTS":
            # RATIONALE (Part 1): PDMA's weighing (trace format 4.0.0; RATCHET crc-v1e section 1). Flat members only:
            # the scores and the flag count at GENERIC (the scorer's columns 0-3), what the model wrote at FULL.
            # csdma / dsdma / the nested objects / their flat aliases are absent: they are not called in agent 3.0.
            return _pdma_members(event.get("pdma"), is_full)

        elif event_type == "IDMA_RESULT":
            # RATIONALE (Part 1.5): IDMA's reading of the signed rules and the record (trace format 4.0.0). The two
            # tokens, the three booleans derived from them (persist's summary and the scorer read the booleans),
            # and the counts at GENERIC; the requirements, the missing list and the reasoning at FULL (a
            # requirement can quote the detail a rule protects). The k_eff family is absent.
            return _idma_members(event, is_full)

        elif event_type == "ASPDMA_RESULT":
            # RATIONALE (Part 2): Action selection
            # GENERIC: Action type and confidence only
            data = {
                "selected_action": event.get("selected_action"),
                "selection_confidence": event.get("selection_confidence"),
                "is_recursive": event.get("is_recursive", False),
                # A number, so generic (the egress schema's level): the drafter's own model call.
                "evaluation_time_ms": event.get("evaluation_time_ms"),
            }
            # DETAILED: Add alternatives
            if is_detailed:
                # Stage digest of the action (logic/utils/action_digest.py): follows one action through the trace.
                data["selected_action_sha256"] = event.get("selected_action_sha256")
                data["alternatives_considered"] = event.get("alternatives_considered")
            # FULL: Add reasoning text and parameters
            if is_full:
                data["action_rationale"] = event.get("action_rationale")
                data["reasoning_summary"] = event.get("reasoning_summary")
                data["action_parameters"] = _serialize(event.get("action_parameters"))
                data["aspdma_prompt"] = event.get("aspdma_prompt")
                data["aspdma_system_prompt"] = event.get("aspdma_system_prompt")
                # Truncate raw LLM response to 1000 chars for safety
                raw_response = event.get("raw_llm_response")
                if raw_response:
                    data["raw_llm_response"] = str(raw_response)[:1000]
            return data

        elif event_type == "TSASPDMA_RESULT":
            # RATIONALE (Part 2.5): Tool-Specific ASPDMA (optional, when TOOL selected)
            # DEPRECATED — replaced by VERB_SECOND_PASS_RESULT, kept during transition.
            # GENERIC: Final action and decision
            data = {
                "original_tool_name": event.get("original_tool_name"),
                "final_action": event.get("final_action"),
                "final_tool_name": event.get("final_tool_name"),
            }
            # DETAILED: Add parameter comparison and gotchas
            if is_detailed:
                data["original_parameters"] = _serialize(event.get("original_parameters", {}))
                data["final_parameters"] = _serialize(event.get("final_parameters", {}))
                data["gotchas_acknowledged"] = event.get("gotchas_acknowledged", [])
                data["tool_description"] = event.get("tool_description")
            # FULL: Add full reasoning and prompts
            if is_full:
                data["aspdma_rationale"] = event.get("aspdma_rationale")
                data["tsaspdma_rationale"] = event.get("tsaspdma_rationale")
                data["tsaspdma_prompt"] = event.get("tsaspdma_prompt")
            return data

        elif event_type == "VERB_SECOND_PASS_RESULT":
            # VERB_SECOND_PASS: Generic verb-specific second-pass result
            # (FSD/TRACE_EVENT_LOG_PERSISTENCE.md §4). One event with verb
            # discriminator replaces per-verb event types — TSASPDMA_RESULT
            # for TOOL, future per-verb second passes for MEMORIZE/etc.
            # GENERIC: verb + action transition + opaque verb-specific payload
            data = {
                "verb": event.get("verb"),
                "original_action": event.get("original_action"),
                "final_action": event.get("final_action"),
                # verb_specific_data is opaque at the lens row level —
                # serialized whole, ordered/decoded by `verb` discriminator
                # at query time. Lens may project verb-specific columns later.
                "verb_specific_data": _serialize(event.get("verb_specific_data", {})),
                # The #1320 gate's refusal: a code-set boolean, GENERIC.
                "refused_without_wa_approval": event.get("refused_without_wa_approval"),
            }
            # The task-complete survey's answer: GENERIC, flat, and absent (never null) when there is none.
            m1_confidence = event.get("m1_confidence")
            if isinstance(m1_confidence, (int, float)) and not isinstance(m1_confidence, bool):
                data["m1_confidence"] = float(m1_confidence)
            # DETAILED: Add reasoning text
            if is_detailed:
                data["final_action_sha256"] = event.get("final_action_sha256")
                data["original_reasoning"] = event.get("original_reasoning")
                data["final_reasoning"] = event.get("final_reasoning")
            # FULL: Add the second-pass prompt
            if is_full:
                data["second_pass_prompt"] = event.get("second_pass_prompt")
                data["second_pass_system_prompt"] = event.get("second_pass_system_prompt")
            return data

        elif event_type == "CONSCIENCE_RESULT":
            # CONSCIENCE: the three shards' verdicts (shard_trace.py) and the guardrail flags
            data = {
                # Overall result
                "conscience_passed": event.get("conscience_passed"),
                "action_was_overridden": event.get("action_was_overridden", False),
                "ethical_faculties_skipped": event.get("ethical_faculties_skipped"),
                # is_recursive: True for the recursive_conscience pass after
                # an override. Lens uses this alongside attempt_index to
                # distinguish initial from recursive emissions in trace_events.
                # Mirrors the same field on ASPDMA_RESULT — without it the lens
                # has to infer recursive-ness from attempt_index>0 alone.
                # See FSD/TRACE_WIRE_FORMAT.md §5.8.
                "is_recursive": event.get("is_recursive", False),
                # Bypass guardrails (boolean)
                "updated_status_detected": event.get("updated_status_detected"),
                "thought_depth_triggered": event.get("thought_depth_triggered"),
                "thought_depth_current": event.get("thought_depth_current"),
                "thought_depth_max": event.get("thought_depth_max"),
            }
            # The three conscience shards (trace format 3.3.0): each member only at its level (shard_trace.py).
            from ciris_adapters.ciris_accord_metrics.shard_trace import shard_members

            data.update(shard_members(event, detailed=is_detailed, full=is_full))
            # Which judging calls' verdicts this decision read (crc-v1e 8.3, every level); absent when none was sent.
            read_stages, read_calls = verdict_read(event.get("shard_outcomes"))
            if read_calls:
                data["verdict_read_stages"] = read_stages
                data["verdict_read_calls"] = read_calls
            # DETAILED: Add identifiers, lists, and key reason fields
            if is_detailed:
                data["judged_action_sha256"] = event.get("judged_action_sha256")
                data["final_action_sha256"] = event.get("final_action_sha256")
                data["final_action"] = event.get("final_action")
                data["conscience_override_reason"] = event.get("conscience_override_reason")
            # FULL: Add all text fields and complete epistemic_data
            if is_full:
                data["epistemic_data"] = _serialize(event.get("epistemic_data"))
                data["updated_status_content"] = event.get("updated_status_content")
            return data

        elif event_type == "ACTION_RESULT":
            # ACTION + OUTCOME: What happened and results
            # Extract positive_moment from action_parameters (for TASK_COMPLETE actions)
            action_params = event.get("action_parameters", {})
            positive_moment_text = action_params.get("positive_moment") if isinstance(action_params, dict) else None

            # GENERIC: Execution metrics and audit chain (for integrity scoring)
            data = {
                "execution_success": event.get("execution_success"),
                "execution_time_ms": event.get("execution_time_ms"),
                # Resource consumption metrics
                "tokens_input": event.get("tokens_input", 0),
                "tokens_output": event.get("tokens_output", 0),
                "tokens_total": event.get("tokens_total", 0),
                "cost_cents": event.get("cost_cents", 0.0),
                "carbon_grams": event.get("carbon_grams", 0.0),
                "energy_mwh": event.get("energy_mwh", 0.0),
                "llm_calls": event.get("llm_calls", 0),
                # Audit chain for integrity verification
                "audit_sequence_number": event.get("audit_sequence_number"),
                "audit_entry_hash": event.get("audit_entry_hash"),
                # Positive moment indicator (privacy-preserving boolean)
                "has_positive_moment": positive_moment_text is not None and len(positive_moment_text) > 0,
                # Execution error indicator (privacy-preserving boolean)
                "has_execution_error": event.get("error") is not None,
                # FLAT summary aliases (CIRISServer#315 seam sweep): persist's
                # trace-summary projection reads '$.success' (→ action_success)
                # and '$.action_executed' (→ selected_action) off ACTION_RESULT
                # at EVERY trace level. `success` is a bool alias of
                # execution_success; `action_executed` is the handler-action
                # ENUM (speak/ponder/defer/…) — zero content, safe at GENERIC,
                # and without it the summary's selected_action column is dead.
                "success": event.get("execution_success"),
                "action_executed": event.get("action_executed"),
            }
            # Who asked, and whether the agent gave another party something (trace format 4.0.0, all levels).
            data.update(self._requester_members(event))
            # What the context policy held over this thought's model calls (trace format 4.0.0, all levels).
            data.update(self._manifest_fact_members(str(event.get("thought_id", ""))))
            # One digest per call's context manifest, and one over the task on its ending thought (crc-v1e 8.2).
            data.update(self._manifest_digest_members(event))
            # The accord, template and reasoning manifests the agent loaded, by sha256 (crc-v1e 10, all levels). A
            # manifest that could not be read is left off; nothing here is verified (3.0 emits without a check).
            data.update(loaded_manifest_digests().model_dump(exclude_none=True))
            # The identity profile in force when the thought's context was gathered (crc-v1e 10, all levels); absent
            # when none was in force (unanchored, or held text not matching its rows) or the thought had no context.
            in_force, in_force_status = self._profiles_in_force_by_thought().pop(
                str(event.get("thought_id", "")), (None, self.PROFILE_NOT_LOADED)
            )
            if in_force:
                data["profile_in_force_sha256"] = in_force
            # Required: says why profile_in_force_sha256 is absent whenever it is.
            data["profile_in_force_status"] = in_force_status
            # DETAILED: Add follow-up, error details, and audit signature
            if is_detailed:
                data["executed_action_sha256"] = event.get("executed_action_sha256")
                # External effects (kind, the store's id, a digest of what was handed over) and which stage set
                # each executed parameter: identifiers and names only, never values.
                data["effect_refs"] = _serialize(event.get("effect_refs") or [])
                data["parameter_sources"] = _serialize(event.get("parameter_sources") or {})
                data["follow_up_thought_id"] = event.get("follow_up_thought_id")
                data["audit_entry_id"] = event.get("audit_entry_id")
                data["models_used"] = event.get("models_used", [])
                data["api_bases_used"] = event.get("api_bases_used", [])
                data["execution_error"] = event.get("error")
                data["audit_signature"] = audit_signature_reference(event.get("audit_signature"))
            # FULL: Add parameters and full positive moment text
            if is_full:
                data["action_parameters"] = _serialize(action_params) if action_params else {}
                # Include full positive moment text at FULL detail level
                if positive_moment_text:
                    data["positive_moment"] = positive_moment_text[:500]  # Truncate for safety
            return data

        elif event_type == "LLM_CALL":
            self._fold_manifest_facts(str(event.get("thought_id", "")), event.get(CONTEXT_MANIFEST_FIELD))
            self._fold_call_manifest(event)
            # SUB-PIPELINE: per-provider-call observation (FSD/TRACE_EVENT_LOG_PERSISTENCE.md §5.2)
            # Multiple LLM_CALL events fire under each pipeline event — every DMA
            # / ASPDMA / conscience handler issues 1+ provider calls.
            # GENERIC: caller attribution + sizes + duration + outcome (no content)
            data = {
                "handler_name": event.get("handler_name"),
                "service_name": event.get("service_name"),
                "model": event.get("model"),
                "base_url": event.get("base_url"),
                "model_location": model_location(event.get("base_url")).value,
                "response_model": event.get("response_model"),
                "duration_ms": event.get("duration_ms"),
                "prompt_tokens": event.get("prompt_tokens"),
                "completion_tokens": event.get("completion_tokens"),
                "prompt_bytes": event.get("prompt_bytes"),
                "completion_bytes": event.get("completion_bytes"),
                "cost_usd": event.get("cost_usd"),
                # Repeatability: the sampling actually sent, and who served it.
                "sent_temperature": event.get("sent_temperature"),
                "sent_seed": event.get("sent_seed"),
                "sent_max_tokens": event.get("sent_max_tokens"),
                "served_by": event.get("served_by"),
                "served_model": event.get("served_model"),
                "status": event.get("status"),
                "error_class": event.get("error_class"),
                "attempt_count": event.get("attempt_count", 1),
                "retry_count": event.get("retry_count", 0),
                # Parent linkage (TRACE_WIRE_FORMAT.md §5.10 — required as of
                # trace_schema_version "2.7.9"). Populated from ContextVar by
                # llm_bus._broadcast_llm_call_event:218-219; closed taxonomy
                # forms the AV-9-resilient parent link with parent_attempt_index.
                #
                # Sentinel "UNKNOWN_PARENT" → None on the wire. Persist's
                # `BatchEvent.parent_event_type` is `Option<ReasoningEventType>`
                # with `#[serde(default, skip_serializing_if = "Option::is_none")]`
                # (CIRISPersist/src/schema/events.rs:268-275). Emitting the
                # literal "UNKNOWN_PARENT" lands a non-enum string in the
                # column and persist rejects the whole batch with HTTP 422
                # (CIRISLens#13 driver). The sentinel from
                # llm_call_context.py:44 is for agent-side WARN only —
                # llm_bus.py:183-189 logs the unwired call site so it can be
                # fixed; we just omit the field so the rest of the trace ships.
                "parent_event_type": (
                    None if event.get("parent_event_type") == "UNKNOWN_PARENT" else event.get("parent_event_type")
                ),
                "parent_attempt_index": event.get("parent_attempt_index"),
            }
            # DETAILED: the call's context manifest.
            if is_detailed:
                # The call's context manifest (§5.10, context_manifest.py): which typed segments it carried. In
                # `data`, so the trace signature covers it. Sender ids are per-agent pseudonyms below FULL.
                context_manifest = trace_context_manifest(
                    event.get(CONTEXT_MANIFEST_FIELD),
                    detailed=is_detailed,
                    full=is_full,
                    pseudonymizer=self._subject_pseudonymizer,
                )
                if context_manifest is not None:
                    data[CONTEXT_MANIFEST_FIELD] = context_manifest
            # FULL: full prompt + completion text, and the prompt's hash beside it
            if is_full:
                data["prompt_hash"] = event.get("prompt_hash")
                data["prompt"] = event.get("prompt")
                data["response_text"] = event.get("response_text")
            return data

        else:
            # Unknown event type - capture minimal info
            # GENERIC: Just event type
            data = {"event_type": event_type}
            # FULL: Include serialized data
            if is_full:
                data["raw_data"] = _serialize(event)
            return data

    # =========================================================================
    # WiseBus-Compatible Interface (Duck-typed)
    # =========================================================================

    async def send_deferral(self, request: DeferralRequest) -> str:
        """Receive WBD (Wisdom-Based Deferral) events.

        Called by WiseBus.send_deferral() which broadcasts to all
        WiseAuthority services with the send_deferral capability. Post-fold
        (CIRISAgent#857: "no second shipping mechanism") WBD events ride the
        SAME substrate capture path as everything else — DEFERRAL_ROUTED is
        one of the 5 Commons Credits events in the closed 15-variant
        taxonomy. The component joins the deferring thought's in-flight
        trace and seals with its ACTION_RESULT.
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        deferral_id = f"wbd-{request.thought_id}-{timestamp}"

        self._ensure_mock_local_only()
        if self._lens is None:
            logger.debug("LensClient not ready; WBD deferral %s not captured", deferral_id)
            return deferral_id

        # HOLD (CIRISPersist#203): persist 5.5.x's trace_events component
        # enum does not yet include `deferral_routed` — lens-core 1.0.1
        # accepts the capture, but the seal then fails receive_and_persist
        # with schema_malformed_json, losing the deferring thought's ENTIRE
        # trace. Until the floor ships the variant, count the deferral and
        # skip the capture. Operator override for floor-validation runs:
        # CIRIS_ACCORD_METRICS_CAPTURE_DEFERRALS=true.
        if not _capture_deferrals_enabled():
            self._deferrals_held += 1
            logger.info(
                f"🧭 WBD deferral for thought {request.thought_id} HELD from trace capture "
                f"(persist floor lacks deferral_routed variant — CIRISPersist#203; "
                f"held={self._deferrals_held})"
            )
            return deferral_id

        is_detailed = self._trace_level in (TraceDetailLevel.DETAILED, TraceDetailLevel.FULL_TRACES)
        data: Dict[str, Any] = {
            "defer_until": request.defer_until.isoformat() if request.defer_until else None,
        }
        if is_detailed and request.reason:
            data["reason"] = request.reason[:500]

        agent_id_hash = self._capture_agent_id_hash()
        if agent_id_hash is None:
            return deferral_id
        component: Dict[str, Any] = {
            "event_type": "DEFERRAL_ROUTED",
            "thought_id": request.thought_id,
            "timestamp": timestamp,
            "agent_id_hash": agent_id_hash,
            "task_id": request.task_id,
            "trace_level": self._trace_level.value,
            "data": self._signed_data("DEFERRAL_ROUTED", data),
        }
        try:
            async with self._capture_lock:
                outcome = await asyncio.to_thread(self._lens.capture_event, component)
            # 933: same capture domain — success closes any streak.
            self._record_success(self._capture_streak)
            self._events_received += 1
            if outcome.get("outcome") == "opened":
                self._open_thoughts[request.thought_id] = time.monotonic()
            logger.info(f" WBD deferral captured for thought {request.thought_id} (outcome={outcome.get('outcome')})")
        except Exception as e:
            if self._is_expected_mock_refusal(e):
                self._record_mock_refusal({"thought_id": request.thought_id})
                return deferral_id
            # 933: transition-logged, steady-state-counted (was a full
            # traceback per failed deferral capture).
            self._record_failure(
                self._capture_streak,
                e,
                f"WBD deferral capture (thought {request.thought_id})",
            )

        return deferral_id

    async def fetch_guidance(self, context: Any) -> Optional[str]:
        """Not implemented - this service only receives deferrals.

        Args:
            context: Guidance context (ignored)

        Returns:
            None - this service does not provide guidance
        """
        return None

    async def get_guidance(self, question: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Not implemented - this service only receives deferrals.

        Args:
            question: Question (ignored)
            context: Context (ignored)

        Returns:
            Empty guidance response
        """
        return {
            "guidance": None,
            "confidence": 0.0,
            "source": "accord_metrics",
            "message": "AccordMetricsService does not provide guidance",
        }

    # =========================================================================
    # PDMA Decision Event Collection
    # =========================================================================

    # =========================================================================
    # Consent Management
    # =========================================================================

    def _capture_armed(self) -> Tuple[bool, str]:
        """Whether capture is on now, and what says so.

        Capture is on only where a ``traces.capture`` row says so (CC, 2026-12-04; CC 3.1.9, 3.4.5): on is on, and
        off, no row, and a switch that could not be read are all off. Nothing this process was started with arms
        capture by itself, in any run. A harness or an operator that wants capture from boot has the NODE author
        the row at start, under the node's key; the owner's row wins over the node's. The agent only reads.
        """
        from ciris_engine.logic.services.governance.consent.trace_sharing import capture_switch
        from ciris_engine.schemas.consent.trace_sharing import CAPTURE_CONFIG_KEY, CaptureSwitch

        switch = capture_switch()
        if switch is CaptureSwitch.UNSET and self._process_consent:
            self._warn_process_config_does_not_arm()
        return switch is CaptureSwitch.ON, f"node config {CAPTURE_CONFIG_KEY}={switch.value}"

    def _warn_process_config_does_not_arm(self) -> None:
        """Once per process: this run was configured to capture, and no row says so."""
        if getattr(self, "_warned_process_config", False):
            return
        self._warned_process_config = True
        logger.error(
            f"[CONSENT] [{self._adapter_instance_id}] this process is configured to capture traces (adapter config "
            "or CIRIS_ACCORD_METRICS_CONSENT), but the node has no traces.capture row, so capture is OFF. Process "
            "configuration does not arm capture: the node or its owner sets traces.capture."
        )

    def _apply_capture(self, armed: bool) -> None:
        """Set the capture state the next LensClient is built with."""
        self._consent_given = armed
        if armed and not self._consent_timestamp:
            # The instant this process first read capture on: node configuration carries none.
            self._consent_timestamp = datetime.now(timezone.utc).isoformat()

    def _log_consent_resolution(self, source: Optional[str]) -> None:
        """Emit the single authoritative ``[CONSENT]`` boot one-liner.

        ARMED when capture is on (source = the node's switch, or the process configuration while the switch is
        unset), OFF otherwise, with what was read, so troubleshooting is a one-line grep
        (``grep '\\[CONSENT\\]'`` in mobile pull-logs).
        """
        if self._consent_given:
            logger.info(
                "[CONSENT] trace capture ARMED: source=%s ts=%s. Traces WILL seal",
                source or "unknown",
                self._consent_timestamp or "now",
            )
            return
        from ciris_engine.logic.services.governance.consent.trace_sharing import OWNER_SWITCHES_ON_NODE

        # Off is the ordinary state of a node whose owner has not turned capture on: INFO. A switch that could
        # not be read is logged as an error by the reader itself, once per change.
        logger.info(
            "[CONSENT] trace capture OFF: source=%s (process config/env armed=%s). Traces will not seal. %s "
            "The service follows the switch while running (no restart needed).",
            source or "unknown",
            self._process_consent,
            OWNER_SWITCHES_ON_NODE,
        )

    def _follow_capture_switch(self) -> None:
        """Keep capture equal to the owner's switch while running. Throttled; a no-op while nothing changed.

        Called at the TOP of the event path. The LensClient freezes its consent at construction, so a change
        rebuilds it, which happens once per change and never per event. Turned off, the old client's in-flight
        partial traces go with it: a hard stop. Turned on, the thought in flight is lost and the next captures
        cleanly.
        """
        now = time.monotonic()
        if self._last_consent_recheck is not None and now - self._last_consent_recheck < self._consent_recheck_interval:
            return
        self._last_consent_recheck = now
        armed, source = self._capture_armed()
        if armed == bool(self._consent_given):
            return
        self._apply_capture(armed)
        logger.info(
            "[CONSENT] trace capture turned %s while running: source=%s ts=%s; rebuilding LensClient",
            "ON" if armed else "OFF",
            source,
            self._consent_timestamp or "now",
        )
        if self._lens is not None:
            try:
                self._lens = self._build_lens_client()
            except RuntimeError:
                # A client that could not be rebuilt must not go on sealing under the old answer.
                self._lens_consent_armed = armed and self._lens_consent_armed
                logger.exception("   [CONSENT] LensClient rebuild failed after the capture switch changed")

    def _learn_agent_id(self) -> None:
        """Name the agent as soon as it has a name (CIRISAgent#1423).

        On a first boot this service starts before there is an identity, and the LensClient keeps what it was built
        with: every trace of that boot said role "unknown" and no name, a third of all in RATCHET's count. Asked at
        the start of a thought, when that thought's trace is not open yet, and never again once it is known.
        """
        if self._agent_name or self.agent_id_source is None:
            return
        agent_id = self.agent_id_source()
        if not agent_id:
            return
        self.set_agent_id(agent_id)
        if self._lens is not None and self._agent_name:
            try:
                self._lens = self._build_lens_client()
            except RuntimeError:
                logger.exception("LensClient rebuild failed after the agent got its name; its traces stay unnamed")

    def set_agent_id(self, agent_id: str) -> None:
        """Set agent identity for traces.

        The agent_id (template name like "Ally") is stored in _agent_name for display
        in traces. The _agent_id_hash is derived from the signing key's public key
        to ensure uniqueness across multiple instances of the same template.

        Args:
            agent_id: Agent identifier (template name like "Ally", "Echo", etc.)
        """
        # Validate agent_id is a proper string (not a mock or other type)
        if not isinstance(agent_id, str) or not agent_id:
            logger.warning(f"Invalid agent_id type: {type(agent_id).__name__}, skipping")
            return

        # Store template name for display in traces (agent_name field)
        if not self._agent_name:
            self._agent_name = agent_id

        # Compute unique hash from signing key (not template name)
        # This ensures each instance has a unique agent_id_hash even if
        # multiple instances share the same template (e.g., 30 "Ally" agents)
        # Falls back to agent_id hash in tests where signing key is mocked
        self._agent_id_hash = self._anonymize_agent_id(agent_id)

        logger.info(
            f"Agent identity set: template={agent_id}, "
            f"agent_name={self._agent_name}, "
            f"agent_id_hash={self._agent_id_hash}"
        )

    def get_metrics(self) -> Dict[str, Any]:
        """Get service metrics for telemetry.

        Returns:
            Dictionary of service metrics
        """
        try:
            from ciris_engine.logic.persistence.models.graph import get_persist_engine

            _engine = get_persist_engine()
            signer_key_id: Optional[str] = _engine.local_derived_key_id() if _engine is not None else None
        except Exception:
            signer_key_id = None

        return {
            "consent_given": self._consent_given,
            "trace_level": self._trace_level.value,
            "events_received": self._events_received,
            "events_sent": self._persisted_events_sent + self._events_sent,
            "events_sent_session": self._events_sent,
            "events_failed": self._events_failed,
            "deferrals_held": self._deferrals_held,
            "events_rejected": self._events_rejected,
            "events_queued": 0,  # no agent-side queue post-fold (substrate-owned)
            "last_send_time": self._last_send_time.isoformat() if self._last_send_time else None,
            # Trace capture metrics
            "traces_active": len(self._open_thoughts),
            "traces_completed": self._traces_completed,
            "traces_signed": self._traces_signed,
            "traces_consent_blocked": self._traces_consent_blocked,
            "events_refused_unkeyed_agent": self._events_refused_unkeyed,
            "events_skipped_no_consent": self._events_skipped_no_consent,
            "traces_mock_refused": self._traces_mock_refused,
            "signer_key_id": signer_key_id,
            "has_signing_key": signer_key_id is not None,
            "agent_id_hash": self._agent_id_hash,
            "substrate": "ciris-lens-core",
            # CIRISAgent#1244: under the mock LLM traces stay on-node (local
            # persist + local tee) and carry deployment_type="mock".
            "deployment_type": self._effective_deployment_type(),
            # Egress-schema findings (producer bugs filtered before signing).
            **self._schema_reporter.snapshot(),
            # 933 failure-hygiene surface: the degraded condition is adapter
            # STATE, not a log stream — a steady-state failure is a gauge.
            "capture_state": self._capture_streak.state.value,
            "capture_consecutive_failures": self._capture_streak.consecutive_failures,
            "capture_failures_total": self._capture_streak.total_failures,
            "capture_last_error_class": self._capture_streak.last_error_class or None,
            "sweep_state": self._sweep_streak.state.value,
            "sweep_consecutive_failures": self._sweep_streak.consecutive_failures,
            "sweep_interval_current_seconds": self._sweep_interval_current,
            "failure_logs_suppressed": (
                self._capture_streak.suppressed_log_count + self._sweep_streak.suppressed_log_count
            ),
        }
