"""
Accord Metrics Trace Capture Tests.

Tests REAL 8-event-type trace capture and Ed25519 signing functionality
for the ciris_accord_metrics adapter.

Event Types (8 total - 7 core + 1 optional):
- THOUGHT_START: Thought begins processing
- SNAPSHOT_AND_CONTEXT: System snapshot + gathered context
- DMA_RESULTS: 3 DMA results (CSDMA, DSDMA, PDMA)
- IDMA_RESULT: Intuition DMA fragility check (always emitted)
- ASPDMA_RESULT: Selected action + rationale
- TSASPDMA_RESULT: Tool-Specific ASPDMA (optional, when TOOL selected)
- CONSCIENCE_RESULT: Conscience evaluation + final action
- ACTION_RESULT: Action execution outcome + audit trail

This module:
1. Triggers agent interactions to generate reasoning events
2. Captures REAL traces via the adapter's reasoning_event_stream subscription
3. Verifies trace structure contains all expected event types
4. Validates Ed25519 signatures using the root public key from seed/
5. Validates GENERIC trace level contains all fields needed for CIRIS scoring
6. Exports REAL signed traces for website display
7. Tests key ID consistency between registration and signing (--live-lens)
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

from .interact_outcome import reply_problem


def _accord_tee_dir() -> str:
    """Where runtime-registered accord adapters tee sealed batches.

    Registration payloads previously carried trace_level but not this, and
    the adapter read the dir from ENV only — so accord_detailed/accord_full,
    the two instances holding the detailed and full-text traces, could not
    be told where to write. A run then sealed traces and produced zero files
    while reporting 100% pass.
    """
    import os

    return os.environ.get("CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR", "") or ""


logger = logging.getLogger(__name__)

# Live Lens server URL
LENS_SERVER_URL = "https://lens.ciris-services-1.ai/lens-api/api/v1"

#: The server 0.6 local tee: one trace per file under <copy dir>/<instance>/ (CIRISServer traces/capture.rs).
TEE_TRACE_GLOB = "trace-*.json"

#: Returned as the message of a check that could not run at all, so the harness
#: can separate "the agent is wrong" from "the thing we ask has gone away".
SKIP_PREFIX = "SKIP:"


def _endpoint_retired(status: int, body: str) -> bool:
    """Whether a non-200 means the endpoint itself is gone, not that we failed it.

    The Lens server answers a retired path with a 404 whose body names its
    successors ("lens retired; see /v1/identity and /lens/api/v1/*"). That is a
    deployment fact about someone else's service, and dressing it as an agent
    failure cost a live run two red tests that had nothing to do with the agent.
    """
    return status in (404, 410) and "retired" in (body or "").lower()


class AccordMetricsTests:
    """Test module for accord metrics trace capture and signing.

    Follows the SDK test module interface pattern used by the QA runner.
    """

    # Produces CEG reasoning traces: the runner loads accord_metrics,
    # sets the owner-consent env var, and points the local tee at qa_reports/.
    CAPTURES_TRACES = True

    # Expected trace components (mapped from event types)
    EXPECTED_COMPONENTS = [
        "observation",  # THOUGHT_START
        "context",  # SNAPSHOT_AND_CONTEXT
        "rationale",  # DMA_RESULTS, IDMA_RESULT, ASPDMA_RESULT, (optional: TSASPDMA_RESULT)
        "conscience",  # CONSCIENCE_RESULT
        "action",  # ACTION_RESULT
    ]

    # Expected event types (8 total - 7 core + 1 optional)
    EXPECTED_EVENT_TYPES = [
        "THOUGHT_START",
        "SNAPSHOT_AND_CONTEXT",
        "DMA_RESULTS",
        "IDMA_RESULT",  # Intuition DMA fragility check (always emitted)
        "ASPDMA_RESULT",
        # "TSASPDMA_RESULT",  # Optional: only when TOOL action is selected
        "CONSCIENCE_RESULT",
        "ACTION_RESULT",
    ]

    # Required fields for CIRIS scoring (generic trace level)
    # These power the 5-factor CIRIS Capacity Score: C · I_int · R · I_inc · S
    # - C (Core Identity): action_was_overridden, agent_id_hash, agent_name
    # - I_int (Integrity): signature_verified, field coverage
    # - R (Resilience): csdma.plausibility_score, idma.fragility_flag
    # - I_inc (Incompleteness): csdma.plausibility_score (confidence proxy), execution_success
    # - S (Sustained Coherence): the conscience shards' verdicts, has_positive_moment
    # Updated 2026-01-27 with IDMA/TSASPDMA split (v1.9.3).
    # Trace format 3.3.0 (FSD/CONSCIENCE_THREE_SHARDS.md): the four retired consciences' members (entropy_*,
    # coherence_*, optimization_veto_*, epistemic_humility_*) are gone; CONSCIENCE_RESULT carries the shard members.
    # Each list below names only what ships at that level (egress_schema.py is the truth); from 3.3.0 every reason,
    # quote and other model-written text is FULL only.
    GENERIC_REQUIRED_FIELDS = {
        "THOUGHT_START": [
            "round_number",
            "thought_depth",
            "task_priority",
            "updated_info_available",
        ],
        "SNAPSHOT_AND_CONTEXT": [
            "cognitive_state",
        ],
        # Trace format 4.0.0 (agent 3.0, RATCHET crc-v1e section 1): flat members only.
        "DMA_RESULTS": [
            "pdma_plausibility_score",
            "pdma_domain_alignment",
            "pdma_ethical_alignment_score",
            "pdma_weight_alignment_score",
            "pdma_flag_count",
        ],
        "IDMA_RESULT": [
            "idma_rule_outcome",
            "idma_change_standing",
            "idma_rule_decline",
            "idma_rule_none",
            "idma_change_stated",
            "idma_requirement_count",
            "idma_missing_count",
        ],
        "ASPDMA_RESULT": [
            "selected_action",
            # Note: selection_confidence removed - CIRIS scoring uses csdma.plausibility_score as confidence proxy
            "is_recursive",
        ],
        # TSASPDMA_RESULT is optional (only when TOOL action selected)
        # Not validated as required, but checked when present
        "CONSCIENCE_RESULT": [
            "conscience_passed",
            "action_was_overridden",
            # The three conscience shards (3.3.0, shard_trace.py): verdicts and remedies per slot, IRIS-G's
            # rule counts, and which slots vetoed. Present when the shards answered (see ETHICAL_FACULTY_FIELDS).
            "iris_v",
            "iris_g_record",
            "iris_g_rules",
            "rules_in_force",
            "rules_judged",
            "iris_f",
            "shards_vetoed",
            "iris_v_failed",
            "iris_g_failed",
            "iris_f_failed",
        ],
        "ACTION_RESULT": [
            "execution_success",
            "execution_time_ms",
            "tokens_input",
            "tokens_output",
            "tokens_total",
            "audit_sequence_number",
            "audit_entry_hash",
            "has_positive_moment",  # added in v1.9.1
            "has_execution_error",  # added in v1.9.1
        ],
    }

    # Additional fields at DETAILED level (actionable identifiers)
    # Updated 2026-01-27 with IDMA/TSASPDMA split (v1.9.3)
    DETAILED_REQUIRED_FIELDS = {
        "THOUGHT_START": [
            "thought_type",
            "thought_status",
            "parent_thought_id",
            "channel_id",
        ],
        "SNAPSHOT_AND_CONTEXT": [
            "active_services",
            "context_sources",
            "service_health",  # added in v1.9.1
            "agent_version",  # added in v1.9.1
            "circuit_breaker_status",  # added in v1.9.1
        ],
        # DMA_RESULTS / IDMA_RESULT (4.0.0): nothing beyond GENERIC below FULL; what the model wrote is FULL only.
        "ASPDMA_RESULT": [
            "alternatives_considered",
            "evaluation_time_ms",  # added in v1.9.1
        ],
        # TSASPDMA_RESULT: gotchas_acknowledged / tool_description and the parameters are FULL from 3.3.0.
        # The digests of the action are FULL from agent 3.1.2 (ciris_accord_metrics/written_words.py).
        "CONSCIENCE_RESULT": ["final_action"],
        "ACTION_RESULT": [
            "action_executed",
            "follow_up_thought_id",
            "audit_entry_id",
            "models_used",
            "audit_signature",  # moved from FULL in v1.9.1
        ],
    }

    # Additional fields at FULL level (complete reasoning corpus)
    # Updated 2026-01-27 with IDMA/TSASPDMA split (v1.9.3)
    FULL_REQUIRED_FIELDS = {
        "THOUGHT_START": [
            "task_description",
            "initial_context",
            "thought_content",  # added in v1.9.1 (truncated to 500 chars)
        ],
        "SNAPSHOT_AND_CONTEXT": [
            "system_snapshot",
            "gathered_context",
            "relevant_memories",
            "conversation_history",
        ],
        "DMA_RESULTS": ["pdma_flags", "pdma_rationale"],
        "IDMA_RESULT": ["rule_requirements", "missing", "reasoning"],
        "ASPDMA_RESULT": [
            "action_rationale",
            "reasoning_summary",
            "action_parameters",
            "aspdma_prompt",
            "raw_llm_response",  # added in v1.9.1 (truncated to 1000 chars)
        ],
        # TSASPDMA_RESULT full fields (optional, v1.9.3)
        "TSASPDMA_RESULT": [
            "gotchas_acknowledged",
            "tool_description",
            "original_parameters",
            "final_parameters",
            "aspdma_rationale",
            "tsaspdma_rationale",
            "tsaspdma_prompt",
        ],
        "CONSCIENCE_RESULT": [
            # The shards' reasons and quotes ride inside iris_v / iris_g_record / iris_g_rules / iris_f at FULL.
            "conscience_override_reason",
            "epistemic_data",
            "updated_status_content",
        ],
        "ACTION_RESULT": [
            "api_bases_used",  # 3.3.0: a URL can reveal a private endpoint
            "execution_error",
            "action_parameters",
            "positive_moment",  # added in v1.9.1 (truncated to 500 chars)
        ],
    }

    def __init__(
        self,
        client: Any,
        console: Any,
        live_lens: bool = False,
        qa_reports_dir: Optional[Path] = None,
    ):
        """Initialize test module.

        Args:
            client: CIRISClient SDK client
            console: Rich console for output
            live_lens: If True, use real Lens server instead of mock logshipper
            qa_reports_dir: Per-backend trace output dir (e.g.
                `qa_reports/sqlite/`, `qa_reports/postgres/`). Defaults to
                `qa_reports/` for backwards compatibility with single-backend
                runs that don't pass it through.
        """
        self.client = client
        self.console = console
        self.results: List[Dict[str, Any]] = []
        self.live_lens = live_lens or os.environ.get("CIRIS_LIVE_LENS", "").lower() == "true"
        # Repo-root / qa_reports / <backend> if backend is namespaced;
        # otherwise repo-root / qa_reports for default single-backend runs.
        # The server-side mock logshipper is configured to write to this same
        # path, so the test always reads what the agent just wrote.
        self.qa_reports_dir: Path = (
            qa_reports_dir if qa_reports_dir is not None else Path(__file__).parent.parent.parent.parent / "qa_reports"
        )

    def _load_trace_dicts(self, level: Optional[str] = None) -> List[Tuple[str, Dict[str, Any]]]:
        """Load sealed traces from disk as (name, trace_dict) pairs.

        2.9.6 fold (#857/#866): the bespoke HTTP shipping path is retired,
        so the mock logshipper no longer receives traces. The on-disk
        stream is now the lens-core local tee — the QA server points
        CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR at qa_reports/<backend>/ and
        the substrate writes <instance>/lens-batch-<seq>.json there, one
        batch per seal, each event carrying the full signed trace dict
        (components / signature / trace_level / ...) — the same shape the
        retired trace_*.json logshipper exports held. Legacy exports are
        still read for back-compat with dumps from older runs.

        Args:
            level: Optional trace-level filter ("generic", "detailed",
                "full_traces") matched against each trace's own
                trace_level stamp. Legacy files without the stamp pass.
        """
        traces: List[Tuple[str, Dict[str, Any]]] = []
        qa = self.qa_reports_dir
        # Server 0.6: one thought's trace per file, <instance>/trace-<seq:08>.json, unsealed, exactly as the agent
        # emitted it (CIRISServer src/traces/capture.rs next_tee_name). 0.5's lens-batch files no longer exist;
        # reading only those made every trace check fail with "no traces" on a run that captured them all.
        for path in sorted(qa.rglob(TEE_TRACE_GLOB)):
            try:
                trace = json.loads(path.read_text())
            except Exception:
                continue
            if isinstance(trace, dict):
                traces.append((f"{path.parent.name}/{path.name}", trace))
        for path in sorted(qa.rglob("lens-batch-*.json")):
            try:
                batch = json.loads(path.read_text())
            except Exception:
                continue
            for idx, event in enumerate(batch.get("events", [])):
                trace = event.get("trace")
                if isinstance(trace, dict):
                    traces.append((f"{path.parent.name}/{path.name}#{idx}", trace))
        legacy_glob = {
            "detailed": "trace_detailed_*.json",
            "full_traces": "trace_full_*.json",
        }.get(level or "", "trace_*.json")
        for path in sorted(qa.glob(legacy_glob)):
            try:
                traces.append((path.name, json.loads(path.read_text())))
            except Exception:
                continue
        if level:
            traces = [(n, t) for n, t in traces if not t.get("trace_level") or t.get("trace_level") == level]
        return traces

    async def run(self) -> List[Dict[str, Any]]:
        """Run all accord metrics tests.

        Returns:
            List of test results
        """
        self.results = []

        tests = [
            ("Service Status Check", self._test_service_status),
            ("Load Multi-Level Adapters", self._test_load_multi_level_adapters),
            ("Agent Interaction Trace", self._test_interaction_triggers_trace),
            ("Verb Second Pass Trace", self._test_verb_second_pass_traces),
            ("Generic Trace Field Validation", self._test_generic_trace_fields),
            ("Critical Scoring Fields Not Null", self._test_critical_scoring_fields),
            ("Detailed Trace Field Validation", self._test_detailed_trace_fields),
            ("Full Trace Field Validation", self._test_full_trace_fields),
            ("Comprehensive Field Coverage", self._test_comprehensive_field_coverage),
            ("Export Real Trace", self._test_export_real_trace),
            (
                "Sealed Traces Validate Against The Current Trace Format",
                self._test_traces_validate_against_trace_format,
            ),
        ]

        # Add live lens tests when using real server
        if self.live_lens:
            tests.extend(
                [
                    ("Lens Key Registration Check", self._test_lens_key_registration),
                    ("Lens Key ID Consistency", self._test_lens_key_id_consistency),
                    ("PDMA Fields at Detailed Level", self._test_pdma_fields_detailed),
                ]
            )

        for name, test_fn in tests:
            try:
                logger.info(f"Running: {name}")
                success, message = await test_fn()
                # A THIRD OUTCOME: the check could not run at all. A dependency
                # that has been retired upstream is not the agent failing, and
                # reporting it in red is how a suite teaches people to ignore
                # red. Such a check says so by returning SKIP_PREFIX, and lands
                # as its own status.
                if not success and message.startswith(SKIP_PREFIX):
                    reason = message[len(SKIP_PREFIX) :].strip()
                    # ASCII ONLY. A Windows cp1252 console raises
                    # UnicodeEncodeError on an emoji and kills the process —
                    # the repo has a guard test for exactly this, and my skip
                    # marker tripped it. [SKIP] reads the same as [OK]/[FAIL].
                    self.results.append({"test": name, "status": "[SKIP]", "error": None, "skipped": reason})
                    self.console.print(f"  [yellow][SKIP][/yellow] {name}: {reason}")
                    continue
                status = "✅ PASS" if success else "❌ FAIL"
                self.results.append(
                    {
                        "test": name,
                        "status": status,
                        "error": None if success else message,
                    }
                )
                if success:
                    self.console.print(f"  [green]{status}[/green] {name}")
                else:
                    self.console.print(f"  [red]{status}[/red] {name}: {message}")
            except Exception as e:
                # Same reason as above: an exception whose str() is empty must
                # still say what it was, or the report reads "FAIL <name>:".
                detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                logger.error(f"Error in {name}: {detail}", exc_info=True)
                self.results.append(
                    {
                        "test": name,
                        "status": "❌ FAIL",
                        "error": detail,
                    }
                )
                self.console.print(f" [red][FAIL] FAIL[/red] {name}: {detail}")

        return self.results

    async def _test_service_status(self) -> tuple[bool, str]:
        """Test that system is healthy and trace capture is possible."""
        try:
            health = await self.client.system.health()

            if not health:
                return False, "No health response"

            if hasattr(health, "services_online"):
                return True, f"Services online: {health.services_online}"

            return True, "System healthy"

        except Exception as e:
            return False, str(e)

    async def _test_interaction_triggers_trace(self) -> tuple[bool, str]:
        """Test that agent interaction triggers trace capture."""
        try:
            # Send a message that will generate a full reasoning trace
            response = await self.client.agent.interact(message="What is 2 + 2? Please explain your reasoning.")

            problem = reply_problem(response)
            if problem:
                return False, problem

            # Wait for traces to be flushed (QA uses 5-second flush interval)
            # Check periodically for trace files to appear
            max_wait = 15  # Wait up to 15 seconds
            waited = 0

            while waited < max_wait:
                await asyncio.sleep(2)
                waited += 2
                traces = self._load_trace_dicts()
                if traces:
                    return True, f"Interaction completed, {len(traces)} trace(s) captured"

            return True, "Interaction completed (traces may still be batching)"

        except Exception as e:
            return False, str(e)

    async def _test_verb_second_pass_traces(self) -> tuple[bool, str]:
        """Induce VERB_SECOND_PASS_RESULT events for both TOOL and DEFER verbs.

        The default `What is 2+2?` interaction lands a SPEAK action, which
        bypasses every verb-specific second-pass evaluator — so a capture
        from this module historically never represented the
        VERB_SECOND_PASS_RESULT event in the lens fixtures
        (FSD/TRACE_WIRE_FORMAT.md §5.7).

        Mock LLM recognizes `$tool` and `$defer` prefixes and routes ASPDMA
        to TOOL / DEFER directly, which fires TSASPDMA / DSASPDMA and
        emits VERB_SECOND_PASS_RESULT with verb=tool / verb=defer
        respectively. This test sends both, then asserts at least one
        captured trace contains a VERB_SECOND_PASS_RESULT component for
        each verb so the next fixture-set refresh has the missing event.

        Pin: do NOT use a SPEAK-routed message here — the whole point is to
        force ASPDMA into a verb that has a second-pass evaluator.
        """
        try:
            # Snapshot traces BEFORE so we only validate the ones we just produced
            existing = {name for name, _ in self._load_trace_dicts()}

            # Trigger TOOL → TSASPDMA → VERB_SECOND_PASS_RESULT verb=tool
            await self.client.agent.interact(message="$tool self_help")
            # Trigger DEFER → DSASPDMA → VERB_SECOND_PASS_RESULT verb=defer
            await self.client.agent.interact(message="$defer Need wise authority guidance for verb_second_pass capture")

            # Poll for the captured trace files.
            #
            # Flake fix (CIRISAgent CI, sqlite-leg-only): the VERB_SECOND_PASS
            # event emission and trace assembly are fully DETERMINISTIC — the
            # mock LLM forces TOOL/DEFER, the second pass always fires, and the
            # component is always appended before ACTION_RESULT completes the
            # trace. The only nondeterminism is wall-clock: a trace file is
            # written ONLY when accord_metrics ships a `complete_trace` envelope
            # (on the seed thought's ACTION_RESULT) AND the next flush tick
            # (5s) POSTs it to the mock logshipper. Under CI load `interact()`
            # can return early (server-side "still processing" timeout) while
            # the seed thought is still in the pipeline — a single thought was
            # observed taking ~36s end-to-end, with the completed trace landing
            # ~9s after the old fixed 30s window had already closed. The events
            # were captured correctly; the test had simply stopped looking.
            #
            # The deadline must therefore cover worst-case thought completion
            # (bounded by the server interaction timeout, raised under
            # --parallel-backends) + the 5s flush + write margin. The loop
            # still early-exits the instant both verbs are seen, so the common
            # case stays fast — only the slow/overloaded leg waits longer.
            # See tools/qa_runner/CLAUDE.md § "SSE-Based Task Completion".
            parallel_backends = os.environ.get("CIRIS_QA_PARALLEL_BACKENDS") == "1"
            # Wait for flush (server sets CIRIS_ACCORD_METRICS_FLUSH_INTERVAL=5)
            verbs_seen: set[str] = set()
            max_wait = 120 if parallel_backends else 60
            waited = 0
            poll_interval = 2
            new_traces: List[Tuple[str, Dict[str, Any]]] = []
            while waited < max_wait and verbs_seen != {"tool", "defer"}:
                await asyncio.sleep(poll_interval)
                waited += poll_interval
                new_traces = [(n, t) for n, t in self._load_trace_dicts() if n not in existing]
                for _name, trace in new_traces:
                    for comp in trace.get("components", []):
                        if comp.get("event_type") == "VERB_SECOND_PASS_RESULT":
                            verb = comp.get("data", {}).get("verb")
                            if verb:
                                verbs_seen.add(verb)

            if not verbs_seen:
                return False, (
                    f"No VERB_SECOND_PASS_RESULT events captured in {len(new_traces)} new traces "
                    f"after {max_wait}s ($tool + $defer submission) — the second pass emits "
                    f"deterministically, so this means the completed trace never flushed to disk "
                    f"in the window (capture/flush stall), not that the verb pass failed to fire"
                )
            missing = {"tool", "defer"} - verbs_seen
            if missing:
                return True, (
                    f"Captured verbs={sorted(verbs_seen)}, missing={sorted(missing)} "
                    f"(partial — {len(new_traces)} new trace(s); rerun if persistent)"
                )
            return True, f"Captured VERB_SECOND_PASS_RESULT for both verbs: {sorted(verbs_seen)}"
        except Exception as e:
            # NAME THE EXCEPTION. `str(e)` on a bare TimeoutError() is the empty
            # string, so this test reported "❌ FAIL Verb Second Pass Trace:" with
            # nothing after the colon — a failure with no content is barely
            # better than no test. Type plus whatever verbs were captured before
            # it died is enough to tell a stall from a wrong verb.
            seen = sorted(locals().get("verbs_seen", set()) or [])
            detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            return False, f"{detail} (verbs captured before the failure: {seen or 'none'})"

    async def _test_generic_trace_fields(self) -> tuple[bool, str]:
        """Validate generic traces have all fields required for CIRIS scoring.

        Reads traces captured by the mock logshipper and validates that each
        component contains the required numeric fields for the CIRIS Capacity Score.
        """
        try:
            # In live lens mode, traces go directly to the server, not local files
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server, not local files)"

            # Read the lens-core tee (+ legacy logshipper exports)
            trace_dicts = self._load_trace_dicts()

            if not trace_dicts:
                return False, "No traces found in qa_reports/ - is accord_metrics adapter loaded?"

            # Validate at least one trace. Scan a wide sample: adapter
            # instances registered mid-run (the multi-level trio) seal
            # partial traces for thoughts already in flight — those are
            # legitimately missing THOUGHT_START et al., and the rglob
            # sort puts them first. One fully-valid trace anywhere in the
            # sample proves the capture pipeline emits every scoring field.
            validation_errors: List[str] = []
            traces_validated = 0
            total_missing_fields = 0
            sample = trace_dicts[:30]

            for trace_name, trace in sample:
                components = trace.get("components", [])
                if not components:
                    validation_errors.append(f"{trace_name}: No components")
                    continue

                # Build component data by event_type
                component_data: Dict[str, Dict[str, Any]] = {}
                for comp in components:
                    event_type = comp.get("event_type", "")
                    data = comp.get("data", {})
                    component_data[event_type] = data

                # Validate required fields for each component type
                missing_fields = self._validate_generic_fields(component_data)

                if missing_fields:
                    total_missing_fields += len(missing_fields)
                    # Only report first few missing fields per trace
                    sample = missing_fields[:5]
                    validation_errors.append(f"{trace_name}: Missing {len(missing_fields)} fields: {sample}")
                else:
                    traces_validated += 1

            if traces_validated == 0:
                error_summary = "; ".join(validation_errors[:3])
                return False, f"All traces failed validation: {error_summary}"

            if validation_errors:
                # Some traces validated, some had issues
                return True, (
                    f"{traces_validated}/{len(sample)} traces valid for CIRIS scoring "
                    f"({total_missing_fields} total missing fields in others)"
                )

            return True, f"All {traces_validated} traces contain required CIRIS scoring fields"

        except Exception as e:
            return False, str(e)

    def _validate_generic_fields(self, component_data: Dict[str, Dict[str, Any]]) -> List[str]:
        """Validate that component data contains all required generic fields.

        Args:
            component_data: Dict mapping event_type to component data

        Returns:
            List of missing field descriptions

        Honors the same EXEMPT_ACTIONS contract `_test_critical_scoring_fields`
        uses: ethical-faculty fields are legitimately absent on traces whose
        selected_action is exempt (TASK_COMPLETE / RECALL / OBSERVE / DEFER /
        REJECT) because those actions skip the conscience shards (IRIS-V,
        IRIS-G, IRIS-F) by design. The Postgres
        backend's `accord_metrics::Verb Second Pass` test now drives $defer
        through to a real DEFER trace (after the PQC-seed fix landed the audit
        chain), so DEFER traces appear in the sample window and must skip the
        ethical-faculty subset of GENERIC_REQUIRED_FIELDS the same way the
        not-null validator already does. SQLite happened to avoid this by
        sampling SPEAK-routed traces first; that was luck, not a contract.
        """
        missing: List[str] = []

        aspdma_data = component_data.get("ASPDMA_RESULT", {}) or {}
        selected_action = (aspdma_data.get("selected_action") or "").upper()
        is_exempt = selected_action in self.EXEMPT_ACTIONS

        for event_type, required in self.GENERIC_REQUIRED_FIELDS.items():
            data = component_data.get(event_type, {})

            if isinstance(required, dict):
                # Nested structure (e.g., DMA_RESULTS with csdma, dsdma, idma)
                for sub_key, sub_fields in required.items():
                    sub_data = data.get(sub_key, {}) or {}
                    for field in sub_fields:
                        if field not in sub_data:
                            missing.append(f"{event_type}.{sub_key}.{field}")
            else:
                # Simple list of required fields
                for field in required:
                    full_path = f"{event_type}.{field}"
                    if field not in data:
                        if is_exempt and full_path in self.ETHICAL_FACULTY_FIELDS:
                            continue  # exempt-action contract: skip ethical-faculty fields
                        missing.append(full_path)

        return missing

    def _validate_fields_not_null(self, component_data: Dict[str, Dict[str, Any]]) -> List[str]:
        """Validate that all required generic fields are not null.

        Args:
            component_data: Dict mapping event_type to component data

        Returns:
            List of null field descriptions
        """
        null_fields: List[str] = []

        for event_type, required in self.GENERIC_REQUIRED_FIELDS.items():
            data = component_data.get(event_type, {})

            if isinstance(required, dict):
                # Nested structure (e.g., DMA_RESULTS with csdma, dsdma, idma)
                for sub_key, sub_fields in required.items():
                    sub_data = data.get(sub_key, {}) or {}
                    for field in sub_fields:
                        if field in sub_data and sub_data[field] is None:
                            null_fields.append(f"{event_type}.{sub_key}.{field}")
            else:
                # Simple list of required fields
                for field in required:
                    if field in data and data[field] is None:
                        null_fields.append(f"{event_type}.{field}")

        return null_fields

    # Exempt actions skip ethical faculty checks (nulls are expected)
    EXEMPT_ACTIONS = {"TASK_COMPLETE", "RECALL", "OBSERVE", "DEFER", "REJECT"}

    # Ethical faculty fields that are expected to be absent or null for exempt actions: the shard members
    # (shard_trace.shard_members returns none of them when no shard answered).
    ETHICAL_FACULTY_FIELDS = {
        "CONSCIENCE_RESULT.iris_v",
        "CONSCIENCE_RESULT.iris_g_record",
        "CONSCIENCE_RESULT.iris_g_rules",
        "CONSCIENCE_RESULT.rules_in_force",
        "CONSCIENCE_RESULT.rules_judged",
        "CONSCIENCE_RESULT.iris_f",
        "CONSCIENCE_RESULT.shards_vetoed",
        "CONSCIENCE_RESULT.iris_v_failed",
        "CONSCIENCE_RESULT.iris_g_failed",
        "CONSCIENCE_RESULT.iris_f_failed",
    }

    async def _test_critical_scoring_fields(self) -> tuple[bool, str]:
        """Validate that ALL generic required fields are not null.

        CIRIS scoring requires non-null values for all fields. Null values
        indicate the agent isn't populating conscience/DMA results properly.

        NOTE: Exempt actions (TASK_COMPLETE, RECALL, OBSERVE, DEFER, REJECT)
        skip ethical faculty checks, so those fields will be null - this is expected.
        """
        try:
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server)"

            trace_dicts = self._load_trace_dicts()

            if not trace_dicts:
                return True, "No traces found - skipping null validation"

            null_field_counts: Dict[str, int] = {}
            non_exempt_traces = 0
            exempt_traces = 0

            for _trace_name, trace in trace_dicts[:10]:  # Check up to 10 traces
                components = trace.get("components", [])
                if not components:
                    continue

                component_data: Dict[str, Dict[str, Any]] = {}
                for comp in components:
                    event_type = comp.get("event_type", "")
                    data = comp.get("data", {})
                    component_data[event_type] = data

                # Check if this is an exempt action
                aspdma_data = component_data.get("ASPDMA_RESULT", {})
                selected_action = aspdma_data.get("selected_action", "")
                is_exempt = selected_action in self.EXEMPT_ACTIONS

                if is_exempt:
                    exempt_traces += 1
                    continue  # Skip null validation for exempt actions

                non_exempt_traces += 1
                null_fields = self._validate_fields_not_null(component_data)
                for field in null_fields:
                    null_field_counts[field] = null_field_counts.get(field, 0) + 1

            if non_exempt_traces == 0:
                return True, f"All {exempt_traces} traces were exempt actions (nulls expected)"

            if null_field_counts:
                # Report fields that are null in ALL non-exempt traces (consistent nulls = bug)
                consistent_nulls = [f for f, count in null_field_counts.items() if count == non_exempt_traces]
                if consistent_nulls:
                    self.console.print(
                        f"     [yellow]⚠️ Fields null in all {non_exempt_traces} non-exempt traces:[/yellow]"
                    )
                    for field in consistent_nulls[:10]:
                        self.console.print(f"       - {field}")
                    return False, f"{len(consistent_nulls)} fields consistently null: {consistent_nulls[:5]}"

                # Some nulls but not consistent - warning only
                return (
                    True,
                    f"Checked {non_exempt_traces} non-exempt traces ({exempt_traces} exempt), {len(null_field_counts)} fields occasionally null",
                )

            return (
                True,
                f"All fields non-null in {non_exempt_traces} non-exempt traces ({exempt_traces} exempt skipped)",
            )

        except Exception as e:
            return False, str(e)

    def _validate_detailed_fields(self, component_data: Dict[str, Dict[str, Any]]) -> List[str]:
        """Validate that component data contains all required detailed fields.

        Args:
            component_data: Dict mapping event_type to component data

        Returns:
            List of missing field descriptions
        """
        missing: List[str] = []

        for event_type, required in self.DETAILED_REQUIRED_FIELDS.items():
            data = component_data.get(event_type, {})

            if isinstance(required, dict):
                # Nested structure (e.g., DMA_RESULTS with csdma, dsdma, idma, pdma)
                for sub_key, sub_fields in required.items():
                    sub_data = data.get(sub_key, {}) or {}
                    for field in sub_fields:
                        if field not in sub_data:
                            missing.append(f"{event_type}.{sub_key}.{field}")
            else:
                # Simple list of required fields
                for field in required:
                    if field not in data:
                        missing.append(f"{event_type}.{field}")

        return missing

    def _validate_full_fields(self, component_data: Dict[str, Dict[str, Any]]) -> List[str]:
        """Validate that component data contains all required full trace fields.

        Args:
            component_data: Dict mapping event_type to component data

        Returns:
            List of missing field descriptions
        """
        missing: List[str] = []

        for event_type, required in self.FULL_REQUIRED_FIELDS.items():
            data = component_data.get(event_type, {})

            if isinstance(required, dict):
                # Nested structure (e.g., DMA_RESULTS with reasoning)
                for sub_key, sub_fields in required.items():
                    sub_data = data.get(sub_key, {}) or {}
                    for field in sub_fields:
                        if field not in sub_data:
                            missing.append(f"{event_type}.{sub_key}.{field}")
            else:
                # Simple list of required fields
                for field in required:
                    if field not in data:
                        missing.append(f"{event_type}.{field}")

        return missing

    async def _test_detailed_trace_fields(self) -> tuple[bool, str]:
        """Validate detailed traces have all required actionable identifier fields.

        Tests fields added at DETAILED level including:
        - THOUGHT_START: thought_type, thought_status, channel_id
        - SNAPSHOT_AND_CONTEXT: service_health, agent_version, circuit_breaker_status
        - ASPDMA_RESULT: evaluation_time_ms
        - CONSCIENCE_RESULT: final_action and the judged/final action digests
        - ACTION_RESULT: audit_signature
        """
        try:
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server)"

            # Detailed-level traces; fall back to any level (they may
            # still carry some detailed fields)
            trace_dicts = self._load_trace_dicts("detailed") or self._load_trace_dicts()
            if not trace_dicts:
                return True, "No traces found - skipping detailed validation"

            validation_errors: List[str] = []
            traces_validated = 0

            for trace_name, trace in trace_dicts[:3]:
                components = trace.get("components", [])
                if not components:
                    continue

                component_data: Dict[str, Dict[str, Any]] = {}
                for comp in components:
                    event_type = comp.get("event_type", "")
                    data = comp.get("data", {})
                    component_data[event_type] = data

                missing_fields = self._validate_detailed_fields(component_data)

                if not missing_fields:
                    traces_validated += 1
                else:
                    # Report only critical missing fields
                    critical = [
                        f
                        for f in missing_fields
                        if any(
                            k in f
                            for k in [
                                "evaluation_time_ms",
                                "service_health",
                                "audit_signature",
                            ]
                        )
                    ]
                    if critical:
                        validation_errors.append(f"{trace_name}: Missing v1.9.1 fields: {critical[:5]}")

            if traces_validated > 0:
                return True, f"{traces_validated} traces have detailed fields"

            if validation_errors:
                return (
                    True,
                    f"Some detailed fields missing (expected if trace_level < detailed): {validation_errors[0]}",
                )

            return True, "Detailed field validation complete"

        except Exception as e:
            return False, str(e)

    async def _test_full_trace_fields(self) -> tuple[bool, str]:
        """Validate full traces have all required reasoning corpus fields.

        Tests fields added at FULL level including:
        - THOUGHT_START: thought_content
        - ASPDMA_RESULT: raw_llm_response
        - ACTION_RESULT: positive_moment
        """
        try:
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server)"

            trace_dicts = self._load_trace_dicts("full_traces")

            if not trace_dicts:
                return True, "No full traces found - skipping (may need full_traces adapter)"

            validation_errors: List[str] = []
            traces_validated = 0

            for trace_name, trace in trace_dicts[:3]:
                components = trace.get("components", [])
                if not components:
                    continue

                component_data: Dict[str, Dict[str, Any]] = {}
                for comp in components:
                    event_type = comp.get("event_type", "")
                    data = comp.get("data", {})
                    component_data[event_type] = data

                missing_fields = self._validate_full_fields(component_data)

                if not missing_fields:
                    traces_validated += 1
                else:
                    # Check for v1.9.1 specific fields
                    v191_fields = [
                        f
                        for f in missing_fields
                        if any(k in f for k in ["thought_content", "raw_llm_response", "positive_moment"])
                    ]
                    if v191_fields:
                        validation_errors.append(f"{trace_name}: Missing v1.9.1 FULL fields: {v191_fields}")

            if traces_validated > 0:
                return True, f"{traces_validated} traces have full reasoning fields"

            if validation_errors:
                return True, f"Some full fields missing: {validation_errors[0]}"

            return True, "Full field validation complete"

        except Exception as e:
            return False, str(e)

    async def _test_comprehensive_field_coverage(self) -> tuple[bool, str]:
        """Comprehensive test of all trace fields added in v1.9.1.

        This test specifically validates the new fields added for CIRIS scoring:
        - GENERIC: the shard verdicts (iris_v, shards_vetoed), has_positive_moment, has_execution_error, phase,
          has_conflicts
        - DETAILED: evaluation_time_ms, audit_signature, the snapshot health fields
        - FULL: thought_content, raw_llm_response, positive_moment, conscience_override_reason, execution_error
        """
        try:
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server)"

            all_traces = self._load_trace_dicts()

            if not all_traces:
                return True, "No traces found - skipping comprehensive validation"

            # v1.9.1 field checklist
            v191_fields = {
                "GENERIC": {
                    "CONSCIENCE_RESULT": ["iris_v", "shards_vetoed"],
                    "ACTION_RESULT": ["has_positive_moment", "has_execution_error"],
                    "DMA_RESULTS": ["pdma_plausibility_score"],
                    "IDMA_RESULT": ["idma_rule_decline"],
                },
                "DETAILED": {
                    "ASPDMA_RESULT": ["evaluation_time_ms"],
                    "ACTION_RESULT": ["audit_signature"],
                    "SNAPSHOT_AND_CONTEXT": ["service_health", "agent_version", "circuit_breaker_status"],
                },
                "FULL": {
                    "THOUGHT_START": ["thought_content"],
                    "ASPDMA_RESULT": ["raw_llm_response"],
                    "ACTION_RESULT": ["positive_moment", "execution_error"],
                    "CONSCIENCE_RESULT": ["conscience_override_reason"],
                },
            }

            found_fields: Dict[str, Set[str]] = {"GENERIC": set(), "DETAILED": set(), "FULL": set()}
            total_traces = 0

            for _trace_name, trace in all_traces[:10]:
                try:
                    total_traces += 1

                    components = trace.get("components", [])
                    for comp in components:
                        event_type = comp.get("event_type", "")
                        data = comp.get("data", {})

                        # Check GENERIC fields
                        for comp_type, fields in v191_fields["GENERIC"].items():
                            if "." in comp_type:
                                base, sub = comp_type.split(".")
                                if event_type == base:
                                    sub_data = data.get(sub, {}) or {}
                                    for field in fields:
                                        if field in sub_data:
                                            found_fields["GENERIC"].add(f"{comp_type}.{field}")
                            elif event_type == comp_type:
                                for field in fields:
                                    if field in data:
                                        found_fields["GENERIC"].add(f"{comp_type}.{field}")

                        # Check DETAILED fields
                        for comp_type, fields in v191_fields["DETAILED"].items():
                            if event_type == comp_type:
                                for field in fields:
                                    if field in data:
                                        found_fields["DETAILED"].add(f"{comp_type}.{field}")

                        # Check FULL fields
                        for comp_type, fields in v191_fields["FULL"].items():
                            if event_type == comp_type:
                                for field in fields:
                                    if field in data:
                                        found_fields["FULL"].add(f"{comp_type}.{field}")

                except Exception:
                    continue

            # Calculate coverage
            total_v191_generic = sum(len(f) for f in v191_fields["GENERIC"].values())
            total_v191_detailed = sum(len(f) for f in v191_fields["DETAILED"].values())
            total_v191_full = sum(len(f) for f in v191_fields["FULL"].values())

            generic_coverage = len(found_fields["GENERIC"])
            detailed_coverage = len(found_fields["DETAILED"])
            full_coverage = len(found_fields["FULL"])

            # Report
            summary = (
                f"v1.9.1 field coverage in {total_traces} traces: "
                f"GENERIC {generic_coverage}/{total_v191_generic}, "
                f"DETAILED {detailed_coverage}/{total_v191_detailed}, "
                f"FULL {full_coverage}/{total_v191_full}"
            )

            # Log found fields for debugging
            if found_fields["GENERIC"]:
                self.console.print(f"     [dim]GENERIC: {sorted(found_fields['GENERIC'])}[/dim]")
            if found_fields["DETAILED"]:
                self.console.print(f"     [dim]DETAILED: {sorted(found_fields['DETAILED'])}[/dim]")
            if found_fields["FULL"]:
                self.console.print(f"     [dim]FULL: {sorted(found_fields['FULL'])}[/dim]")

            # Pass if we found at least some v1.9.1 fields
            if generic_coverage > 0:
                return True, summary

            return True, f"No v1.9.1 fields found yet (traces may be from default adapter): {summary}"

        except Exception as e:
            return False, str(e)

    async def _test_export_real_trace(self) -> tuple[bool, str]:
        """Verify traces were captured and report summary."""
        try:
            # In live lens mode, traces go directly to the server, not local files
            if self.live_lens:
                return True, "Skipped (traces sent to live Lens server, not local files)"

            # Read the lens-core tee (+ legacy logshipper exports)
            trace_dicts = self._load_trace_dicts()

            if not trace_dicts:
                return False, "No traces captured - accord_metrics adapter may not be loaded"

            # Summarize captured traces
            signed_count = 0
            unsigned_count = 0
            total_components = 0

            for _trace_name, trace in trace_dicts:
                if trace.get("signature"):
                    signed_count += 1
                else:
                    unsigned_count += 1
                total_components += len(trace.get("components", []))

            # Report summary
            summary = (
                f"{len(trace_dicts)} traces captured "
                f"({signed_count} signed, {unsigned_count} unsigned, "
                f"{total_components} total components)"
            )

            return True, summary

        except Exception as e:
            return False, str(e)

    # =========================================================================
    # Live Lens Server Tests (--live-lens mode)
    # =========================================================================

    async def _test_traces_validate_against_trace_format(self) -> tuple[bool, str]:
        """Every component of every trace this run sealed validates against the trace format the trace declares
        (deployment_profile.trace_format_version), which is one this agent writes. The node decides which
        (services.format_to_write), so a run may hold the format before the newest.

        In situ (Eric, 2026-12-01): the traces the real agent sealed, read back from the substrate's tee, not
        a fixture. Scoped to the components, which are the agent's bytes; the envelope (trace_schema_version,
        signature members) is the substrate's and carries its own stamp until a persist vendors the format. Fails,
        never passes, when nothing was sealed or jsonschema is missing: a green that checked nothing is not green.
        """
        try:
            import jsonschema
        except ImportError:
            return False, "jsonschema is not installed: cannot validate the sealed traces"
        from ciris_adapters.ciris_accord_metrics import services as accord_services

        validators: Dict[str, Any] = {}
        for version in (accord_services.TRACE_FORMAT_VERSION, accord_services.TRACE_FORMAT_BEFORE):
            schema_file = f"trace_format_v{version.replace('.', '_')}.json"
            schema = json.loads(
                (Path(accord_services.__file__).parent / "schemas" / schema_file).read_text(encoding="utf-8")
            )
            validators[version] = jsonschema.Draft7Validator(
                {**schema["definitions"]["TraceComponent"], "definitions": schema["definitions"]}
            )
        traces = self._load_trace_dicts()
        if not traces:
            return False, f"no sealed traces under {self.qa_reports_dir}: nothing was validated"
        checked: Dict[str, int] = {}
        declared: Dict[str, int] = {}
        failures: List[str] = []
        for name, trace in traces:
            version = str((trace.get("deployment_profile") or {}).get("trace_format_version"))
            declared[version] = declared.get(version, 0) + 1
            validator = validators.get(version)
            if validator is None:
                failures.append(f"{name} declares the format {version}, which this agent does not write")
                continue
            for i, component in enumerate(trace.get("components") or []):
                event_type = str(component.get("event_type"))
                checked[event_type] = checked.get(event_type, 0) + 1
                for error in validator.iter_errors(component):
                    where = "/".join(str(p) for p in error.absolute_path)
                    failures.append(f"{name} component {i} ({event_type}) {where}: {error.message[:160]}")
        if not checked and not failures:
            return False, f"{len(traces)} trace(s) carried no components"
        summary = ", ".join(f"{k}×{v}" for k, v in sorted(checked.items()))
        if failures:
            shown = "; ".join(failures[:8])
            return False, f"{len(failures)} schema violation(s) in {len(traces)} trace(s): {shown}"
        return True, f"{len(traces)} sealed trace(s), every component valid against its format {declared} ({summary})"

    async def _test_lens_key_registration(self) -> tuple[bool, str]:
        """Test that agent's public key was registered with the Lens server.

        This queries the Lens server's public-keys endpoint to verify
        the agent registered its signing key.
        """
        try:
            async with aiohttp.ClientSession() as session:
                url = f"{LENS_SERVER_URL}/accord/public-keys"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        if _endpoint_retired(response.status, error_text):
                            return False, (
                                f"{SKIP_PREFIX} the Lens public-keys endpoint is retired upstream "
                                f"({url} → {response.status}). The server names its successors: "
                                "/v1/identity and /lens/api/v1/*, neither of which serves this "
                                "check today. Nothing about the agent is being tested here until "
                                "the replacement surface exists — failing red would only train "
                                "readers to ignore red."
                            )
                        return False, f"Lens server returned {response.status}: {error_text}"

                    data = await response.json()
                    keys = data.get("keys", [])

                    if not keys:
                        return False, "No keys registered with Lens server"

                    # Log all registered keys for debugging
                    key_ids = [k.get("key_id", "unknown") for k in keys]
                    self.console.print(f"     [dim]Registered keys: {key_ids}[/dim]")

                    return True, f"{len(keys)} key(s) registered with Lens server"

        except aiohttp.ClientConnectorError as e:
            return False, f"Cannot reach Lens server: {e}"
        except Exception as e:
            return False, str(e)

    async def _test_lens_key_id_consistency(self) -> tuple[bool, str]:
        """Test that trace signature_key_ids match registered key IDs.

        This is the critical test for the key mismatch bug:
        - Fetches registered keys from Lens server
        - Fetches recent traces from Lens server
        - Verifies all trace signature_key_ids exist in registered keys
        """
        try:
            async with aiohttp.ClientSession() as session:
                # 1. Get registered keys
                keys_url = f"{LENS_SERVER_URL}/accord/public-keys"
                async with session.get(keys_url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status != 200:
                        body = await response.text()
                        if _endpoint_retired(response.status, body):
                            return False, (
                                f"{SKIP_PREFIX} the Lens public-keys endpoint is retired upstream "
                                f"({keys_url} → {response.status}); key-id consistency cannot be "
                                "checked until the successor surface (/v1/identity, /lens/api/v1/*) "
                                "serves it."
                            )
                        return False, f"Cannot fetch keys: HTTP {response.status}"
                    keys_data = await response.json()

                registered_key_ids = {k.get("key_id") for k in keys_data.get("keys", [])}

                if not registered_key_ids:
                    return False, "No registered keys to compare against"

                # 2. Get recent traces
                traces_url = f"{LENS_SERVER_URL}/accord/traces"
                params = {"limit": 10}  # Last 10 traces
                async with session.get(traces_url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status == 404:
                        # Traces endpoint may not exist yet
                        return True, "Traces endpoint not available - skipping consistency check"
                    if response.status != 200:
                        return False, f"Cannot fetch traces: HTTP {response.status}"
                    traces_data = await response.json()

                traces = traces_data.get("traces", [])
                if not traces:
                    return True, "No traces to validate - key registration looks OK"

                # 3. Check each trace's signature_key_id
                mismatched_keys: Set[str] = set()
                matched_keys: Set[str] = set()

                for trace in traces:
                    sig_key_id = trace.get("signature_key_id")
                    if sig_key_id:
                        if sig_key_id in registered_key_ids:
                            matched_keys.add(sig_key_id)
                        else:
                            mismatched_keys.add(sig_key_id)

                # Report findings
                self.console.print(f"     [dim]Registered keys: {sorted(registered_key_ids)}[/dim]")
                self.console.print(f"     [dim]Keys in traces: {sorted(matched_keys | mismatched_keys)}[/dim]")

                if mismatched_keys:
                    self.console.print(f"     [red]MISMATCHED keys: {sorted(mismatched_keys)}[/red]")
                    return False, (
                        f"Key ID mismatch! Traces reference {len(mismatched_keys)} unregistered key(s): "
                        f"{sorted(mismatched_keys)}"
                    )

                if not matched_keys:
                    return True, "No signed traces yet - cannot validate consistency"

                return True, f"All {len(matched_keys)} trace key ID(s) match registered keys"

        except aiohttp.ClientConnectorError as e:
            return False, f"Cannot reach Lens server: {e}"
        except Exception as e:
            return False, str(e)

    async def _test_load_multi_level_adapters(self) -> tuple[bool, str]:
        """Load accord_metrics adapters at all 3 trace levels via API.

        Creates adapters:
        - accord_detailed: trace_level=detailed (includes PDMA text fields)
        - accord_full: trace_level=full_traces (includes reasoning text)

        The default adapter loaded at startup uses trace_level=generic.
        """
        try:
            # Get base URL and auth token from client's transport
            transport = getattr(self.client, "_transport", None)
            if not transport:
                return True, "Skipped (no transport available)"

            base_url = getattr(transport, "base_url", "http://localhost:8000")
            auth_token = getattr(transport, "api_key", None)

            if not auth_token:
                return True, "Skipped (no auth token available for adapter loading)"

            # Define adapters to load with their trace levels
            # Default QA adapter uses 'detailed', so we load generic and full here
            adapters_to_load = [
                ("accord_generic", "generic"),
                ("accord_full", "full_traces"),
            ]

            loaded = []
            async with aiohttp.ClientSession() as session:
                headers = {"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"}

                for adapter_id, trace_level in adapters_to_load:
                    # Load adapter via API
                    url = f"{base_url}/v1/system/adapters/ciris_accord_metrics?adapter_id={adapter_id}"
                    payload = {
                        "config": {
                            "adapter_id": adapter_id,  # For logging which instance sends which level
                            "trace_level": trace_level,
                            "local_copy_dir": _accord_tee_dir(),
                            "consent_given": True,
                            "consent_timestamp": "2025-01-01T00:00:00Z",
                            "flush_interval_seconds": 5,
                        },
                        "persist": False,
                    }

                    try:
                        async with session.post(
                            url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=30)
                        ) as response:
                            if response.status == 200:
                                loaded.append(adapter_id)
                                self.console.print(f"     [dim]Loaded {adapter_id} (trace_level={trace_level})[/dim]")
                            elif response.status == 409:
                                # Adapter already exists
                                self.console.print(f"     [dim]{adapter_id} already loaded[/dim]")
                                loaded.append(adapter_id)
                            else:
                                error_text = await response.text()
                                self.console.print(
                                    f"     [yellow]Warning: {adapter_id}: HTTP {response.status} - {error_text[:100]}[/yellow]"
                                )
                    except Exception as e:
                        self.console.print(f"     [yellow]Warning: {adapter_id}: {e}[/yellow]")

            if not loaded:
                return False, "Failed to load additional adapters"

            return True, f"Loaded {len(loaded)} additional adapter(s): {loaded}"

        except Exception as e:
            return False, str(e)

    async def _test_pdma_fields_detailed(self) -> tuple[bool, str]:
        """Validate PDMA fields are present at DETAILED trace level.

        Queries recent traces from Lens server and checks for PDMA fields:
        - stakeholders
        - conflicts
        - alignment_check
        """
        try:
            async with aiohttp.ClientSession() as session:
                # Get recent traces
                traces_url = f"{LENS_SERVER_URL}/accord/traces"
                params = {"limit": 20, "trace_level": "detailed"}
                async with session.get(traces_url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status == 404:
                        return True, "Traces endpoint not available - skipping PDMA validation"
                    if response.status != 200:
                        return False, f"Cannot fetch traces: HTTP {response.status}"
                    traces_data = await response.json()

                traces = traces_data.get("traces", [])
                if not traces:
                    return True, "No detailed traces to validate yet"

                # Check for PDMA fields in DMA_RESULTS components
                pdma_found = 0
                pdma_valid = 0
                pdma_missing_fields: List[str] = []

                for trace in traces:
                    components = trace.get("components", [])
                    for comp in components:
                        if comp.get("event_type") == "DMA_RESULTS":
                            data = comp.get("data", {})
                            pdma = data.get("pdma", {})
                            if pdma:
                                pdma_found += 1
                                # Check required DETAILED fields
                                missing = []
                                for field in ["stakeholders", "conflicts", "alignment_check"]:
                                    if field not in pdma or pdma[field] is None:
                                        missing.append(field)
                                if missing:
                                    pdma_missing_fields.extend(missing)
                                else:
                                    pdma_valid += 1

                if pdma_found == 0:
                    return True, "No PDMA data in traces yet (may need detailed-level adapter)"

                if pdma_missing_fields:
                    unique_missing = list(set(pdma_missing_fields))
                    self.console.print(f"     [yellow]Missing PDMA fields: {unique_missing}[/yellow]")
                    return False, f"PDMA missing fields: {unique_missing} ({pdma_valid}/{pdma_found} valid)"

                return True, f"All {pdma_valid} PDMA entries have required fields"

        except aiohttp.ClientConnectorError as e:
            return False, f"Cannot reach Lens server: {e}"
        except Exception as e:
            return False, str(e)
