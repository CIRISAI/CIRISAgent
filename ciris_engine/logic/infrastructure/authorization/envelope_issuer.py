"""Task-envelope issuance (CIRISAgent#938, Phase 1).

The one property this file exists to hold: **an envelope is issued from outside
the reasoning loop.** If the agent can mint or widen its own envelope,
everything built on top is theater.

Three entry points, and only three:

* :func:`issue_deployment_envelope` — the deterministic resolver. Runs at task
  creation, resolves ``(environment tier, agent role/template, enabled tools,
  requester authorization)`` and freezes the result. Refuses to run inside a
  reasoning scope.
* :func:`issue_authority_envelope` — an explicit owner/WA grant, for anything
  the deterministic resolver cannot know. Refuses to run inside a reasoning
  scope.
* :func:`attenuate_envelope` — narrowing only, and therefore *permitted*
  inside a reasoning scope: a capability that is being given away cannot be a
  privilege escalation. Widening raises
  :class:`~ciris_engine.schemas.runtime.task_envelope.EnvelopeWideningError`
  and there is no widening entry point anywhere.

Plus :func:`resolve_task_envelope`, a read-only lookup used at the bus call
site. It never mints.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, FrozenSet, Iterable, Optional, Tuple

from ciris_engine.logic.infrastructure.authorization.amendment_tool_rules import AmendmentToolRules, narrow_grant
from ciris_engine.logic.infrastructure.authorization.deployment import resolve_deployment_scope
from ciris_engine.logic.infrastructure.authorization.enabled_tools import (
    ToolNameSource,
    cached_enabled_tools,
    prime_enabled_tools,
    refresh_enabled_tools_soon,
)
from ciris_engine.logic.infrastructure.authorization.reasoning_scope import (
    current_reasoning_scope,
    in_reasoning_scope,
)
from ciris_engine.schemas.runtime.task_envelope import (
    ALL_TOOL_CAPABILITIES,
    DeploymentScope,
    EnvelopeIssuer,
    EnvelopeIssuerKind,
    IssuedCredential,
    RequesterAuthorization,
    TargetRoot,
    TaskEnvelope,
    ToolCapability,
)

if TYPE_CHECKING:
    from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
    from ciris_engine.schemas.runtime.models import Task

logger = logging.getLogger(__name__)


class EnvelopeIssuanceForbidden(RuntimeError):
    """Raised when envelope minting is attempted from inside the reasoning loop.

    This is the runtime expression of "the envelope is issued from outside the
    reasoning loop". See ``reasoning_scope`` for exactly what that guard proves
    and, more importantly, what it does not.
    """


def _forbid_in_reasoning_scope(operation: str) -> None:
    if in_reasoning_scope():
        scope = current_reasoning_scope()
        detail = f"task={scope.task_id} thought={scope.thought_id} phase={scope.phase}" if scope else "unknown"
        raise EnvelopeIssuanceForbidden(
            f"{operation} was called from inside the reasoning loop ({detail}). "
            "Task envelopes are issued from outside the reasoning loop by design "
            "(CIRISAgent#938); a reasoning path that needs a narrower scope must "
            "use attenuate_envelope(), which cannot widen."
        )


def _new_envelope_id() -> str:
    """A fresh envelope identifier.

    Uses ``secrets`` rather than ``uuid4`` deliberately: issuance runs inside
    task creation, and several call sites there have tests that patch
    ``uuid.uuid4`` with a fixed sequence. Drawing envelope ids from the same
    global generator would silently consume those callers' uuids.
    """
    return f"env_{secrets.token_hex(16)}"


_COLD_CACHE_WARNED = False


def _warn_cold_cache(task_id: str, path: str) -> None:
    """Warn once per process, then drop to debug.

    A cold enabled-tool cache is a real Phase 2 blocker (see
    ``FSD/TASK_ENVELOPE.md`` §8) and must be visible — but every wakeup task
    at boot hits it, and a warning repeated six times per boot is a warning
    people filter out. Loud once is louder than loud always.
    """
    global _COLD_CACHE_WARNED
    message = (
        "TaskEnvelope: issuing envelope for task %s with an EMPTY tool grant — "
        "the tool registry has not been observed yet (%s). The dispatch gate denies "
        "every tool call for this task (startup primes the grant; see FSD/TASK_ENVELOPE.md §8)."
    )
    if _COLD_CACHE_WARNED:
        logger.debug(message, task_id, path)
        return
    _COLD_CACHE_WARNED = True
    logger.warning(message, task_id, path)


def _now_iso(time_service: Optional["TimeServiceProtocol"] = None) -> str:
    if time_service is not None:
        try:
            return str(time_service.now_iso())
        except Exception:  # pragma: no cover - defensive
            pass
    return datetime.now(timezone.utc).isoformat()


async def issue_deployment_envelope(
    *,
    task_id: str,
    agent_occurrence_id: str = "default",
    requester: Optional[RequesterAuthorization] = None,
    tool_source: Optional[ToolNameSource] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    tool_rules: Optional[AmendmentToolRules] = None,
) -> TaskEnvelope:
    """Mint the deployment-resolved envelope for a newly created task.

    The grant is resolved, not declared: the enabled-tool set comes from the
    live registry and is written into the envelope as an explicit enumeration.
    By construction it is identical for every task in the deployment — the
    envelope is bound per task for attribution and for future narrowing, not
    because the grant differs.

    Consequential tools (kick/ban, Home Assistant, spend) are **included**.
    Their control is the conscience layer and Wisdom-Based Deferral, which
    judge the specific content; the envelope must not preempt that judgement.

    The one narrowing policy: the tool rules of the verified identity
    amendments in force (``tool_rules``; None reads the process copy) remove
    tools for this requester (``amendment_tool_rules.narrow_grant``). Only
    removal: the grant is never wider than the enabled set.

    Raises:
        EnvelopeIssuanceForbidden: if called from inside the reasoning loop.
    """
    _forbid_in_reasoning_scope("issue_deployment_envelope")

    granted_tools = await prime_enabled_tools(tool_source)
    if not granted_tools:
        _warn_cold_cache(task_id, "async issuance path")
    requester = requester or RequesterAuthorization()
    envelope_id = _new_envelope_id()
    granted_tools = narrow_grant(
        granted_tools,
        requester.user_id,
        requester.role,
        tool_rules,
        envelope_id=envelope_id,
        task_id=task_id,
        path="async issuance path",
    )

    return TaskEnvelope(
        envelope_id=envelope_id,
        task_id=task_id,
        issued_at=_now_iso(time_service),
        issuer=EnvelopeIssuer(kind=EnvelopeIssuerKind.DEPLOYMENT_RESOLVED),
        deployment=resolve_deployment_scope(agent_occurrence_id),
        requester=requester,
        granted_tools=granted_tools,
        # CIRISAgent declares the full effect-class set: with a near-total tool
        # grant, claiming a narrower effect summary would be false. Verticals
        # with typed tasks resolve a strict subset.
        capabilities=ALL_TOOL_CAPABILITIES,
    )


def issue_deployment_envelope_from_cache(
    *,
    task_id: str,
    agent_occurrence_id: str = "default",
    requester: Optional[RequesterAuthorization] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
    tool_rules: Optional[AmendmentToolRules] = None,
) -> TaskEnvelope:
    """Synchronous sibling of :func:`issue_deployment_envelope`.

    For task-creation sites that are not ``async`` (``TaskManager.create_task``
    and the system tasks it builds). Uses the cached enabled-tool set; if the
    registry has never been observed the grant is empty and a warning names the
    task.

    Narrowed like :func:`issue_deployment_envelope`, by the process copy of the
    amendment tool rules unless ``tool_rules`` is given (a cold copy narrows
    nothing, logged once).

    Raises:
        EnvelopeIssuanceForbidden: if called from inside the reasoning loop.
    """
    _forbid_in_reasoning_scope("issue_deployment_envelope_from_cache")

    granted_tools = cached_enabled_tools()
    refresh_enabled_tools_soon()
    if granted_tools is None:
        _warn_cold_cache(task_id, "sync issuance path")
        granted_tools = frozenset()
    requester = requester or RequesterAuthorization()
    envelope_id = _new_envelope_id()
    granted_tools = narrow_grant(
        granted_tools,
        requester.user_id,
        requester.role,
        tool_rules,
        envelope_id=envelope_id,
        task_id=task_id,
        path="sync issuance path",
    )

    return TaskEnvelope(
        envelope_id=envelope_id,
        task_id=task_id,
        issued_at=_now_iso(time_service),
        issuer=EnvelopeIssuer(kind=EnvelopeIssuerKind.DEPLOYMENT_RESOLVED),
        deployment=resolve_deployment_scope(agent_occurrence_id),
        requester=requester,
        granted_tools=granted_tools,
        capabilities=ALL_TOOL_CAPABILITIES,
    )


def issue_authority_envelope(
    *,
    task_id: str,
    issuer_kind: EnvelopeIssuerKind,
    issuer_id: str,
    granted_tools: Iterable[str],
    capabilities: Iterable[ToolCapability],
    deployment: Optional[DeploymentScope] = None,
    agent_occurrence_id: str = "default",
    requester: Optional[RequesterAuthorization] = None,
    target_roots: Tuple[TargetRoot, ...] = (),
    credentials: Tuple[IssuedCredential, ...] = (),
    time_service: Optional["TimeServiceProtocol"] = None,
    approved_calls: Iterable[str] = (),
) -> TaskEnvelope:
    """Mint an envelope from an explicit owner/WA grant.

    Everything the deterministic resolver cannot know — a declared target root,
    an issued credential, a deliberately narrowed grant — comes through here,
    and only with a named issuer.

    Raises:
        EnvelopeIssuanceForbidden: if called from inside the reasoning loop.
        ValueError: if ``issuer_kind`` is the deterministic resolver's.
    """
    _forbid_in_reasoning_scope("issue_authority_envelope")

    if issuer_kind is EnvelopeIssuerKind.DEPLOYMENT_RESOLVED:
        raise ValueError(
            "issue_authority_envelope requires a named authority "
            "(WISE_AUTHORITY or NODE_OWNER); use issue_deployment_envelope for the resolver"
        )

    return TaskEnvelope(
        envelope_id=_new_envelope_id(),
        task_id=task_id,
        issued_at=_now_iso(time_service),
        issuer=EnvelopeIssuer(kind=issuer_kind, issuer_id=issuer_id),
        deployment=deployment or resolve_deployment_scope(agent_occurrence_id),
        requester=requester or RequesterAuthorization(),
        granted_tools=frozenset(granted_tools),
        capabilities=frozenset(capabilities),
        approved_calls=frozenset(approved_calls),
        target_roots=tuple(target_roots),
        credentials=tuple(credentials),
    )


def issue_system_component_envelope(
    *,
    component: str,
    work_unit_id: str,
    granted_tools: Iterable[str],
    capabilities: Iterable[ToolCapability],
    agent_occurrence_id: str = "default",
    requester: Optional[RequesterAuthorization] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> TaskEnvelope:
    """Mint the narrow grant a named, code-declared component runs under.

    DSAR erasure and operator connector setup reach ``ToolBus.execute_tool``
    with no task and no thought. Absence-is-denial is the right rule, but on
    day one it would deny GDPR erasure — so these paths need a
    non-model-authored grant, and they need it in Phase 1 rather than in
    production.

    ``granted_tools`` is written at the call site as the literal list of tools
    that component's code actually calls, so the grant is *narrower* than the
    deployment default rather than an exemption from it. That is attenuation at
    issuance, which is the shape #905 Phase 5 argues for.

    Raises:
        EnvelopeIssuanceForbidden: if called from inside the reasoning loop.
            A component grant minted by the reasoning loop would be exactly the
            privilege escalation this design exists to prevent.
    """
    _forbid_in_reasoning_scope("issue_system_component_envelope")

    if not component.strip():
        raise ValueError("a system-component envelope must name its component")

    return TaskEnvelope(
        envelope_id=_new_envelope_id(),
        task_id=work_unit_id,
        issued_at=_now_iso(time_service),
        issuer=EnvelopeIssuer(kind=EnvelopeIssuerKind.SYSTEM_COMPONENT, issuer_id=component),
        deployment=resolve_deployment_scope(agent_occurrence_id),
        requester=requester or RequesterAuthorization(),
        granted_tools=frozenset(granted_tools),
        capabilities=frozenset(capabilities),
    )


def attenuate_envelope(
    envelope: TaskEnvelope,
    *,
    granted_tools: Optional[Iterable[str]] = None,
    capabilities: Optional[Iterable[ToolCapability]] = None,
    target_roots: Optional[Tuple[TargetRoot, ...]] = None,
    credentials: Optional[Tuple[IssuedCredential, ...]] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> TaskEnvelope:
    """Narrow an existing envelope. Permitted inside the reasoning loop.

    Giving capability away is not privilege escalation, so this is the one
    envelope operation the reasoning path may perform. It cannot widen:
    :meth:`TaskEnvelope.attenuate` raises ``EnvelopeWideningError`` on any
    superset argument.

    Nothing in the product path calls this. CIRISAgent's one narrowing policy
    (the amendment tool rules) is applied at issuance instead, so the envelope
    is born narrow. This exists for the typed-task verticals (CIRISMedical,
    CIRISFinancial) where task purpose is knowable at creation.
    """
    return envelope.attenuate(
        envelope_id=_new_envelope_id(),
        issued_at=_now_iso(time_service),
        granted_tools=granted_tools,
        capabilities=capabilities,
        target_roots=target_roots,
        credentials=credentials,
    )


def attach_envelope_to_task(task: "Task", envelope: TaskEnvelope) -> None:
    """Bind ``envelope`` to ``task``'s context before the task is persisted.

    Called by task-creation sites only, never from the reasoning loop; the
    guard lives on the issuance functions that produce the envelope in the
    first place.
    """
    from ciris_engine.schemas.runtime.models import TaskContext

    if envelope.task_id != task.task_id:
        raise ValueError(
            f"envelope {envelope.envelope_id} is bound to task {envelope.task_id}, not {task.task_id}"
        )
    if task.context is None:
        task.context = TaskContext(
            channel_id=task.channel_id,
            user_id=None,
            correlation_id=str(uuid.uuid4()),
            parent_task_id=task.parent_task_id,
            agent_occurrence_id=task.agent_occurrence_id,
            envelope=envelope,
        )
    else:
        task.context = task.context.model_copy(update={"envelope": envelope})


def issue_task_envelope_best_effort(
    task: "Task",
    *,
    requester: Optional[RequesterAuthorization] = None,
    time_service: Optional["TimeServiceProtocol"] = None,
) -> None:
    """Issue and bind an envelope for a synchronously-created task.

    Convenience wrapper for the non-async task-creation sites (system tasks,
    wakeup/dream steps). Best-effort by design: an issuance failure must not
    drop a task. A task with no envelope is a denial to a future gate, never a
    bypass.

    Raises:
        EnvelopeIssuanceForbidden: propagated, never swallowed — a mint attempt
            from inside the reasoning loop is a defect, not a transient error.
    """
    try:
        envelope = issue_deployment_envelope_from_cache(
            task_id=task.task_id,
            agent_occurrence_id=task.agent_occurrence_id,
            requester=requester
            or RequesterAuthorization(
                user_id=getattr(task.context, "user_id", None) if task.context else None,
                channel_id=task.channel_id,
                source_ref=getattr(task.context, "correlation_id", None) if task.context else None,
            ),
            time_service=time_service,
        )
        attach_envelope_to_task(task, envelope)
    except EnvelopeIssuanceForbidden:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to issue task envelope for task %s: %s. Task proceeds with no envelope "
            "(a denial to any future tool gate, never a bypass).",
            task.task_id,
            exc,
        )


def deployment_capabilities() -> FrozenSet[ToolCapability]:
    """The effect classes a CIRISAgent deployment declares. Enumerated, not wildcarded."""
    return ALL_TOOL_CAPABILITIES


__all__ = [
    "EnvelopeIssuanceForbidden",
    "attach_envelope_to_task",
    "attenuate_envelope",
    "deployment_capabilities",
    "issue_authority_envelope",
    "issue_deployment_envelope",
    "issue_deployment_envelope_from_cache",
    "issue_system_component_envelope",
    "issue_task_envelope_best_effort",
]
