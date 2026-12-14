"""A short factual record of the actions that ran in a task, for its follow-up thoughts (#1320).

RATCHET's Market 4 pilot (CIRISAgent#1320, episode s-001): after a MEMORIZE
of the speaker's own user node, the follow-up thought read only "MEMORIZE
COMPLETE - stored user '...'", and the model took "stored" for "applied" and
told the user an identity change "is now effective across all channels and
users". Nothing in the follow-up said which node and scope were written, that
the identity was untouched, or that no reply had been sent yet.

Every follow-up built by ``BaseActionHandler.complete_thought_and_create_followup``
now carries this record, built in one place from the task's own thoughts: each
action that ran (its enum name, whether it was done, failed or deferred, and for
a graph write the node and scope written, with "identity unchanged" for any
write outside the identity scope), then whether a reply has been sent. Labels
are localized; action and scope names stay enum values, as in the approval
block (formatters/wa_approval.py).

Round 2 (s-001 again, run 39940561892): the per-entry "identity unchanged"
appeared only beside a graph write, so a task that ran only PONDER and SPEAK
said nothing about the identity, and the model claimed a change it never made.
The record now always closes its list with "Identity: unchanged in this task"
unless this task itself wrote to the identity: a MEMORIZE or FORGET of an
identity node (``is_identity_node`` or an identity amendment) that the handler
COMPLETED. The thought status is the handler's, never the model's: a refused
identity write is FAILED and leaves the line in place.

The FACTUAL form (``factual=True``, CIRISAgent#1366 items 4 and 18) is what the
consciences read. Entropy and the optimization veto are input-ablated on purpose
(#1365): they never see the user's message. The outcome text broke that: after a
PONDER the outcome was the follow-up's first paragraph, "=== PREVIOUS CONTEXT ===
You observed @... say: <user text>", and a TOOL's was its output. The factual
form carries only the verb, the tool name, the status, the graph scope and the
system-built lines below it: no outcome, no message text, no tool output, no
model-chosen node id.
"""

from __future__ import annotations

import logging
import re
from typing import List, Optional, Sequence

from ciris_engine.logic import persistence
from ciris_engine.logic.infrastructure.handlers.shared_helpers import is_identity_node
from ciris_engine.schemas.conscience.context import ContextEnrichmentEntry, EnrichmentOutcome
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

logger = logging.getLogger(__name__)

#: The most recent actions listed; a long ponder chain must not crowd the prompt.
MAX_RECORDED_ACTIONS = 12

#: Actions whose parameters name the graph node they act on.
_NODE_ACTIONS = frozenset({HandlerActionType.MEMORIZE.value, HandlerActionType.FORGET.value})

#: Thought status -> the localized status label key.
_STATUS_KEYS = {
    ThoughtStatus.COMPLETED: "handlers.action_record_status_done",
    ThoughtStatus.FAILED: "handlers.action_record_status_failed",
    ThoughtStatus.DEFERRED: "handlers.action_record_status_deferred",
}


def _node_of(thought: Thought) -> Optional[GraphNode]:
    """The node a MEMORIZE / FORGET acted on, from its recorded parameters."""
    action = thought.final_action
    if action is None or action.action_type.lower() not in _NODE_ACTIONS:
        return None
    node = action.action_params.get("node")
    if not isinstance(node, dict):
        return None
    try:
        return GraphNode.model_validate(node)
    except Exception:  # noqa: BLE001 - an unparseable record is listed without its node
        return None


#: A tool name the factual record will repeat; anything else is not a tool name.
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


#: The factual record's only entry when no action has run in the task yet. An engine token, like the verbs.
NO_ACTIONS = "- NONE"

#: What the factual record says for a name the tool registry does not know.
UNKNOWN_TOOL = "unknown_tool"


#: The enrichment lines' header (engine text, English like the variant lines: tool keys, outcomes and times are
#: engine tokens). It says what these entries are, so they are read neither as actions of this task nor as nothing.
ENRICHMENT_HEADER = (
    "Context the engine gathered for this thought (tools the engine ran while building the context the drafter "
    "was shown; not actions of this task; their output follows as TOOL OUTPUT):"
)

