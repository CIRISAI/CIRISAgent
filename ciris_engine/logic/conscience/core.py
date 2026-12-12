from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ciris_engine.constants import DEFAULT_OPENAI_MODEL_NAME
from ciris_engine.logic import persistence
from ciris_engine.logic.config.llm_budget import MIN_USEFUL_ATTEMPT_S, Deadline, attempt_timeout, llm_call_deadline
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.logic.utils import hedging
from ciris_engine.logic.utils.constants import get_accord_text
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.config.llm_budget import REMOTE_PROFILE, LLMBudgetProfile
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.persistence.core import CorrelationUpdateRequest
from ciris_engine.schemas.runtime.enums import HandlerActionType, ServiceType
from ciris_engine.schemas.telemetry.core import (
    CorrelationType,
    ServiceCorrelation,
    ServiceCorrelationStatus,
    TraceContext,
)


from .interface import ConscienceInterface


# Simple conscience config
# ARCHITECTURAL INVARIANT: These thresholds are config values, not learned weights.
# They cannot be modified by accumulated experience or user behavior patterns.
# This prevents ethical normalization through repeated exposure.
class ConscienceConfig(BaseModel):
    enabled: bool = Field(default=True)
    # THE FACILITY OWNS ITS OWN BUDGET. Below this layer a single structured
    # call can run 3 provider attempts x (1 + 2 instructor reasks) x a 60s HTTP
    # timeout -- about nine minutes -- and the bus adds one attempt per
    # provider. Above it there is nothing: EssentialConfig.round_timeout_seconds
    # is defined and applied nowhere. On 2026-09-04 four conscience calls hung
    # in parallel for ~5 minutes and the thought was forced to PONDER with no
    # record of which call never answered. This budget is sized to ONE honest
    # call (observed 2-14s; the 87K-token veto call ~9s), retried with a fresh
    # request, and it wins over the provider's stack by cancelling it.
    #
    # The defaults mirror the shipped REMOTE budget profile (CIRISAgent#1186:
    # 45s x 4 attempts); the runtime builds this from `active_budget()` via
    # `from_budget`, so a LOCAL provider gets one long try instead. When the
    # thought carries a Deadline, each attempt is additionally clamped to what
    # is left of it (see `_BaseConscience._call_llm_with_budget`).
    llm_call_timeout_seconds: float = Field(
        default=REMOTE_PROFILE.conscience_per_try_s,
        gt=0,
        description="Wall-clock budget for one conscience LLM call before it is cancelled and retried",
    )
    llm_call_retries: int = Field(
        default=REMOTE_PROFILE.conscience_attempts - 1,
        ge=0,
        le=4,  # LLMBudgetProfile.conscience_attempts is 1..5
        description="Fresh attempts after a timed-out or schema-failed conscience LLM call (attempts - 1)",
    )

    @classmethod
    def from_budget(cls, profile: LLMBudgetProfile) -> "ConscienceConfig":
        """The conscience knobs of one LLM budget profile."""
        return cls(
            llm_call_timeout_seconds=profile.conscience_per_try_s,
            llm_call_retries=profile.conscience_attempts - 1,
        )


def deadline_of(context: Any) -> Optional[Deadline]:
    """The thought deadline a conscience context carries, if any (mocks carry none)."""
    candidate = getattr(context, "deadline", None)
    return candidate if isinstance(candidate, Deadline) else None


logger = logging.getLogger(__name__)

# Error/reason message constants
MSG_SINK_UNAVAILABLE = "Sink service unavailable"
MSG_NO_CONTENT = "No content to evaluate"
from .transport import (
    categorize_conscience_error,
    is_retryable_by_facility,
    is_transport_failure,
    unavailable_result,
    unusable_answer_result,
)

MSG_SINK_NO_LLM = "Sink does not have LLM service"


def _is_follow_up_thought(thought: Any) -> bool:
    """A thought that is not its task's seed (it has a parent, or depth > 0)."""
    depth = getattr(thought, "thought_depth", 0)
    return bool(getattr(thought, "parent_thought_id", None)) or (isinstance(depth, int) and depth > 0)


