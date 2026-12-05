import datetime
import inspect
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from ciris_engine.logic import persistence
from ciris_engine.logic.infrastructure.authorization.reasoning_scope import reasoning_scope
from ciris_engine.logic.processors.core.step_decorators import step_point, streaming_step
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.utils import emergency_stop
from ciris_engine.logic.utils.halt_latch import agent_act_scope, exempt_act_for, exempt_act_scope, read_halt_latch
from ciris_engine.logic.utils.node_ownership import node_owned
from ciris_engine.logic.utils.round_timing import RoundPhase, timed_phase
from ciris_engine.protocols.services.graph.telemetry import TelemetryServiceProtocol
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.accord_halt import ACCORD_HALT_REFUSAL, AccordHaltState
from ciris_engine.schemas.runtime.agent_conditions import AgentConditionKind
from ciris_engine.schemas.runtime.audit import AuditActionContext
from ciris_engine.schemas.runtime.contexts import DispatchContext
from ciris_engine.schemas.runtime.enums import HandlerActionType, TaskStatus, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.runtime.node_ownership import NODE_UNCLAIMED_ERROR, NodeOwnership
from ciris_engine.schemas.services.runtime_control import ActionResponse, RequesterFacts, StepPoint
from ciris_engine.schemas.types import JSONDict

from . import BaseActionHandler, requester
from .shared_helpers import extract_audit_parameters

logger = logging.getLogger(__name__)

#: The refusal an act gets while the owner's emergency stop stands: the condition's own id.
OWNER_STOP_REFUSAL = AgentConditionKind.STOPPED_BY_OWNER.value