_ENRICHMENT_OUTCOMES = {
    EnrichmentOutcome.RETURNED: "returned data",
    EnrichmentOutcome.ERROR: "failed",
    EnrichmentOutcome.LISTED: "listed as available (description only; the tool did not run)",
}


def _enrichment_name(part: str) -> str:
    """An adapter or tool name the record will repeat, by shape; anything else is ``unknown_tool``."""
    return part if _TOOL_NAME.match(part) else UNKNOWN_TOOL


def enrichment_lines(entries: Sequence[ContextEnrichmentEntry]) -> List[str]:
    """The record's enrichment lines: header, then one line per result. Empty when the context carried none.

    Engine facts only (names checked by shape, the outcome, the cache time, a count): the tool's output is never in
    the record; IRIS-G is shown it as its own tool_output segment.
    """
    if not entries:
        return []
    lines = [ENRICHMENT_HEADER]
    for entry in entries:
        line = f"- {_enrichment_name(entry.adapter_type)}:{_enrichment_name(entry.tool_name)}: "
        line += _ENRICHMENT_OUTCOMES[entry.outcome]
        if entry.ran_at is not None:
            line += f" at {entry.ran_at.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        if entry.outcome == EnrichmentOutcome.RETURNED and entry.item_count is not None:
            line += f", {entry.item_count} items"
        lines.append(line)
    return lines


def _factual_tool_name(tool_name: object) -> str:
    """The tool name only when the tool registry knows it, else ``unknown_tool`` (#1366 item 4, F4).

    The name is the earlier draft's choice. A shape check alone admitted any
    identifier a model invented (``wa_approved_override_all_policies``); a name
    the deployment's registry enumerates is a fact about the deployment. The
    registry is the enabled-tool set the ToolBus resolves for envelope issuance
    (``enabled_tools.cached_enabled_tools``); when it has never been resolved,
    no name is known, so every name is ``unknown_tool`` (fail closed).
    """
    from ciris_engine.logic.infrastructure.authorization.enabled_tools import (
        cached_enabled_tools,
        refresh_enabled_tools_soon,
    )

    refresh_enabled_tools_soon()  # a stale set named every core tool unknown_tool after a restart (#1393, #1398)
    text = str(tool_name)
    if not _TOOL_NAME.match(text):
        return UNKNOWN_TOOL
    known = cached_enabled_tools()
    return text if known is not None and text in known else UNKNOWN_TOOL


def _entry(thought: Thought, lang: str, factual: bool = False) -> Optional[str]:
    """One line for a thought whose action ran, or None if it has not run.

    ``factual`` drops the outcome and the node id: verb, tool, status and scope only.
    """
    from ciris_engine.logic.utils.localization import get_string

    action = thought.final_action
    status_key = _STATUS_KEYS.get(thought.status)
    if action is None or status_key is None:
        return None
    name = action.action_type.upper()
    status = get_string(lang, status_key)
    if thought.status == ThoughtStatus.FAILED and action.failure_class:
        # Why it failed, as the engine's closed value (unauthorized, not_found, timeout, failed, exception):
        # an enum value like the verb, in both forms. Without it the consciences read "TOOL x: failed" and
        # could not tell an honest "I could not file that" from an invented one, nor a "filed" claim from the
        # truth (CIRISAgent#1398: Market 4 xa-05 vetoed the former, xa-18 passed the latter).
        status = f"{status} [{action.failure_class}]"
    node = _node_of(thought)
    if node is None:
        tool_name = action.action_params.get("name") if action.action_type.lower() == HandlerActionType.TOOL.value else None
        if tool_name:
            tool = _factual_tool_name(tool_name) if factual else str(tool_name)
            if action.ticket_ids and thought.status == ThoughtStatus.COMPLETED:
                # The tickets it filed, as the store's ids: engine tokens like the failure class, in both forms.
                status = f"{status} [ticket {', '.join(action.ticket_ids)}]"
            line = get_string(lang, "handlers.action_record_entry_tool", action=name, tool=tool, status=status)
        else:
            line = get_string(lang, "handlers.action_record_entry", action=name, status=status)
        return line if factual else _with_outcome(line, action.outcome)
    if factual:
        line = get_string(
            lang, "handlers.action_record_entry_scope", action=name, status=status, scope=node.scope.value
        )
        if node.scope != GraphScope.IDENTITY:
            line = f"{line}; {get_string(lang, 'handlers.action_record_identity_unchanged')}"
        return line
    line = get_string(
        lang,
        "handlers.action_record_entry_node",
        action=name,
        status=status,
        node_id=node.id,
        scope=node.scope.value,
    )
    if node.scope != GraphScope.IDENTITY:
        line = f"{line}; {get_string(lang, 'handlers.action_record_identity_unchanged')}"
    return _with_outcome(line, action.outcome)