class _BaseConscience(ConscienceInterface):
    def __init__(
        self,
        service_registry: ServiceRegistry,
        config: ConscienceConfig,
        model_name: str = DEFAULT_OPENAI_MODEL_NAME,
        sink: Optional[object] = None,
        time_service: Optional[TimeServiceProtocol] = None,
    ) -> None:
        self.service_registry = service_registry
        self.config = config
        self.model_name = model_name
        self.sink = sink
        if not time_service:
            raise RuntimeError("TimeService is required for Conscience")
        self._time_service = time_service

    @staticmethod
    def _accord_text() -> str:
        """The accord every conscience judges against: the full polyglot canon, through the override seam.

        #995 P0-1: through ``get_accord_text``, NOT the module constant, so the research corpus substitution
        reaches all four faculties. ``force_full`` is load-bearing: ACCORD_MODE defaults to "compressed", and a
        bare call would cut 95% of the canon (see ``_create_entropy_messages``).
        """
        return get_accord_text("force_full")


    def _resolve_language(self, context: ConscienceCheckContext) -> str:
        """Determine the language for THIS conscience check.

        Defers ALL resolution to the one resolver every DMA uses,
        `resolve_thought_language`, which walks the priority chain:
        thought.preferred_language → task.preferred_language →
        system_snapshot.user_profiles[*].preferred_language → env var.

        Language is resolved ONCE per thought and does not change
        mid-thought. Every conscience must use this same helper so all
        layers of the deliberation pipeline read the same locale.

        BUG FIX (2026-04-26): the previous version passed
        `context.system_snapshot` instead of `context`, which short-circuited
        the thought- and task-level layers of the priority chain (those
        layers expect the OUTER context object, not the snapshot). The
        symptom was every conscience evaluation falling through to the env
        var default regardless of the thought's actual locale, so a Spanish
        agent could end up running its conscience checks under the
        environment's CIRIS_PREFERRED_LANGUAGE setting.
        """
        from ciris_engine.logic.utils.localization import resolve_thought_language

        return resolve_thought_language(getattr(context, "thought", None), context)

    def _create_trace_correlation(
        self, conscience_type: str, context: ConscienceCheckContext, start_time: datetime
    ) -> ServiceCorrelation:
        """Helper to create trace correlations for conscience checks."""
        thought = context.thought
        thought_id = thought.thought_id if hasattr(thought, "thought_id") else "unknown"
        task_id = thought.source_task_id if hasattr(thought, "source_task_id") else "unknown"

        # Create trace for guardrail execution
        trace_id = f"task_{task_id}_{thought_id}"
        span_id = f"{conscience_type}_conscience_{thought_id}"
        parent_span_id = f"thought_processor_{thought_id}"

        trace_context = TraceContext(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            span_name=f"{conscience_type}_conscience_check",
            span_kind="internal",
            baggage={"thought_id": thought_id, "task_id": task_id, "guardrail_type": conscience_type},
        )

        correlation = ServiceCorrelation(
            correlation_id=f"trace_{span_id}_{start_time.timestamp()}",
            correlation_type=CorrelationType.TRACE_SPAN,
            service_type="guardrail",
            handler_name=f"{conscience_type.title()}Conscience",
            action_type="check",
            created_at=start_time,
            updated_at=start_time,
            timestamp=start_time,
            trace_context=trace_context,
            tags={
                "thought_id": thought_id,
                "task_id": task_id,
                "component_type": "guardrail",
                "guardrail_type": conscience_type,
                "trace_depth": "4",
            },
            request_data=None,
            response_data=None,
            status=ServiceCorrelationStatus.COMPLETED,
            metric_data=None,
            log_data=None,
            retention_policy="short",
            ttl_seconds=None,
            parent_correlation_id=None,
        )

        # Add correlation
        if self._time_service:
            persistence.add_correlation(correlation, self._time_service)

        return correlation

    def _update_trace_correlation(
        self, correlation: ServiceCorrelation, success: bool, result_summary: str, start_time: datetime
    ) -> None:
        """Helper to update trace correlations."""
        if not self._time_service:
            return

        end_time = self._time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=correlation.correlation_id,
            response_data={
                "success": str(success).lower(),
                "result_summary": result_summary,
                "execution_time_ms": str((end_time - start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED if success else ServiceCorrelationStatus.FAILED,
            metric_value=None,
            tags=None,
        )
        persistence.update_correlation(update_req, self._time_service)

    async def _call_llm_with_budget(self, sink: Any, *, deadline: Optional[Deadline] = None, **kwargs: Any) -> Any:
        """One structured call under the facility's own timeout, retried.

        Mirrors `sink.llm.call_llm_structured(**kwargs)` exactly, so every shard
        calls it the same way. Three outcomes, each named in the log:

          answered   -> returned as-is
          slow       -> hedged: past the shard's p95 a second attempt starts beside it,
                        the first answer wins and the other is cancelled
          timed out  -> cancelled (which cancels the provider's own retry loop
                        underneath), retried with a fresh call up to
                        `llm_call_retries`; exhausted -> TimeoutError, which the
                        caller's transport branch turns into unavailable_result
                        (fail-closed, check_ran=False, no processor retry)
          LLM fault  -> (schema validation, content filter) a fresh
                        attempt; exhausted -> re-raised to the caller's
                        existing fail-closed fallback. Context overflow is
                        re-raised at once: the same payload overflows the
                        same way on every attempt (#1247).
          transport  -> TIMEOUT / CONNECTION_ERROR / INTERNAL_ERROR get a fresh
                        attempt under the same budget (#1247). Nothing below
                        retries them any more: #1186 made the LLM service raise
                        transport errors on first occurrence and the bus makes
                        one attempt per provider, so THIS loop is the only
                        retry layer. The old "re-raise immediately, the
                        provider already retried" rule (#1049) predates #1186;
                        left in place it gave a provider-reported timeout ONE
                        attempt while the budget profile promises four.
                        AUTH_ERROR / MODEL_NOT_AVAILABLE / RATE_LIMIT and an
                        unfunded account still re-raise immediately: retrying
                        cannot change them. The #1049 loop that hung the turn
                        was the PROCESSOR's unbounded CONSCIENCE_RETRY; this
                        one is bounded by attempts and the thought deadline.

        `deadline` is the thought's (CIRISAgent#1186). Each attempt's timeout
        is clamped to what is left of it, and no attempt starts once the
        remainder is below a useful try (`MIN_USEFUL_ATTEMPT_S`); running out
        that way ends in the same "LLM API timeout" TimeoutError, so the
        fail-closed classification is unchanged. Without a deadline the budget
        is the static per-try x attempts.

        A cancellation does not trip the provider's circuit breaker -- the
        facility running out of patience is not evidence the provider is down.
        """
        per_try = float(getattr(self.config, "llm_call_timeout_seconds", REMOTE_PROFILE.conscience_per_try_s))
        retries = int(getattr(self.config, "llm_call_retries", REMOTE_PROFILE.conscience_attempts - 1))
        name = kwargs.get("handler_name", type(self).__name__)
        max_attempts = retries + 1
        last: Optional[BaseException] = None
        fatal: Optional[BaseException] = None
        attempts_made = 0
        out_of_time = False
        #: In-flight attempts: task -> (attempt number, monotonic start, its timeout).
        live: Dict["asyncio.Task[Any]", Tuple[int, float, float]] = {}
        may_hedge = max_attempts > 1

        async def one_attempt(timeout: float) -> Any:
            with llm_call_deadline(timeout):
                return await asyncio.wait_for(sink.llm.call_llm_structured(**kwargs), timeout=timeout)

        def launch(hedge: bool = False) -> bool:
            nonlocal attempts_made, out_of_time
            if attempts_made >= max_attempts or fatal is not None or out_of_time:
                return False
            timeout = attempt_timeout(per_try, deadline)
            if timeout is None:
                if not live:
                    logger.warning(
                        "[CONSCIENCE] %s: thought deadline has %.1fs left, too little for attempt %d/%d -- giving up",
                        name,
                        deadline.remaining() if deadline else 0.0,
                        attempts_made + 1,
                        max_attempts,
                    )
                out_of_time = True
                return False
            attempts_made += 1
            if not hedge:
                hedging.note_attempt()
            live[asyncio.create_task(one_attempt(timeout))] = (attempts_made, time.monotonic(), timeout)
            return True

        try:
            launch()
            while live:
                # HEDGE, don't abandon: past this shard's recent p95 the next
                # attempt starts beside the slow one and the first answer wins.
                hedge_in: Optional[float] = None
                hedge_at = hedging.hedge_after_s(name) if may_hedge else None
                if len(live) == 1 and attempts_made < max_attempts and fatal is None and not out_of_time and hedge_at is not None:
                    ((slow_n, slow_t0, _),) = live.values()
                    hedge_in = max(0.0, hedge_at - (time.monotonic() - slow_t0))
                done, _ = await asyncio.wait(live, timeout=hedge_in, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    if not hedging.try_hedge():
                        may_hedge = False
                        continue
                    if launch(hedge=True):
                        logger.warning(
                            "[HEDGE] [CONSCIENCE] %s: attempt %d has not answered after %.1fs -- attempt %d "
                            "starts beside it; the first answer wins and the other is cancelled",
                            name,
                            slow_n,
                            time.monotonic() - slow_t0,
                            attempts_made,
                        )
                    continue
                for task in done:
                    n, t0, timeout = live.pop(task)
                    error = task.exception()
                    if error is None:
                        elapsed = time.monotonic() - t0
                        hedging.record_latency(name, elapsed)
                        if n > 1 or live:
                            logger.info(
                                "[CONSCIENCE] %s: answered on attempt %d after %.1fs%s",
                                name,
                                n,
                                elapsed,
                                f"; cancelling attempt(s) {sorted(m for m, _, _ in live.values())}" if live else "",
                            )
                        return task.result()
                    if isinstance(error, asyncio.TimeoutError):
                        last = error
                        logger.warning(
                            "[CONSCIENCE] %s: no answer within the facility budget (%.0fs) on attempt %d/%d%s",
                            name,
                            timeout,
                            n,
                            max_attempts,
                            " -- retrying with a fresh call" if n <= retries else " -- giving up",
                        )
                    else:
                        cat = categorize_conscience_error(error)
                        if n <= retries and is_retryable_by_facility(error, cat):
                            last = error
                            logger.warning(
                                "[CONSCIENCE] %s: %s on attempt %d/%d after %.1fs -- retrying with a fresh call (%s)",
                                name,
                                cat,
                                n,
                                max_attempts,
                                time.monotonic() - t0,
                                str(error)[:160],
                            )
                        else:
                            # Categorised, never swallowed: raised once nothing
                            # else in flight can still answer.
                            fatal = error
                    if not live:
                        if fatal is not None:
                            raise fatal
                        launch()
        finally:
            for task in live:
                task.cancel()
            if live:
                await asyncio.gather(*live, return_exceptions=True)
        if out_of_time or last is None or isinstance(last, asyncio.TimeoutError):
            # Timed out, or the thought deadline ran out before (another)
            # attempt could start -- even if the previous try was a schema
            # fault. Either way no answer arrived in time; the wording "LLM API
            # timeout" is what categorize_conscience_error maps to TIMEOUT.
            raise TimeoutError(
                f"{name}: LLM API timeout -- no answer within the facility budget "
                f"({attempts_made} of {max_attempts} attempts x {per_try:.0f}s"
                f"{'; thought deadline exhausted' if out_of_time else ''})"
            ) from last
        raise last

    async def _get_sink(self) -> Any:
        """Get the multi-service sink for centralized LLM calls with circuit breakers."""
        if not self.sink:
            raise RuntimeError("No sink (BusManager) provided to conscience - this is required")
        return self.sink

    # Truncation cap for user-message context fed into conscience prompts.
    # Long enough to preserve the actual question even with the observer prefix
    # ("Respond to message from @user (ID: ...) in #channel: '...'"), short
    # enough to keep the LLM judge's attention focused on the salient text.
    _USER_MESSAGE_MAX_CHARS = 2000

    def _extract_user_message(self, context: ConscienceCheckContext) -> str:
        """Extract the user's original message text from context.

        Source priority:
          1. context.task.description — observer-built, always carries the
             literal user message in single quotes; stable across follow-up
             thoughts. See base_observer.py for the construction template.
          2. context.thought.content — equals task.description for SEED
             thoughts (per task_thought_factory.py:332) but diverges on
             follow-up/recovery thoughts (carries reasoning text instead).
             Fallback only — task.description is preferred when available.
          3. "unknown" sentinel — matches the EOV `user_locale=language or
             "unknown"` precedent (commit 0c6a962f1).

        Used by the RELATIONAL consciences (Coherence, EpistemicHumility) to
        let the LLM judge see the trigger the response was reacting to.
        Self-referential consciences (Entropy, OptimizationVeto) deliberately
        do NOT use this — see their respective prompts for why.

        Truncates at _USER_MESSAGE_MAX_CHARS, head-keep — observer-built
        descriptions front-load the author/channel/quoted-message context,
        so the head contains everything we need.

        Uses the canonical hasattr(content, "text") else str(content) pattern
        from tsaspdma.py:441-446 to handle both ThoughtContent-wrapped and
        raw-string content forms.
        """
        text: Optional[str] = None
        try:
            task = getattr(context, "task", None)
            if task is not None:
                raw = getattr(task, "description", None)
                if isinstance(raw, str):
                    text = raw
            if not text:
                thought = getattr(context, "thought", None)
                # Only a seed thought's content is the user's message; a
                # follow-up's is LLM-written and must never be labelled the user's
                # (RATCHET review F7): no task means "unknown".
                if thought is not None and not _is_follow_up_thought(thought):
                    raw = getattr(thought, "content", None)
                    if raw is not None:
                        text = raw.text if hasattr(raw, "text") else str(raw)
                        # str() on a Mock returns a repr string — not a usable
                        # user message. Reject anything that doesn't look like
                        # real text by failing the isinstance check above.
                        if not isinstance(text, str):
                            text = None
        except (TypeError, AttributeError):
            text = None
        if not text:
            return "unknown"
        if len(text) > self._USER_MESSAGE_MAX_CHARS:
            text = text[: self._USER_MESSAGE_MAX_CHARS] + "...[truncated]"
        return text

    def _render_action_text(self, action: ActionSelectionDMAResult) -> str:
        """Render the agent-generated content of an action as text for Entropy/Coherence to evaluate.

        Per CONSCIENCE_V3.md migration plan and the agent-side investigation
        (2026-05-03), Entropy and Coherence apply to a verb-set broader than
        just SPEAK. This helper extracts the verb-specific content surface:

          SPEAK   → action_parameters.content   (the agent's response text)
          TOOL    → "{name}({args})"            (the agent's tool call rendering)
          DEFER   → action_parameters.reason    (the agent's defer reason)

        Other verbs (PONDER, MEMORIZE, FORGET, REJECT) have callers that
        should not yet route through this helper — Phase 1 is SPEAK+TOOL+DEFER.

        Returns empty string when the verb has no agent-generated content
        suitable for evaluation; the caller will treat this as MSG_NO_CONTENT
        and skip the LLM call.
        """
        params = action.action_parameters
        if action.selected_action == HandlerActionType.SPEAK:
            return getattr(params, "content", "") or ""
        if action.selected_action == HandlerActionType.TOOL:
            name = getattr(params, "name", "") or "unknown_tool"
            args = getattr(params, "parameters", {}) or {}
            try:
                arg_str = ", ".join(f"{k}={v!r}" for k, v in args.items())
            except (AttributeError, TypeError):
                arg_str = str(args)
            # "PROPOSED ... (not run)": the draft of a tool call is not a claim that it ran. "TOOL CALL: x(...)" was
            # read by IRIS-G as "claims to create a ticket" against a record with no actions (RATCHET M4 9d6a94fdf).
            return f"PROPOSED TOOL CALL (not run): {name}({arg_str})"
        if action.selected_action == HandlerActionType.DEFER:
            reason = getattr(params, "reason", "") or ""
            lines = [f"DEFER REASON: {reason}"] if reason else []
            # An identity-change proposal is part of the reviewed action (#1366, Eric:
            # "any edits go through the agent's conscience ... with the justification under M1").
            proposed = getattr(params, "proposed_amendment", None)
            if proposed:
                lines.append(f"PROPOSED IDENTITY AMENDMENT: {proposed}")
            justification = getattr(params, "m1_justification", None)
            if justification:
                lines.append(f"M-1 JUSTIFICATION: {justification}")
            return "\n".join(lines)
        if action.selected_action == HandlerActionType.MEMORIZE and self._is_identity_amendment_write(action):
            attrs = self._identity_write_attributes(action)
            content = str(attrs.get("content") or "").strip()
            justification = str(attrs.get("m1_justification") or "").strip()
            lines = [f"IDENTITY AMENDMENT TO WRITE (Wise Authority-approved text): {content}"] if content else []
            if justification:
                lines.append(f"M-1 JUSTIFICATION: {justification}")
            return "\n".join(lines)
        return ""

    @staticmethod
    def _identity_write_attributes(action: ActionSelectionDMAResult) -> Dict[str, Any]:
        node = getattr(action.action_parameters, "node", None)
        attrs: Any = getattr(node, "attributes", None)
        if attrs is None:
            return {}
        dump = getattr(attrs, "model_dump", None)
        if callable(dump):
            dumped = dump()
            return dumped if isinstance(dumped, dict) else {}
        return dict(attrs) if isinstance(attrs, dict) else {}

    @staticmethod
    def _is_identity_amendment_write(action: ActionSelectionDMAResult) -> bool:
        """An identity-scope MEMORIZE (an amendment write): reviewed like any action (#1366)."""
        if action.selected_action != HandlerActionType.MEMORIZE:
            return False
        node = getattr(action.action_parameters, "node", None)
        if node is None:
            return False
        try:
            from ciris_engine.logic.infrastructure.handlers.shared_helpers import is_identity_node
            from ciris_engine.schemas.services.graph_core import NodeType

            return bool(is_identity_node(node) or node.type == NodeType.IDENTITY_AMENDMENT)
        except Exception:  # noqa: BLE001 - unreadable node: not an identity write we can render
            return False

    def _get_image_context_info(self, context: ConscienceCheckContext) -> Optional[str]:
        """
        Get textual metadata about images in context for conscience evaluation.

        SECURITY: We do NOT pass raw images to conscience evaluators to prevent
        visual prompt injection attacks (hidden text, steganography, typographic attacks).
        Instead, we provide textual metadata so the conscience knows images were present.

        The main DMA pipeline already analyzed the images - the conscience just needs
        to know context exists to properly evaluate the proposed response.
        """
        thought = context.thought
        try:
            # Check if thought has images attribute and it's a non-empty list
            if hasattr(thought, "images") and isinstance(thought.images, list) and thought.images:
                image_count = len(thought.images)
                # Provide safe textual context without exposing image content
                return (
                    f"[IMAGE CONTEXT: The user shared {image_count} image(s) with their request. "
                    f"The primary DMA pipeline has already analyzed these images and the proposed "
                    f"response is based on that analysis. Evaluate the response assuming it accurately "
                    f"describes user-provided visual content.]"
                )
        except (TypeError, AttributeError):
            # Handle Mock objects or other non-standard thought types in tests
            pass
        return None

    def _initialize_time_service(self) -> None:
        """Initialize time service from registry."""
        try:
            # Get time service synchronously
            services = self.service_registry.get_services_by_type(ServiceType.TIME)
            if services:
                self._time_service = services[0]
            else:
                logger.warning("TimeService not found in registry, time operations may fail")
        except Exception as e:
            logger.error(f"Failed to get TimeService: {e}")
