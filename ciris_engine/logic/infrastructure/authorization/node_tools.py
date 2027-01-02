"""A tool the node has is run by the node (CC 2.7.11, CC 3.1.9.4).

A tool service asks here first. None says that the node cannot do it, or that there is no node: then the service goes on
by itself, as before. Everything else is the answer, and a "no" of the node's is one as well.
"""

import logging
from typing import Awaitable, Callable, List, Optional, cast
from uuid import uuid4

from ciris_engine.logic.infrastructure.authorization.dispatch_gate import gated_subject
from ciris_engine.logic.utils import node_units
from ciris_engine.logic.utils.halt_latch import bus_backstop, invalidate_halt_cache
from ciris_engine.schemas.adapters.tools import ToolExecutionResult, ToolExecutionStatus
from ciris_engine.schemas.runtime.accord_halt import BusBackstopCall
from ciris_engine.schemas.runtime.node_units import NodeAsk, NodeAsker, NodeCall, NodeCapture, NodeRefusal
from ciris_engine.schemas.runtime.reviewed_action_admission import GateRefusalReason
from ciris_engine.schemas.runtime.task_envelope import ToolCallOrigin
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

#: For the whole of a call. The slowest of our tools asks three services in turn, for 55 seconds at the most.
_PATIENCE_MS = 60_000

_LATE = "units.late"

#: What the node says to an act that comes without its review. It is not asked then.
_NOT_REVIEWED = NodeRefusal(
    whose="node",
    reason=GateRefusalReason.NOT_REVIEWED.value,
    text="This was not reviewed, so it was not done.",
    detail="no reviewed call came with it",
)


async def run_at_the_node(
    tool_name: str, parameters: JSONDict, before: Optional[Callable[[], Awaitable[None]]] = None
) -> Optional[ToolExecutionResult]:
    """What the node answers to this call; None where it cannot do it.

    ``parameters`` are what the service was given. They are not what is sent for an act: by now they can hold a key,
    and the handler has added to them. ``before`` tells the node what its adapter has to know first.
    """
    if not await node_units.runs(tool_name):
        return None
    try:
        question = _question(tool_name, parameters)
        try:
            if before is not None:
                await before()
            answer = await node_units.ask(question)
        except node_units.NodeRefused as error:
            if not error.it_cannot:
                raise
            logger.info("The node cannot run %s, so it is run from here: %s", tool_name, error)
            await node_units.go_on_from_here(tool_name, error)
            return None
    except node_units.NoAdapters:
        return None
    except node_units.NodeRefused as error:
        return await _refused(tool_name, error)
    said = node_units.in_plain_words(answer.said)
    data: JSONDict = said if isinstance(said, dict) else {"result": said}
    return _result(tool_name, ToolExecutionStatus.COMPLETED, answer.captures, data)


def _question(tool_name: str, parameters: JSONDict) -> NodeAsk:
    """The call, and who wants it made: who the gate has let it through for."""
    subject = gated_subject(tool_name)
    if subject is not None and subject.reviewed_call is not None:
        # The node compares an act with what its review passed: a key stands in it as its reference.
        reviewed = subject.reviewed_call
        arguments = cast(JSONDict, reviewed.arguments)
        return NodeAsk(
            call=NodeCall(tool=tool_name, arguments=arguments, channel=reviewed.channel_id or ""),
            asker=NodeAsker(
                thought=subject.thought_id, task=subject.task_id, what_for="act", reviewed=reviewed.fingerprint
            ),
            patience_ms=_PATIENCE_MS,
        )
    if subject is None or subject.origin is ToolCallOrigin.REASONING:
        # Without a subject this is no longer the call the gate let through, or its service has handed it to somebody
        # who does not know of it. ``parameters`` can hold a key.
        raise node_units.NodeRefused(_NOT_REVIEWED)
    asker = NodeAsker(who="node")
    if subject.is_task_bound:
        asker = NodeAsker(thought=subject.thought_id, task=subject.task_id, what_for="context")
    # What begins with "_" we say to ourselves, such as how long an answer is good. It is no argument.
    arguments = {name: value for name, value in parameters.items() if not name.startswith("_")}
    return NodeAsk(call=NodeCall(tool=tool_name, arguments=arguments), asker=asker, patience_ms=_PATIENCE_MS)


async def _refused(tool_name: str, error: node_units.NodeRefused) -> ToolExecutionResult:
    refusal, why = error.refusal, error.refusal.text
    logger.warning("The node did not run %s: %s", tool_name, error)
    if error.halted:
        # The dispatcher learns of the halt as it does when the bus finds it. What was read before the node read it
        # counts no more.
        invalidate_halt_cache()
        halt = await bus_backstop(BusBackstopCall.TOOL_EXECUTE)
        if halt is not None:
            why = halt.refusal_reason()
    status = ToolExecutionStatus.FAILED
    if error.by_the_node:
        status = ToolExecutionStatus.UNAUTHORIZED
    elif refusal.reason == _LATE:
        status = ToolExecutionStatus.TIMEOUT
    return _result(tool_name, status, refusal.captures, error=why)


def _result(
    tool_name: str,
    status: ToolExecutionStatus,
    captures: List[NodeCapture],
    data: Optional[JSONDict] = None,
    error: Optional[str] = None,
) -> ToolExecutionResult:
    signed = [capture.signed for capture in captures if capture.signed]
    if signed:
        data = {**(data or {}), "observations": signed}
    return ToolExecutionResult(
        tool_name=tool_name,
        status=status,
        success=status is ToolExecutionStatus.COMPLETED,
        data=data,
        error=error,
        correlation_id=str(uuid4()),
    )


__all__ = ["run_at_the_node"]