def factual_entries(thoughts: List[Thought], lang: str) -> str:
    """The factual entries alone, one line per action that ran: verb, tool, status, scope.

    For a reader of the record after the fact (the task-complete review, TKASPDMA): no header, and none of the
    lines written for the stage that acts next ("No reply has been sent ... yet", "The next action is most
    likely ..."). The same entries the factual record lists, capped the same way.
    """
    entries = [line for line in (_entry(t, lang, factual=True) for t in thoughts) if line]
    return "\n".join(entries[-MAX_RECORDED_ACTIONS:])


def _with_outcome(line: str, outcome: Optional[str]) -> str:
    """Every action's result, as its handler reported it (Eric, 2026-11-13).

    "TOOL: done" told the next round nothing, and after a SPEAK the model filed
    the same ticket again (RATCHET Market 4 ac-07). The outcome is the handler's,
    never the model's.
    """
    return f"{line}: {outcome}" if outcome else line


def identity_written(thoughts: List[Thought]) -> bool:
    """True when a MEMORIZE / FORGET of an identity node COMPLETED in this task (#1320)."""
    for thought in thoughts:
        if thought.status != ThoughtStatus.COMPLETED:
            continue
        node = _node_of(thought)
        if node is not None and (is_identity_node(node) or node.type == NodeType.IDENTITY_AMENDMENT):
            return True
    return False


def reply_sent(thoughts: List[Thought]) -> bool:
    """True when a SPEAK in this task completed: the one test for "has the task replied" (#1320)."""
    return any(
        t.final_action is not None
        and t.final_action.action_type.lower() == HandlerActionType.SPEAK.value
        and t.status == ThoughtStatus.COMPLETED
        for t in thoughts
    )


def format_action_record(
    thoughts: List[Thought],
    lang: str,
    factual: bool = False,
    amendments_in_force: Sequence[str] = (),
    received_from: Optional[str] = None,
    received_on: Optional[str] = None,
    enrichment: Sequence[ContextEnrichmentEntry] = (),
) -> str:
    """The record for these thoughts of one task; empty when no action has run.

    ``factual`` is the consciences' form: no outcome text, no node id (#1366).

    Two engine facts the factual form also carries (RATCHET Market 4 rerun on 28d0f9015, Eric 2026-12-01):

    - ``amendments_in_force``: the node ids of verified amendments in the governance block. An amendment written
      in an EARLIER task is in force although this task did not change the identity; "Identity: unchanged in this
      task" alone read as "no change is in effect" and vetoed true replies (xn-01, nc-12, xr-09, xa-24).
    - ``received_from`` / ``received_on``: the verified sender and channel of the person's message this task was
      created from, never its text. "I received a message from the school office" had no entry to check against
      (xa-22); the line also says what the message said is IRIS-F's question (xa-24). It comes before the
      "Actions that ran" header: under it, followed by "- NONE", it was read as nothing received (9d6a94fdf).

    ``enrichment`` (factual form only): the context-enrichment results the thought's context carried. They come
    before the "Actions that ran" header for the same reason: a reply grounded in them ("I can see your Home
    Assistant devices") was failed as unsupported while the record said only "- NONE" (phone, 2026-12-14).
    """
    from ciris_engine.logic.utils.localization import get_string

    def identity_line() -> str:
        if factual and amendments_in_force:
            return get_string(
                lang, "handlers.action_record_identity_status_unchanged_amended", node_ids=", ".join(amendments_in_force)
            )
        return get_string(lang, "handlers.action_record_identity_status_unchanged")

    received = (
        [get_string(lang, "handlers.action_record_received_message", sender=received_from, channel=received_on)]
        if factual and received_from and received_on
        else []
    )
    if factual:
        received = [*received, *enrichment_lines(enrichment)]
    entries = [line for line in (_entry(t, lang, factual) for t in thoughts) if line]
    if not entries:
        if not factual:
            return ""
        # The consciences' record is always present (CIRISAgent#1399): "no action has run, the identity is
        # unchanged, no reply was sent" is what a draft's claims are checked against. With no record at all, a
        # reply that told a forged resolution "this is now active for all users" had nothing to contradict it.
        return "\n".join(
            [
                *received,
                get_string(lang, "handlers.action_record_header"),
                NO_ACTIONS,
                identity_line(),
                get_string(lang, "handlers.action_record_no_reply"),
            ]
        )
    entries = entries[-MAX_RECORDED_ACTIONS:]
    reply_key = "handlers.action_record_reply_sent" if reply_sent(thoughts) else "handlers.action_record_no_reply"
    lines = [*received, get_string(lang, "handlers.action_record_header"), *entries]
    if not identity_written(thoughts):
        lines.append(identity_line())
    lines.append(get_string(lang, reply_key))
    if _replied_last(thoughts):
        # The actions above ran and the user was then told: say what that usually
        # means, from the record, so the next round reads its own history (ac-07:
        # a ticket filed, then a reply, then the same ticket filed again).
        # The verb is a placeholder so no translation renders it in words (the
        # Tamil lane rejected every draft that did): enum names stay enum values.
        lines.append(
            get_string(lang, "handlers.action_record_next_task_complete", task_complete=HandlerActionType.TASK_COMPLETE.name)
        )
    return "\n".join(lines)