class ActionDispatcher:
    def __init__(
        self,
        handlers: Dict[HandlerActionType, BaseActionHandler],
        telemetry_service: Optional[TelemetryServiceProtocol] = None,
        time_service: Any = None,
        audit_service: Any = None,
        bus_manager: Any = None,
    ) -> None:
        """Initialize the ActionDispatcher with handler mappings and services."""
        self.handlers: Dict[HandlerActionType, BaseActionHandler] = handlers
        self.action_filter: Optional[Callable[[ActionSelectionDMAResult, JSONDict], Awaitable[bool] | bool]] = None
        self.telemetry_service = telemetry_service
        self._time_service = time_service or self._create_simple_time_service()
        self.audit_service = audit_service
        # Retain bus_manager so _ensure_audit_service can late-bind. AuditService
        # finishes starting ~1.5s after this dispatcher is constructed; the value
        # captured here would otherwise stay None forever (see
        # service_initializer.py:1571, which updates BusManager.audit_service
        # after GraphAuditService starts).
        self._bus_manager = bus_manager

        for action_type, handler_instance in self.handlers.items():
            logger.info(
                f"ActionDispatcher: Registered handler for {action_type.value}: {handler_instance.__class__.__name__}"
            )

    @staticmethod
    def _create_simple_time_service() -> Any:
        """Create a simple fallback time service."""

        class SimpleTimeService:
            def now(self) -> datetime.datetime:
                return datetime.datetime.now()

        return SimpleTimeService()

    def get_handler(self, action_type: HandlerActionType) -> Optional[BaseActionHandler]:
        """Get a handler by action type."""
        return self.handlers.get(action_type)

    @streaming_step(StepPoint.PERFORM_ACTION)
    @step_point(StepPoint.PERFORM_ACTION)
    async def _perform_action_step(self, thought_item: ProcessingQueueItem, result: Any, context: JSONDict) -> Any:
        """Step 9: Dispatch action to handler - streaming decorator for visibility."""
        return result

    @streaming_step(StepPoint.ACTION_COMPLETE)
    @step_point(StepPoint.ACTION_COMPLETE)
    async def _action_complete_step(
        self, thought_item: ProcessingQueueItem, dispatch_result: Any, **kwargs: Any
    ) -> Any:
        """Step 10: Action execution completed - streaming decorator for visibility."""
        # Every response the dispatcher reports (ran, refused, failed) carries this dispatch's requester facts.
        facts = requester.current()
        if facts is not None and isinstance(dispatch_result, ActionResponse):
            dispatch_result.requester = facts
        if isinstance(dispatch_result, ActionResponse):
            dispatch_result.task_status_after, dispatch_result.task_thought_ids = self._task_after(thought_item)
        return dispatch_result

    #: The statuses a handler leaves a task in when its thought ended the task (RATCHET crc-v1e section 8.2).
    ENDED_TASK_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.REJECTED, TaskStatus.DEFERRED})

    @classmethod
    def _task_after(cls, thought_item: Any) -> Tuple[Optional[str], Optional[List[str]]]:
        """(the task's status now the handler has returned, the task's thought ids when that status ended it).

        The trace of an ending thought carries one digest over every thought of its task; the trace builder emits
        it only when it holds all of the ids read here. Unreadable is (None, None): a trace fact never stops an
        action, and an unknown task is not sealed as a whole.
        """
        task_id = getattr(thought_item, "source_task_id", None)
        if not isinstance(task_id, str) or not task_id:
            return None, None
        try:
            task = persistence.get_task_by_id_any_occurrence(task_id)
            if task is None:
                return None, None
            if task.status not in cls.ENDED_TASK_STATUSES:
                return task.status.value, None
            return task.status.value, persistence.get_thought_ids_of_task(task_id)
        except Exception as e:  # noqa: BLE001 - a trace fact never stops an action
            logger.warning(f"Could not read task {task_id} after its action: {e}")
            return None, None


    async def dispatch(
        self,
        action_selection_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
    ) -> ActionResponse:
        """Dispatch the selected action to its registered handler.

        Handler execution is reasoning-loop execution: the action being
        dispatched is the one the model selected. The whole body runs inside a
        reasoning scope so the task-envelope issuer refuses to mint from here
        (CIRISAgent#938). Narrowing an existing envelope stays permitted.
        """
        with reasoning_scope(
            task_id=dispatch_context.task_id,
            thought_id=thought.thought_id,
            phase="action_dispatch",
        ):
            token = requester.set_current(
                await self._requester_facts(action_selection_result, thought, dispatch_context)
            )
            try:
                return await self._dispatch_inner(action_selection_result, thought, dispatch_context)
            finally:
                requester.reset_current(token)

    @staticmethod
    async def _requester_facts(
        action_selection_result: Any, thought: Thought, dispatch_context: DispatchContext
    ) -> Optional[RequesterFacts]:
        """Who asked for this task and whether the consciences released the action; None if it could not be read."""
        try:
            task = persistence.get_task_by_id(dispatch_context.task_id, thought.agent_occurrence_id)
            return await requester.read_requester_facts(action_selection_result, thought, task)
        except Exception as e:  # noqa: BLE001 - a trace fact never stops an action
            logger.warning(f"Could not read the requester facts for thought {thought.thought_id}: {e}")
            return None

    async def _dispatch_inner(
        self,
        action_selection_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
    ) -> ActionResponse:
        """Dispatch body. Always runs inside a reasoning scope — see dispatch()."""
        # Extract action type and final action result
        final_action_result, action_type = self._extract_action_info(action_selection_result)

        # Apply action filter if configured
        await self._apply_action_filter(action_selection_result, dispatch_context, action_type, thought)

        # Get and validate handler
        handler = self._get_validated_handler(action_type)

        logger.info(
            f"Dispatching action {action_type.value} for thought {thought.thought_id} to handler {handler.__class__.__name__}"
        )

        # Wait for service registry readiness
        registry_failure = await self._check_registry_readiness(
            handler, dispatch_context, action_type, thought, final_action_result
        )
        if registry_failure:
            return registry_failure

        # Create processing queue item and signal action start
        thought_item = ProcessingQueueItem.from_thought(thought)
        await self._perform_action_step(
            thought_item,
            action_selection_result,
            dispatch_context.model_dump() if hasattr(dispatch_context, "model_dump") else {},
        )

        # CC 4.2.1.1 ACT GATE — the authoritative check. Read the latch for THIS
        # act, as late as possible: after the registry wait, immediately before
        # the handler. The round holds are extra; this is the gate. Never cached.
        halt = await read_halt_latch(fresh=True)
        if halt.halted and exempt_act_for(action_type) is None:
            return await self._refuse_under_accord_halt(
                halt,
                handler,
                final_action_result,
                thought,
                dispatch_context,
                action_type,
                thought_item,
                action_selection_result,
            )

        # THE OWNER'S EMERGENCY STOP: nothing acts or speaks while its record
        # stands, a thought already in flight included. Read for THIS act. After
        # the halt, so a halted agent answers with its halt. No act is exempt:
        # the stop is the owner's own word, and a deferral is still an act.
        if emergency_stop.stop_standing():
            return await self._refuse_act(
                refusal=OWNER_STOP_REFUSAL,
                refused_token=OWNER_STOP_REFUSAL,
                gate="Owner's emergency stop",
                reading=OWNER_STOP_REFUSAL,
                extra={"agent_condition": OWNER_STOP_REFUSAL},
                metric="owner_stop_refused_acts_total",
                handler=handler,
                final_action_result=final_action_result,
                thought=thought,
                dispatch_context=dispatch_context,
                action_type=action_type,
                thought_item=thought_item,
                action_selection_result=action_selection_result,
            )

        # EVERY NODE IS ALWAYS CLAIMED: no act on an unowned node, read fresh for
        # THIS act. After the halt, so a halted agent answers with its halt. No
        # act is exempt here: an unowned node has no named human to defer to.
        ownership = await node_owned(fresh=True)
        if ownership.unclaimed:
            return await self._refuse_on_unowned_node(
                ownership,
                handler,
                final_action_result,
                thought,
                dispatch_context,
                action_type,
                thought_item,
                action_selection_result,
            )

        start_time = self._time_service.now()

        with exempt_act_scope(halt if halt.halted else None):
            try:
                return await self._execute_handler(
                    handler,
                    final_action_result,
                    thought,
                    dispatch_context,
                    action_type,
                    thought_item,
                    start_time,
                    action_selection_result,
                )
            except Exception as e:
                return await self._handle_execution_error(
                    e,
                    handler,
                    final_action_result,
                    thought,
                    dispatch_context,
                    action_type,
                    thought_item,
                    start_time,
                    action_selection_result,
                )

    def _extract_action_info(
        self, action_selection_result: ActionSelectionDMAResult
    ) -> Tuple[ActionSelectionDMAResult, HandlerActionType]:
        """Extract final action result and action type from result."""
        if hasattr(action_selection_result, "final_action"):
            final_action_result = action_selection_result.final_action
            action_type = final_action_result.selected_action
        else:
            final_action_result = action_selection_result
            action_type = action_selection_result.selected_action
        return final_action_result, action_type

    async def _apply_action_filter(
        self,
        result: ActionSelectionDMAResult,
        context: DispatchContext,
        action_type: HandlerActionType,
        thought: Thought,
    ) -> None:
        """Apply action filter if configured."""
        if not self.action_filter:
            return

        try:
            context_dict = context.model_dump() if hasattr(context, "model_dump") else vars(context)
            should_skip = self.action_filter(result, context_dict)
            if inspect.iscoroutine(should_skip):
                should_skip = await should_skip
            if should_skip:
                raise RuntimeError(
                    f"Action {action_type.value} for thought {thought.thought_id} was filtered. "
                    f"This should not happen - action_filter configuration error."
                )
        except Exception as filter_ex:
            logger.error(f"Action filter error for action {action_type.value}: {filter_ex}")

    def _get_validated_handler(self, action_type: HandlerActionType) -> BaseActionHandler:
        """Get handler and validate it exists."""
        handler = self.handlers.get(action_type)
        if not handler:
            raise RuntimeError(
                f"No handler registered for action type: {action_type.value}. "
                f"This is a critical configuration error - all 10 HandlerActionType values MUST have handlers. "
                f"Registered handlers: {list(self.handlers.keys())}"
            )
        return handler

    async def _check_registry_readiness(
        self,
        handler: BaseActionHandler,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought: Thought,
        final_action_result: ActionSelectionDMAResult,
    ) -> Optional[ActionResponse]:
        """Check service registry readiness. Returns failure response if not ready."""
        dependencies = getattr(handler, "dependencies", None)
        if not dependencies or not hasattr(dependencies, "wait_registry_ready"):
            return None

        ready = await dependencies.wait_registry_ready(timeout=getattr(dispatch_context, "registry_timeout", 30.0))
        if ready:
            return None

        # Registry not ready - create failure response
        self._ensure_audit_service(action_type, "registry timeout")

        timeout_params = extract_audit_parameters(action_type, final_action_result.action_parameters)
        timeout_params["error"] = "Service registry not ready"
        timeout_params["timeout"] = str(getattr(dispatch_context, "registry_timeout", 30.0))

        audit_context = AuditActionContext(
            thought_id=thought.thought_id,
            task_id=getattr(dispatch_context, "task_id", "unknown"),
            handler_name=handler.__class__.__name__,
            parameters=timeout_params,
        )
        audit_result = await self.audit_service.log_action(
            action_type=action_type, context=audit_context, outcome="error:RegistryNotReady"
        )
        logger.error(
            f"Service registry not ready for handler {handler.__class__.__name__}; action aborted. "
            f"Created audit entry {audit_result.entry_id}"
        )

        return ActionResponse(
            success=False,
            handler=handler.__class__.__name__,
            action_type=action_type.value,
            follow_up_thought_id=None,
            execution_time_ms=0.0,
            audit_data=audit_result,
        )

    async def _refuse_under_accord_halt(
        self,
        halt: AccordHaltState,
        handler: BaseActionHandler,
        final_action_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought_item: ProcessingQueueItem,
        action_selection_result: Any,
    ) -> ActionResponse:
        """Refuse one act under a standing constitutional halt (CC 4.2.1.1).

        The refusal is RECORDED, never silent: a signed audit row, then a
        terminal ACTION_RESULT through the normal trace pipeline carrying the
        halt's invocation_id, so CC 1.13.6 totality holds — the trace ends on an
        act that did not happen and says why.

        The thought is NOT failed. It goes back to PENDING: nothing ran, so there
        is nothing to duplicate, and on resume it re-deliberates from the saved
        task and thought rather than replaying the action selected here.
        PENDING also survives a restart under the latch, where the startup
        reclaim would fail a PROCESSING row as a dead process's leftover.
        """
        return await self._refuse_act(
            refusal=halt.refusal_reason(),
            refused_token=ACCORD_HALT_REFUSAL,
            gate="Accord halt",
            reading=halt.reading.value,
            extra={"accord_halt_reading": halt.reading.value, "accord_halt_invocation_id": halt.invocation_id},
            metric="accord_halt_refused_acts_total",
            handler=handler,
            final_action_result=final_action_result,
            thought=thought,
            dispatch_context=dispatch_context,
            action_type=action_type,
            thought_item=thought_item,
            action_selection_result=action_selection_result,
        )

    async def _refuse_on_unowned_node(
        self,
        ownership: NodeOwnership,
        handler: BaseActionHandler,
        final_action_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought_item: ProcessingQueueItem,
        action_selection_result: Any,
    ) -> ActionResponse:
        """Refuse one act on an unowned node: EVERY NODE IS ALWAYS CLAIMED.

        The same refusal as a standing halt (`_refuse_act`): audit row, terminal
        ACTION_RESULT, thought back to PENDING to re-deliberate once claimed.
        """
        return await self._refuse_act(
            refusal=f"{NODE_UNCLAIMED_ERROR}:{ownership.reading.value}",
            refused_token=NODE_UNCLAIMED_ERROR,
            gate="Node ownership",
            reading=ownership.reading.value,
            extra={"node_ownership_reading": ownership.reading.value},
            metric="node_unclaimed_refused_acts_total",
            handler=handler,
            final_action_result=final_action_result,
            thought=thought,
            dispatch_context=dispatch_context,
            action_type=action_type,
            thought_item=thought_item,
            action_selection_result=action_selection_result,
        )

    async def _refuse_act(
        self,
        *,
        refusal: str,
        refused_token: str,
        gate: str,
        reading: str,
        extra: Dict[str, Optional[str]],
        metric: str,
        handler: BaseActionHandler,
        final_action_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought_item: ProcessingQueueItem,
        action_selection_result: Any,
    ) -> ActionResponse:
        """Refuse one act and RECORD it: the one refusal path for every act gate.

        A signed audit row, then a terminal ACTION_RESULT through the normal
        trace pipeline, so CC 1.13.6 totality holds — the trace ends on an act
        that did not happen and says why.

        The thought is NOT failed. It goes back to PENDING: nothing ran, so there
        is nothing to duplicate, and once the gate opens it re-deliberates from
        the saved task and thought rather than replaying the action selected
        here. PENDING also survives a restart, where the startup reclaim would
        fail a PROCESSING row as a dead process's leftover.
        """
        logger.warning(f"{gate}: refused {action_type.value} for thought {thought.thought_id} ({refusal}, {reading})")

        self._ensure_audit_service(action_type, f"{gate} refusal")
        params = extract_audit_parameters(action_type, final_action_result.action_parameters)
        params["refused"] = refused_token
        for key, value in extra.items():
            params[key] = value or ""
        audit_context = AuditActionContext(
            thought_id=thought.thought_id,
            task_id=getattr(dispatch_context, "task_id", "unknown"),
            handler_name=handler.__class__.__name__,
            parameters=params,
        )
        audit_result = await self.audit_service.log_action(
            action_type=action_type, context=audit_context, outcome=f"refused:{refusal}"
        )

        try:
            persistence.update_thought_status(
                thought_id=thought.thought_id,
                status=ThoughtStatus.PENDING,
                occurrence_id=thought.agent_occurrence_id,
            )
        except Exception as e:  # noqa: BLE001 - the refusal stands either way
            logger.error(f"{gate}: could not return thought {thought.thought_id} to PENDING: {e}")

        refused_params = self._extract_action_params_dict(final_action_result)
        from ciris_engine.logic.infrastructure.handlers import action_chain

        # A refused act produced no effect; its parameters still have sources.
        _refused_effects, refused_sources = action_chain.take(
            thought.thought_id, action_chain.as_json(refused_params)
        )
        refused_params.update(extra)
        from ciris_engine.logic.utils.action_digest import action_sha256

        response = ActionResponse(
            parameter_sources=refused_sources,
            executed_action_sha256=action_sha256(
                final_action_result.selected_action, getattr(final_action_result, "action_parameters", None)
            ),
            success=False,
            handler=handler.__class__.__name__,
            action_type=action_type.value,
            follow_up_thought_id=None,
            execution_time_ms=0.0,
            action_parameters=refused_params,
            audit_data=audit_result,
            error=refusal,
        )
        await self._action_complete_step(thought_item, response)
        if self.telemetry_service:
            await self.telemetry_service.record_metric(
                metric,
                value=1.0,
                tags={"action": action_type.value, "source_module": "action_dispatcher"},
            )
        return response

    async def _execute_handler(
        self,
        handler: BaseActionHandler,
        final_action_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought_item: ProcessingQueueItem,
        start_time: datetime.datetime,
        action_selection_result: Any = None,
    ) -> ActionResponse:
        """Execute the handler and create success response."""
        # Record telemetry
        await self._record_handler_invocation(action_type, handler)

        # Execute handler, inside the act scope the bus backstop reads. A halt
        # that lands mid-act is refused at the bus and handed back here, and the
        # act is then recorded as refused — whatever the handler made of the
        # failed send. A handler that raised because of it is the same refusal.
        with agent_act_scope(action_type) as act:
            try:
                follow_up_thought_id = await handler.handle(final_action_result, thought, dispatch_context)
            except Exception:
                if act.refused is None:
                    raise
                follow_up_thought_id = None
        if act.refused is not None:
            return await self._refuse_under_accord_halt(
                act.refused,
                handler,
                final_action_result,
                thought,
                dispatch_context,
                action_type,
                thought_item,
                action_selection_result,
            )

        # Calculate execution time
        execution_time_ms = (self._time_service.now() - start_time).total_seconds() * 1000.0

        # Determine outcome by checking the thought's final status
        # The handler updates the thought status to FAILED if execution fails
        outcome = "success"
        # The handler's verdict on its own act, read from the status it wrote.
        # A FAILED thought is an act that did not happen (a refused identity
        # MEMORIZE, a denied FORGET, a TOOL that errored), and ACTION_RESULT
        # must say so: it once read success=True over a refusal the action
        # record reported as failed (#1320). REJECT is the exception by
        # meaning, not by bypass: FAILED is how REJECT records the thought it
        # rejected, and the rejection itself was carried out.
        handler_failed = False
        try:
            updated_thought = persistence.get_thought_by_id(
                thought.thought_id, occurrence_id=thought.agent_occurrence_id
            )
            if updated_thought and updated_thought.status == ThoughtStatus.FAILED:
                # Extract error message from follow-up info if available
                outcome = f"failure:{action_type.value}"
                handler_failed = action_type != HandlerActionType.REJECT
                logger.info(f"Thought {thought.thought_id} marked as FAILED, audit outcome: {outcome}")
        except Exception as e:
            logger.warning(f"Could not check thought status for audit outcome: {e}")

        # Create audit entry
        self._ensure_audit_service(action_type, "completion")
        audit_params = extract_audit_parameters(
            action_type, final_action_result.action_parameters, follow_up_thought_id
        )
        logger.info(f"[AUDIT] Extracted params for {action_type.value}: {list(audit_params.keys())}")

        # For TOOL actions, capture the result from the follow-up thought's content
        if action_type == HandlerActionType.TOOL and follow_up_thought_id:
            try:
                follow_up_thought = persistence.get_thought_by_id(
                    follow_up_thought_id, occurrence_id=thought.agent_occurrence_id
                )
                if follow_up_thought and follow_up_thought.content:
                    follow_up_content = follow_up_thought.content
                    # Extract result from pattern: "Info: Tool '...' executed successfully. Result: ..."
                    if "Result:" in follow_up_content:
                        result_part = follow_up_content.split("Result:", 1)[-1].strip()
                        # Clean up trailing context
                        if ". Awaiting" in result_part:
                            result_part = result_part.split(". Awaiting", 1)[0].strip()
                        # Truncate if too long for audit
                        if len(result_part) > 500:
                            result_part = result_part[:500] + "..."
                        audit_params["tool_result"] = result_part
                        logger.debug(f"Captured tool_result from follow-up: {result_part[:100]}...")
                    elif "failed:" in follow_up_content.lower():
                        # Capture error message - extract from "Reason: ..." pattern
                        if "Reason:" in follow_up_content:
                            error_part = follow_up_content.split("Reason:", 1)[-1].strip()
                            if ". Review" in error_part:
                                error_part = error_part.split(". Review", 1)[0].strip()
                            audit_params["tool_result"] = f"FAILED: {error_part}"
                        else:
                            audit_params["tool_result"] = "FAILED: See follow-up thought for details"
            except Exception as e:
                logger.warning(f"Could not get follow-up thought for tool_result: {e}")

        audit_context = AuditActionContext(
            thought_id=thought.thought_id,
            task_id=getattr(dispatch_context, "task_id", "unknown"),
            handler_name=handler.__class__.__name__,
            parameters=audit_params,
        )

        # Log full audit details for debugging
        logger.info(f"[AUDIT] Creating entry for {action_type.value}:")
        logger.info(f"[AUDIT]   thought_id: {thought.thought_id}")
        logger.info(f"[AUDIT]   outcome: {outcome}")
        for key, value in audit_params.items():
            # Truncate long values for readability
            display_value = str(value)[:100] + "..." if len(str(value)) > 100 else value
            logger.info(f"[AUDIT]   {key}: {display_value}")

        with timed_phase(RoundPhase.AUDIT):
            audit_result = await self.audit_service.log_action(
                action_type=action_type, context=audit_context, outcome=outcome
            )
        logger.info(f"[AUDIT] Created entry {audit_result.entry_id} for {action_type.value} (outcome={outcome})")

        # Build response
        action_params_dict = self._extract_action_params_dict(final_action_result)
        from ciris_engine.logic.infrastructure.handlers import action_chain

        effect_refs, parameter_sources = action_chain.take(
            thought.thought_id, action_chain.as_json(action_params_dict)
        )
        from ciris_engine.logic.utils.action_digest import action_sha256

        dispatch_result = ActionResponse(
            effect_refs=effect_refs,
            parameter_sources=parameter_sources,
            executed_action_sha256=action_sha256(
                final_action_result.selected_action, getattr(final_action_result, "action_parameters", None)
            ),
            success=not handler_failed,
            handler=handler.__class__.__name__,
            action_type=action_type.value,
            follow_up_thought_id=follow_up_thought_id,
            execution_time_ms=execution_time_ms,
            action_parameters=action_params_dict,
            audit_data=audit_result,
            error=(
                self._handler_failure_reason(action_type, thought, follow_up_thought_id) if handler_failed else None
            ),
        )

        await self._action_complete_step(thought_item, dispatch_result)
        self._log_completion(handler, action_type, thought, follow_up_thought_id)
        await self._record_handler_completion(action_type)

        return dispatch_result

    @staticmethod
    def _handler_failure_reason(
        action_type: HandlerActionType, thought: Thought, follow_up_thought_id: Optional[str]
    ) -> str:
        """Why the handler failed its act, for ACTION_RESULT.error.

        The handler states the reason as the first paragraph of the follow-up it
        writes ("MEMORIZE action failed: WA authorization required ..."); the
        action record and guidance it appends come after a blank line. With no
        follow-up, the reason is the status itself.
        """
        fallback = f"{action_type.value}: the handler marked thought {thought.thought_id} FAILED"
        if not follow_up_thought_id:
            return fallback
        try:
            follow_up = persistence.get_thought_by_id(follow_up_thought_id, occurrence_id=thought.agent_occurrence_id)
        except Exception as e:  # noqa: BLE001 - the failure stands; only its wording is lost
            logger.warning(f"Could not read follow-up {follow_up_thought_id} for the failure reason: {e}")
            return fallback
        content = (getattr(follow_up, "content", "") or "").strip()
        reason = content.split("\n\n", 1)[0].strip()
        if not reason:
            return fallback
        return reason if len(reason) <= 500 else reason[:500] + "..."

    async def _handle_execution_error(
        self,
        error: Exception,
        handler: BaseActionHandler,
        final_action_result: ActionSelectionDMAResult,
        thought: Thought,
        dispatch_context: DispatchContext,
        action_type: HandlerActionType,
        thought_item: ProcessingQueueItem,
        start_time: datetime.datetime,
        action_selection_result: ActionSelectionDMAResult,
    ) -> ActionResponse:
        """Handle handler execution error and create failure response."""
        execution_time_ms = (self._time_service.now() - start_time).total_seconds() * 1000.0

        logger.exception(
            f"Error executing handler {handler.__class__.__name__} for action {action_type.value} "
            f"on thought {thought.thought_id}: {error}"
        )

        # Create audit entry for failure
        self._ensure_audit_service(action_type, "failure")
        error_params = extract_audit_parameters(action_type, final_action_result.action_parameters, error=error)

        audit_context = AuditActionContext(
            thought_id=thought.thought_id,
            task_id=getattr(dispatch_context, "task_id", "unknown"),
            handler_name=handler.__class__.__name__,
            parameters=error_params,
        )
        audit_result = await self.audit_service.log_action(
            action_type=action_type, context=audit_context, outcome=f"error:{type(error).__name__}"
        )
        logger.info(f"Created audit entry {audit_result.entry_id} for failed action {action_type.value}")

        # Build failure response
        dispatch_result = ActionResponse(
            success=False,
            handler=handler.__class__.__name__,
            action_type=action_type.value,
            follow_up_thought_id=None,
            execution_time_ms=execution_time_ms,
            audit_data=audit_result,
        )

        await self._action_complete_step(thought_item, dispatch_result)
        await self._record_handler_error(action_type)
        self._update_thought_status_on_error(thought, handler, error, action_selection_result)

        return dispatch_result

    def _ensure_audit_service(self, action_type: HandlerActionType, context: str) -> None:
        """Ensure audit service is available.

        Late-binds against bus_manager.audit_service if the value captured at
        construction time was None. The dispatcher is built ~1.5s before
        GraphAuditService finishes starting; without this fallback, every
        dispatch raises forever and ACTION_COMPLETE never broadcasts (severs
        the ReasoningEvent.ACTION_RESULT pipeline that ciris_accord_metrics
        anchors on).
        """
        if not self.audit_service and self._bus_manager is not None:
            recovered = getattr(self._bus_manager, "audit_service", None)
            if recovered is not None:
                logger.info("ActionDispatcher: late-bound audit_service from bus_manager " "(was None at construction)")
                self.audit_service = recovered
        if not self.audit_service:
            raise RuntimeError(
                f"Audit service not available for action {action_type.value} {context}. "
                f"All actions MUST be audited for production integrity."
            )

    def _extract_action_params_dict(self, result: ActionSelectionDMAResult) -> Dict[str, Any]:
        """Extract action parameters as a dict."""
        if not hasattr(result, "action_parameters") or not result.action_parameters:
            return {}

        ap = result.action_parameters
        if hasattr(ap, "model_dump"):
            return ap.model_dump()
        elif hasattr(ap, "dict"):
            return ap.dict()
        elif isinstance(ap, dict):
            return ap
        return {}

    def _log_completion(
        self, handler: BaseActionHandler, action_type: HandlerActionType, thought: Thought, follow_up_id: Optional[str]
    ) -> None:
        """Log handler completion."""
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        msg = f"[{timestamp}] [DISPATCHER] Handler {handler.__class__.__name__} completed for action {action_type.value} on thought {thought.thought_id}"
        if follow_up_id:
            msg += f" - created follow-up thought {follow_up_id}"
        print(msg)

    async def _record_handler_invocation(self, action_type: HandlerActionType, handler: BaseActionHandler) -> None:
        """Record telemetry for handler invocation."""
        if not self.telemetry_service:
            return

        await self.telemetry_service.record_metric(
            f"handler_invoked_{action_type.value}",
            value=1.0,
            tags={
                "handler": handler.__class__.__name__,
                "action": action_type.value,
                "path_type": "hot",
                "source_module": "action_dispatcher",
            },
        )
        await self.telemetry_service.record_metric(
            "handler_invoked_total",
            value=1.0,
            tags={
                "handler": handler.__class__.__name__,
                "path_type": "hot",
                "source_module": "action_dispatcher",
            },
        )

    async def _record_handler_completion(self, action_type: HandlerActionType) -> None:
        """Record telemetry for handler completion."""
        if not self.telemetry_service:
            return
        await self.telemetry_service.record_metric(f"handler_completed_{action_type.value}")
        await self.telemetry_service.record_metric("handler_completed_total")

    async def _record_handler_error(self, action_type: HandlerActionType) -> None:
        """Record telemetry for handler error."""
        if not self.telemetry_service:
            return
        await self.telemetry_service.record_metric(f"handler_error_{action_type.value}")
        await self.telemetry_service.record_metric("handler_error_total")

    def _update_thought_status_on_error(
        self, thought: Thought, handler: BaseActionHandler, error: Exception, result: ActionSelectionDMAResult
    ) -> None:
        """Update thought status to FAILED on handler error."""
        try:
            # The action and its failure, in the shape every other action is
            # stored in, so the task's record lists it (Eric, 2026-11-13). The old
            # {"error", "original_result"} dict had no action_type: nothing read it,
            # and the record could not show the action had run at all.
            persistence.update_thought_status(
                thought_id=thought.thought_id,
                status=ThoughtStatus.FAILED,
                final_action=result,
                outcome=f"Handler {handler.__class__.__name__} failed: {error}"[:400],
            )
        except Exception as e_persist:
            logger.error(
                f"Failed to update thought {thought.thought_id} to FAILED after handler exception: {e_persist}"
            )
