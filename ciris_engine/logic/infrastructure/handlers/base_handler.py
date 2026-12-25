"""
Base action handler - clean architecture with BusManager
"""

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

from ciris_engine.logic import persistence
from ciris_engine.logic.buses import BusManager
from ciris_engine.logic.secrets.service import SecretsService
from ciris_engine.logic.utils.channel_utils import extract_channel_id
from ciris_engine.logic.utils.shutdown_manager import request_global_shutdown
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.audit.core import AuditEventType
from ciris_engine.schemas.audit.hash_chain import AuditEntryResult
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.persistence.core import CorrelationUpdateRequest
from ciris_engine.schemas.runtime.contexts import DispatchContext
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.telemetry.core import (
    CorrelationType,
    ServiceCorrelation,
    ServiceCorrelationStatus,
    TraceContext,
)

T = TypeVar("T", bound=BaseModel)

logger = logging.getLogger(__name__)

# Maximum number of validation errors to show in error messages
MAX_VALIDATION_ERRORS_SHOWN = 3


#: An action's recorded result: enough for an id or a short answer, never a payload.
OUTCOME_MAX_CHARS = 400


def _outcome_from_followup(follow_up_content: str) -> Optional[str]:
    """The first paragraph of a handler's follow-up, without the marker, capped; None if empty."""
    text = (follow_up_content or "").strip()
    if text.startswith("CIRIS_FOLLOW_UP_THOUGHT:"):
        text = text[len("CIRIS_FOLLOW_UP_THOUGHT:") :].strip()
    first = text.split("\n\n", 1)[0].strip()
    if not first:
        return None
    return first if len(first) <= OUTCOME_MAX_CHARS else first[: OUTCOME_MAX_CHARS - 1] + "…"


class ActionHandlerDependencies:
    """Dependencies for action handlers - clean and simple."""

    def __init__(
        self,
        bus_manager: BusManager,
        time_service: TimeServiceProtocol,
        secrets_service: Optional[SecretsService] = None,
        shutdown_callback: Optional[Callable[[], None]] = None,
        task_scheduler_service: Optional[Any] = None,
    ) -> None:
        self.bus_manager = bus_manager
        self.time_service = time_service
        self.secrets_service = secrets_service
        self.shutdown_callback = shutdown_callback
        self.task_scheduler_service = task_scheduler_service
        self._shutdown_requested = False
        self._shutdown_task: Optional[asyncio.Task[Any]] = None

    def request_graceful_shutdown(self, reason: str = "Handler requested shutdown") -> None:
        """Request a graceful shutdown of the agent runtime."""
        if self._shutdown_requested:
            logger.debug("Shutdown already requested, ignoring duplicate request")
            return

        self._shutdown_requested = True
        logger.critical(f"GRACEFUL SHUTDOWN REQUESTED: {reason}")

        # Use the shutdown service if available
        if self.bus_manager and hasattr(self.bus_manager, "shutdown_service"):
            self._shutdown_task = asyncio.create_task(self.bus_manager.shutdown_service.request_shutdown(reason))
        else:
            # Fallback to global function if service not available
            request_global_shutdown(reason)

        if self.shutdown_callback:
            try:
                self.shutdown_callback()
                logger.info("Local shutdown callback executed successfully")
            except Exception as e:
                logger.error(f"Error executing shutdown callback: {e}")