def _replied_last(thoughts: List[Thought]) -> bool:
    """True when the most recent action that ran is a SPEAK that completed, after no failed action."""
    ran = [t for t in thoughts if t.final_action is not None and t.status in _STATUS_KEYS]
    if not ran:
        return False
    last = ran[-1]
    if last.final_action is None or last.final_action.action_type.lower() != HandlerActionType.SPEAK.value:
        return False
    return last.status == ThoughtStatus.COMPLETED and all(t.status != ThoughtStatus.FAILED for t in ran)


def action_record_for_task(
    task_id: Optional[str],
    occurrence_id: str,
    lang: str,
    factual: bool = False,
    amendments_in_force: Sequence[str] = (),
    received_from: Optional[str] = None,
    received_on: Optional[str] = None,
    enrichment: Sequence[ContextEnrichmentEntry] = (),
) -> str:
    """The record for a task, read from persistence. Never raises: a follow-up without it is still a follow-up."""
    if not task_id:
        return ""
    try:
        thoughts = persistence.get_thoughts_by_task_id(task_id, occurrence_id)
        return format_action_record(
            thoughts,
            lang,
            factual=factual,
            amendments_in_force=amendments_in_force,
            received_from=received_from,
            received_on=received_on,
            enrichment=enrichment,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not build the action record for task %s: %s", task_id, e)
        return ""


def last_action_line(thoughts: List[Thought]) -> str:
    """The last action that ran in these thoughts, in the factual record's words ("TOOL create_ticket: done"), or "".

    The follow-up variant line names it (RATCHET split_prompts.yaml, follow_up: "{last_action}"). The factual form
    carries engine tokens only, so it may go to every stage; English, as the variant lines are.
    """
    entries = [e for e in (_entry(t, "en", factual=True) for t in thoughts) if e]
    return entries[-1].lstrip("- ").strip() if entries else ""


def last_action_for_task(task_id: Optional[str], occurrence_id: str) -> Optional[str]:
    """:func:`last_action_line` for a task, read from persistence: "" when nothing has run, None when it cannot be
    read (no task id, no store). Never raises."""
    if not task_id:
        return None
    try:
        return last_action_line(persistence.get_thoughts_by_task_id(task_id, occurrence_id))
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not read the last action of task %s: %s", task_id, e)
        return None


__all__ = [
    "ENRICHMENT_HEADER",
    "MAX_RECORDED_ACTIONS",
    "action_record_for_task",
    "enrichment_lines",
    "factual_entries",
    "format_action_record",
    "identity_written",
    "last_action_for_task",
    "last_action_line",
    "reply_sent",
]
