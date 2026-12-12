"""Narrowing the task envelope by the tool rules of the verified identity amendments in force.

Eric, 2026-12-03 (relayed): "Yep, do it, it is just using the existing envelope". A Wise Authority-approved
identity amendment can carry a :class:`~ciris_engine.schemas.runtime.tool_rule.ToolRule`; the deployment resolver
then issues each task without the tools those rules remove for its requester. This is the resolver's narrowing
policy: attenuation only (it never adds a tool), applied at issuance (outside the reasoning loop), and keyed on
the requester's VERIFIED id and role (never on a model-filled argument). The envelope stays DEPLOYMENT_RESOLVED.

The narrowed grant is first what the reasoning stages reason FROM (they are only offered the granted tools); the
dispatch gate is only the backstop.

Two sources of rules:

* the async issuer (the observer, per new task) loads the amendments fresh with
  :func:`refresh_amendment_tool_rules`, which also refreshes the process copy;
* the sync issuers (system tasks, the ``[WA GUIDANCE]`` task) and the dispatch gate read the process copy.
  A cold copy (nothing loaded yet in this process) narrows nothing, and says so once.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, FrozenSet, Iterable, Optional, Tuple

from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.tool_rule import ToolRule

logger = logging.getLogger(__name__)

#: One rule in force: the amendment node that carries it, and the rule.
AmendmentToolRule = Tuple[str, ToolRule]
AmendmentToolRules = Tuple[AmendmentToolRule, ...]

_PROCESS_RULES: Optional[AmendmentToolRules] = None
_COLD_WARNED = False


def rules_from_amendments(amendments: Iterable[Any]) -> AmendmentToolRules:
    """The tool rules of the VERIFIED amendments, each with its amendment node id, oldest first.

    An unverified amendment, a base link, or one without a rule contributes nothing.
    """
    rules = []
    for amendment in amendments:
        rule = getattr(amendment, "tool_rule", None)
        if getattr(amendment, "verified", False) is not True or getattr(amendment, "base", False):
            continue
        if isinstance(rule, ToolRule):
            rules.append((str(getattr(amendment, "node_id", "")), rule))
    return tuple(rules)


def set_process_tool_rules(rules: Optional[AmendmentToolRules]) -> None:
    """Replace the process copy (None: cold again). Tests and the async loader only."""
    global _PROCESS_RULES
    _PROCESS_RULES = tuple(rules) if rules is not None else None


def process_tool_rules() -> Optional[AmendmentToolRules]:
    """The process copy of the rules in force, or None when none has been loaded in this process."""
    return _PROCESS_RULES


async def refresh_amendment_tool_rules(memory_service: Any) -> Optional[AmendmentToolRules]:
    """Load the verified amendments fresh, refresh the process copy, and return their tool rules.

    ``load_identity_amendments`` verifies each amendment against its signed rows; only a verified one's rule is
    in force. A load that FAILS (the amendments or their signed rows unreadable) is not "no rules": the process
    copy is kept as it was (cold stays cold), a WARNING is logged, and that kept copy is returned. Reading a
    failure as an empty set would lift every narrowing (fail-open). Without a memory service, the copy as it is.
    """
    if memory_service is None:
        return process_tool_rules()
    from ciris_engine.logic.context.identity_amendments import load_identity_amendments

    try:
        amendments = await load_identity_amendments(memory_service, strict=True)
        rules = rules_from_amendments(amendments)
    except Exception as exc:  # noqa: BLE001 - any failed load keeps the previous rules, never empties them
        kept = process_tool_rules()
        logger.warning(
            "Amendment tool rules: load failed (%s); keeping the previous rules (%s)",
            exc,
            "cold: none loaded yet" if kept is None else f"{len(kept)} rule(s)",
        )
        return kept
    set_process_tool_rules(rules)
    return rules


def _warn_cold(path: str) -> None:
    global _COLD_WARNED
    message = (
        "Amendment tool rules: none loaded in this process yet (%s); this envelope is not narrowed by any "
        "amendment's tool rule. The next task the observer creates loads them."
    )
    if _COLD_WARNED:
        logger.debug(message, path)
        return
    _COLD_WARNED = True
    logger.warning(message, path)


def removed_tools(
    user_id: Optional[str], role: Optional[UserRole], rules: Optional[AmendmentToolRules] = None, *, path: str = ""
) -> Dict[str, str]:
    """The tools the rules in force remove for this requester: ``{tool: amendment node id}``.

    ``rules`` None reads the process copy; a cold copy removes nothing (logged once). The first amendment
    that removes a tool is the one named.
    """
    if rules is None:
        rules = process_tool_rules()
        if rules is None:
            _warn_cold(path or "process copy")
            return {}
    removed: Dict[str, str] = {}
    for node_id, rule in rules:
        if rule.tool not in removed and rule.removes_for(user_id, role):
            removed[rule.tool] = node_id
    return removed


def narrow_grant(
    granted: FrozenSet[str],
    user_id: Optional[str],
    role: Optional[UserRole],
    rules: Optional[AmendmentToolRules] = None,
    *,
    envelope_id: str = "",
    task_id: str = "",
    path: str = "",
    log_level: int = logging.INFO,
) -> FrozenSet[str]:
    """``granted`` without the tools the rules remove for this requester; logs which amendment removed which."""
    removed = {tool: node for tool, node in removed_tools(user_id, role, rules, path=path).items() if tool in granted}
    if not removed:
        return granted
    for tool, node_id in sorted(removed.items()):
        logger.log(
            log_level,
            "TaskEnvelope %s (task %s): tool %s removed by identity amendment %s (requester %s, role %s)",
            envelope_id or "-",
            task_id or "-",
            tool,
            node_id,
            user_id,
            role.value if role is not None else None,
        )
    return frozenset(granted - set(removed))


__all__ = [
    "AmendmentToolRule",
    "AmendmentToolRules",
    "narrow_grant",
    "process_tool_rules",
    "refresh_amendment_tool_rules",
    "removed_tools",
    "rules_from_amendments",
    "set_process_tool_rules",
]