class BaseActionHandler(ABC):
    """Abstract base class for all action handlers."""

    def __init__(self, dependencies: ActionHandlerDependencies) -> None:
        self.dependencies = dependencies
        self.logger = logging.getLogger(self.__class__.__name__)

        # Quick access to commonly used dependencies
        self.bus_manager = dependencies.bus_manager
        self.time_service = dependencies.time_service

        # Track current correlation for tracing
        self._current_correlation: Optional[ServiceCorrelation] = None
        self._trace_start_time: Optional[datetime] = None

    def _localized_followup(self, _handler_key: str, default: Optional[str] = None, **params: Any) -> str:
        """Build a localized agent-facing follow-up string.

        Wraps `get_string()` with the agent's preferred language so handler
        follow-up content is rendered in the user's language rather than
        hard-coded English. Always prefixed with the `CIRIS_FOLLOW_UP_THOUGHT:`
        marker that downstream processing depends on — that marker is a code
        sentinel and must not be translated.

        The first positional parameter is intentionally named with a leading
        underscore to avoid collisions with substitution kwargs (e.g., handlers
        passing `key=node.id` for FORGET payloads).

        Args:
            _handler_key: Sub-key under the `handlers.*` namespace (e.g., "speak_followup_success").
            default: Fallback text if no localization entry exists.
            **params: Substitution values (use `{name}` placeholders in the localized string).
        """
        from ciris_engine.logic.utils.localization import get_preferred_language, get_string

        lang = get_preferred_language()
        # Fetch the raw template (no interpolation here — get_string's own
        # `key` parameter would collide with substitution kwargs that handlers
        # pass through, e.g. FORGET passing `key=node.id`).
        body = get_string(lang_code=lang, key=f"handlers.{_handler_key}", default=default)
        # Apply substitutions ourselves so any kwarg name is safe.
        for name, value in params.items():
            body = body.replace("{" + name + "}", str(value))
        if body.startswith("CIRIS_FOLLOW_UP_THOUGHT:"):
            return body
        return f"CIRIS_FOLLOW_UP_THOUGHT: {body}"

    @staticmethod
    def _action_record(thought: Thought) -> str:
        """The factual record of the actions run in the thought's task (action_record.py)."""
        from ciris_engine.logic.infrastructure.handlers.action_record import action_record_for_task
        from ciris_engine.logic.utils.localization import get_preferred_language

        thought_lang = getattr(thought, "preferred_language", None)
        lang = thought_lang if isinstance(thought_lang, str) and thought_lang else get_preferred_language()
        task_id = getattr(thought, "source_task_id", None)
        occurrence_id = getattr(thought, "agent_occurrence_id", "default")
        return action_record_for_task(
            task_id if isinstance(task_id, str) else None,
            occurrence_id if isinstance(occurrence_id, str) else "default",
            lang,
        )

    def complete_thought_and_create_followup(
        self,
        thought: Thought,
        follow_up_content: str = "",
        thought_type: Optional[Any] = None,
        action_result: Optional[Any] = None,
        status: Optional["ThoughtStatus"] = None,
        outcome: Optional[str] = None,
        failure_class: Optional[str] = None,
        tool_result: Optional[str] = None,
    ) -> Optional[str]:
        """
        Centralized method to complete a thought and create a follow-up.

        Args:
            thought: The thought to complete
            follow_up_content: Content for the follow-up thought
            thought_type: Type of follow-up thought (defaults to FOLLOW_UP)
            action_result: The action result to store with the thought
            status: The final status (defaults to COMPLETED, can be FAILED)
            outcome: What the action produced, stored with the thought so every later
                follow-up's action record names it. Defaults to the first paragraph
                of ``follow_up_content``: every handler's statement of what happened. "" records none.

        Returns:
            The follow-up thought ID if created, None otherwise
        """
        from ciris_engine.logic.infrastructure.handlers.helpers import create_follow_up_thought
        from ciris_engine.schemas.runtime.enums import ThoughtStatus, ThoughtType

        # Mark the current thought with the specified status (default to COMPLETED)
        final_status = status or ThoughtStatus.COMPLETED
        # Every action's result reaches the next round's record (Eric, 2026-11-13):
        # the handler's own summary when it gives one, else its follow-up text's
        # first paragraph, which is its statement of what happened.
        # "" records none: the handler says its entry needs no outcome text.
        outcome = _outcome_from_followup(follow_up_content) if outcome is None else outcome
        status_kwargs: Dict[str, Any] = {"outcome": outcome} if outcome else {}
        if failure_class:
            # Why it failed, as a closed engine value: the action record shows it to the consciences (#1398).
            status_kwargs["failure_class"] = failure_class
        from ciris_engine.logic.infrastructure.handlers import action_chain

        if tool_result:
            # What the TOOL call returned, bounded: IRIS-F checks a reply's account of the action against it.
            status_kwargs["tool_result"] = tool_result
        tickets = action_chain.ticket_ids(thought.thought_id)
        if tickets:
            # The ids of tickets the tool filed (the handler's effect refs), so the record shows them and a true
            # "filed PROP-039D" is checkable (RATCHET M4 rerun on 28d0f9015: ~11 false G-claims vetoes).
            status_kwargs["ticket_ids"] = tickets
        success = persistence.update_thought_status(
            thought_id=thought.thought_id,
            status=final_status,
            occurrence_id=thought.agent_occurrence_id,
            final_action=action_result,
            **status_kwargs,
        )

        if not success:
            self.logger.error(f"Failed to mark thought {thought.thought_id} as COMPLETED")
            # Still try to create follow-up

        # Create follow-up thought if content provided
        if follow_up_content:
            # Add guidance about next action unless already present
            needs_guidance = "TASK_COMPLETE" not in follow_up_content and "next action" not in follow_up_content.lower()
            # What actually ran in this task, and whether a reply has gone out:
            # "stored" must not read as "applied" (#1320). Read after this
            # thought's own status is written, so its action is on the record.
            record = self._action_record(thought)
            if record:
                follow_up_content += "\n\n" + record
            if needs_guidance:
                # Check thought depth to provide appropriate guidance
                current_depth = getattr(thought, "thought_depth", 0)
                if current_depth >= 5:
                    follow_up_content += "\n\nIMPORTANT: Consider if your task is now complete. The next action is most likely TASK_COMPLETE unless further action is truly required. You have limited actions remaining in this task chain."
                elif current_depth >= 3:
                    follow_up_content += "\n\nNote: After completing this action, consider if the task is done. TASK_COMPLETE may be the appropriate next action."

            follow_up = create_follow_up_thought(
                parent=thought,
                time_service=self.time_service,
                content=follow_up_content,
                thought_type=thought_type or ThoughtType.FOLLOW_UP,
            )

            try:
                persistence.add_thought(follow_up)
                self.logger.info(
                    f"Created follow-up thought {follow_up.thought_id} for completed thought {thought.thought_id}"
                )
                return follow_up.thought_id
            except Exception as e:
                self.logger.error(f"Failed to create follow-up thought: {e}")
                return None

        return None

    @abstractmethod
    async def handle(
        self, result: ActionSelectionDMAResult, thought: Thought, dispatch_context: DispatchContext
    ) -> Optional[str]:
        """
        Handle the action and return follow-up thought ID if created.

        Args:
            result: The action selection result from DMA
            thought: The thought being processed
            dispatch_context: Context for the dispatch

        Returns:
            Optional thought ID of any follow-up thought created
        """

    async def _audit_log(
        self, action_type: HandlerActionType, dispatch_context: DispatchContext, outcome: str = "success"
    ) -> "AuditEntryResult":
        """Log an audit event through the audit service.

        Returns:
            AuditEntryResult with entry_id and hash chain data (if hash chain enabled)
        """
        from ciris_engine.schemas.audit.hash_chain import AuditEntryResult

        # Debug logging
        self.logger.debug(f"[AUDIT DEBUG] _audit_log called for {action_type.value} with outcome={outcome}")
        self.logger.debug(f"[AUDIT DEBUG] bus_manager has audit_service: {hasattr(self.bus_manager, 'audit_service')}")
        if hasattr(self.bus_manager, "audit_service"):
            self.logger.debug(f"[AUDIT DEBUG] audit_service is: {self.bus_manager.audit_service}")

        # FAIL FAST AND LOUD if audit service is missing
        if not hasattr(self.bus_manager, "audit_service"):
            raise RuntimeError("CRITICAL: BusManager missing audit_service attribute!")

        if not self.bus_manager.audit_service:
            raise RuntimeError("CRITICAL: BusManager.audit_service is None! Audit service must ALWAYS be available!")

        # Convert to proper audit event type
        audit_event_type = AuditEventType(f"handler_action_{action_type.value}")
        self.logger.debug(f"[AUDIT DEBUG] Creating audit event type: {audit_event_type}")

        # Use the audit service directly (it's not a bussed service) and capture result
        self.logger.debug(f"[AUDIT DEBUG] Calling audit_service.log_event with handler={self.__class__.__name__}")
        audit_result = await self.bus_manager.audit_service.log_event(
            event_type=str(audit_event_type),
            event_data={
                "handler_name": self.__class__.__name__,
                "thought_id": dispatch_context.thought_id,
                "task_id": dispatch_context.task_id,
                "action": action_type.value,
                "outcome": outcome,
                "wa_authorized": dispatch_context.wa_authorized,
            },
        )
        self.logger.debug(f"[AUDIT DEBUG] Successfully logged audit event with entry_id={audit_result.entry_id}")
        return audit_result  # type: ignore[no-any-return]

    async def _handle_error(
        self, action_type: HandlerActionType, dispatch_context: DispatchContext, thought_id: str, error: Exception
    ) -> None:
        """Handle and log errors consistently."""
        self.logger.error(
            f"Error in {self.__class__.__name__} for {action_type.value} on thought {thought_id}: {error}",
            exc_info=True,
        )

        # Track error metric
        if self.bus_manager and hasattr(self.bus_manager, "memory_bus"):
            try:
                await self.bus_manager.memory_bus.memorize_metric(
                    metric_name="error.occurred",
                    value=1.0,
                    tags={
                        "handler": self.__class__.__name__,
                        "action_type": action_type.value,
                        "error_type": type(error).__name__,
                        "thought_id": thought_id,
                    },
                    timestamp=self.time_service.now() if self.time_service else datetime.now(),
                )
            except Exception as metric_error:
                self.logger.debug(f"Failed to track error metric: {metric_error}")

        # NOTE: Audit logging removed - action_dispatcher handles centralized audit logging

    def _format_validation_errors(self, e: ValidationError, param_class: Type[T]) -> str:
        """Format validation errors into a readable summary."""
        error_msgs = []
        for error in e.errors():
            field = ".".join(str(x) for x in error["loc"])
            msg = error["msg"]
            error_msgs.append(f"{field}: {msg}")

        error_summary = "; ".join(error_msgs[:MAX_VALIDATION_ERRORS_SHOWN])
        if len(e.errors()) > MAX_VALIDATION_ERRORS_SHOWN:
            error_summary += f" (and {len(e.errors()) - MAX_VALIDATION_ERRORS_SHOWN} more)"

        return f"Invalid parameters for {param_class.__name__}: {error_summary}"

    def _validate_and_convert_params(self, params: Any, param_class: Type[T]) -> T:
        """Validate and convert parameters to the expected type."""
        # Already the right type
        if isinstance(params, param_class):
            return params

        # Convert dict to param_class
        if isinstance(params, dict):
            try:
                return param_class.model_validate(params)
            except ValidationError as e:
                raise ValueError(self._format_validation_errors(e, param_class))

        # Convert BaseModel to param_class via dict
        if hasattr(params, "model_dump"):
            try:
                return param_class.model_validate(params.model_dump())
            except ValidationError as e:
                raise ValueError(self._format_validation_errors(e, param_class))

        raise TypeError(f"Expected {param_class.__name__} or dict, got {type(params).__name__}")

    @property
    def _filled_in(self) -> Dict[str, Dict[str, str]]:
        """thought id -> the key values filled in for its tool call, each with its reference, until the call is done."""
        store: Dict[str, Dict[str, str]] = self.__dict__.setdefault("_filled_in_store", {})
        return store

    @staticmethod
    def _person_of(thought: Thought) -> Optional[str]:
        """Whom this thought answers, as the adapter verified them. Never from what somebody wrote.

        In a room somebody else may write while a task is running, and the thought then answers them: the keys of the
        one who began it aren't theirs.
        """
        sender = getattr(getattr(thought, "context", None), "verified_sender", None)
        if sender is None and thought.source_task_id:
            task = persistence.get_task_by_id_any_occurrence(thought.source_task_id)
            sender = getattr(getattr(task, "context", None), "verified_sender", None)
        user_id = getattr(sender, "user_id", None)
        return user_id if isinstance(user_id, str) and user_id else None

    async def _decapsulate_secrets_in_params(
        self, result: ActionSelectionDMAResult, action_name: str, thought_id: str, person: Optional[str] = None
    ) -> ActionSelectionDMAResult:
        """Fill in the keys the action's parameters refer to, as far as this action and this person may have them."""
        if not self.dependencies.secrets_service:
            return result

        try:
            # Decapsulate secrets in action parameters
            if result.action_parameters:
                # Convert parameters to dict if needed
                if hasattr(result.action_parameters, "model_dump"):
                    params_dict = result.action_parameters.model_dump()
                else:
                    params_dict = dict(result.action_parameters)

                decapsulated_params, used = await self.dependencies.secrets_service.fill_in(
                    action_name, params_dict, person
                )
                if not used:
                    return result
                self._filled_in[thought_id] = used

                # Recreate the proper parameter object from the decapsulated dict
                param_class = type(result.action_parameters)
                reconstructed_params = param_class(**decapsulated_params)

                # Create a new result with decapsulated parameters
                return ActionSelectionDMAResult(
                    selected_action=result.selected_action,
                    action_parameters=reconstructed_params,
                    rationale=result.rationale,
                    # Optional fields
                    raw_llm_response=result.raw_llm_response,
                    reasoning=result.reasoning,
                    evaluation_time_ms=result.evaluation_time_ms,
                    resource_usage=result.resource_usage,
                )
            return result
        except Exception as e:
            self.logger.error(f"Error decapsulating secrets: {e}")
            return result

    def _get_channel_id(self, thought: Thought, dispatch_context: DispatchContext) -> Optional[str]:
        """Extract channel ID from dispatch context or thought context."""
        # Try sources in priority order
        return (
            extract_channel_id(dispatch_context.channel_context)
            or self._get_channel_from_thought(thought)
            or self._get_channel_from_thought_context(thought)
            or self._get_channel_from_task(thought)
        )

    def _get_channel_from_thought(self, thought: Thought) -> Optional[str]:
        """Extract channel ID directly from thought."""
        if hasattr(thought, "channel_id") and thought.channel_id:
            self.logger.debug(f"Found channel_id in thought.channel_id: {thought.channel_id}")
            return thought.channel_id
        return None

    def _get_channel_from_thought_context(self, thought: Thought) -> Optional[str]:
        """Extract channel ID from thought context."""
        if not hasattr(thought, "context") or not thought.context:
            return None

        # Try thought.context.channel_id
        if hasattr(thought.context, "channel_id") and thought.context.channel_id:
            self.logger.debug(f"Found channel_id in thought.context.channel_id: {thought.context.channel_id}")
            return thought.context.channel_id

        # Try initial_task_context
        if hasattr(thought.context, "initial_task_context"):
            itc = thought.context.initial_task_context
            if itc and hasattr(itc, "channel_context"):
                channel_id = extract_channel_id(itc.channel_context)
                if channel_id:
                    return channel_id

        # Try system_snapshot
        if hasattr(thought.context, "system_snapshot"):
            ss = thought.context.system_snapshot
            if ss and hasattr(ss, "channel_context"):
                return extract_channel_id(ss.channel_context)

        return None

    def _get_channel_from_task(self, thought: Thought) -> Optional[str]:
        """Extract channel ID from the source task."""
        if not thought.source_task_id:
            return None

        task = persistence.get_task_by_id(thought.source_task_id)
        if not task:
            return None

        if task.channel_id:
            self.logger.debug(f"Found channel_id in task.channel_id: {task.channel_id}")
            return task.channel_id

        if task.context and task.context.channel_id:
            self.logger.debug(f"Found channel_id in task.context.channel_id: {task.context.channel_id}")
            return task.context.channel_id

        return None

    def _create_trace_correlation(self, dispatch_context: DispatchContext, action_type: HandlerActionType) -> None:
        """Create a trace correlation for handler execution."""
        self._trace_start_time = self.time_service.now()

        # Create trace for handler execution
        trace_id = f"task_{dispatch_context.task_id or 'unknown'}_{dispatch_context.thought_id or 'unknown'}"
        span_id = f"{self.__class__.__name__.lower()}_{dispatch_context.thought_id or 'unknown'}"
        parent_span_id = f"thought_processor_{dispatch_context.thought_id or 'unknown'}"

        trace_context = TraceContext(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            span_name=f"{self.__class__.__name__}_handle",
            span_kind="internal",
            baggage={
                "thought_id": dispatch_context.thought_id or "",
                "task_id": dispatch_context.task_id or "",
                "handler_type": self.__class__.__name__,
                "action_type": action_type.value,
            },
        )

        self._current_correlation = ServiceCorrelation(
            correlation_id=f"trace_{span_id}_{self.time_service.now().timestamp()}",
            correlation_type=CorrelationType.TRACE_SPAN,
            service_type="handler",
            handler_name=self.__class__.__name__,
            action_type=action_type.value,
            created_at=self._trace_start_time,
            updated_at=self._trace_start_time,
            timestamp=self._trace_start_time,
            trace_context=trace_context,
            tags={
                "thought_id": dispatch_context.thought_id or "",
                "task_id": dispatch_context.task_id or "",
                "component_type": "handler",
                "handler_type": self.__class__.__name__,
                "trace_depth": "5",
            },
        )

        # Add correlation
        persistence.add_correlation(self._current_correlation, self.time_service)

    def _update_trace_correlation(self, success: bool, result_summary: str) -> None:
        """Update the trace correlation with results."""
        if not self._current_correlation or not self._trace_start_time:
            return

        end_time = self.time_service.now()
        update_req = CorrelationUpdateRequest(
            correlation_id=self._current_correlation.correlation_id,
            response_data={
                "success": str(success).lower(),
                "result_summary": result_summary,
                "execution_time_ms": str((end_time - self._trace_start_time).total_seconds() * 1000),
                "response_timestamp": end_time.isoformat(),
            },
            status=ServiceCorrelationStatus.COMPLETED if success else ServiceCorrelationStatus.FAILED,
        )
        persistence.update_correlation(update_req, self.time_service)

    async def _send_notification(self, channel_id: str, content: str) -> bool:
        """Send a notification using the communication bus."""
        if not channel_id or not content:
            self.logger.error("Missing channel_id or content")
            return False

        try:
            # Use synchronous send to get immediate feedback on failures
            return await self.bus_manager.communication.send_message_sync(
                channel_id=channel_id, content=content, handler_name=self.__class__.__name__
            )
        except Exception as e:
            self.logger.error(f"Failed to send notification: {e}", exc_info=True)
            return False
