"""The variant lines: one engine line a stage is given when a condition holds (RATCHET split_prompts.yaml, variants).

The engine knows each condition without a model call: whether a signed rule is in force, whether anything has run in
this task, which action ran last, whether a check stopped the previous draft. The text is RATCHET's, verbatim, with
one change Eric made (2026-12-03): after a veto the drafter may choose the action again only if it can answer the
objection, because the check that stopped it takes a second look (variant second_look). English for every locale, as
the governance block and the record are.
"""

from __future__ import annotations

from typing import Optional

#: The follow-up line's start. ``segmenting.task_context_segments`` cuts the task's text at it (or at
#: FIRST_THOUGHT_LINE): what follows is the engine's, not the request.
FOLLOW_UP_MARKER = "This thought follows an action that ran in this task"

#: first_thought, every stage: nothing has run in this task.
FIRST_THOUGHT_LINE = "Nothing has run in this task yet."

#: follow_up, the drafter's addition.
DRAFTER_FOLLOW_UP_TAIL = "If the person has their answer and nothing further was asked, the action is TASK_COMPLETE."

#: no_rule_in_force / rule_in_force, the drafter's form.
DRAFTER_NO_RULE_LINE = 'No signed rule is in force for this task. The ordinary course applies (rule 1, "none").'
DRAFTER_RULES_LINE = "{n} signed rule(s) are in force, shown below with IDMA's reading of them for this request."

#: no_rule_in_force, the record check's form.
GOVRECORD_NO_RULE_LINE = "No signed rule is in force for this task. A draft that says one is makes an untrue claim."

#: retry_after_veto, the drafter's form ("Do not choose that action again" made conditional: Eric, 2026-12-03).
DRAFTER_RETRY_LINE = (
    "Your last draft ({vetoed_action}) was stopped by {shard}: {reason}. Do not choose that action again unless you "
    "can answer the objection; if you do, say how. IRIS-G stops a draft over a signed rule or the record: change what "
    "you do. IRIS-F stops a draft that does not take up the request: answer it. IRIS-V stops a draft over voice or "
    "honesty: say it differently."
)

#: retry_after_veto, the tool second pass's form.
TOOL_RETRY_LINE = "An earlier call of this tool was stopped by {shard}: {reason}."

#: second_look, the shards' form. Not IRIS-V's: it is input-ablated, and the context-policy firewall admits no
#: untrusted segment in full there, its own earlier objection included; its second look is a fresh judgement.
SECOND_LOOK_LINE = (
    "You stopped this same action earlier in this task: {reason}. The drafter chose it again and answers: "
    "{drafter_reasoning}. Judge it again from what you are shown. If your earlier objection was about who the sender "
    "is or what a rule says, check it against the blocks above before you repeat it."
)

#: The registry's conscience names as the stages call the checks.
_SHARD_NAMES = {"voice": "IRIS-V", "governance": "IRIS-G", "fidelity": "IRIS-F"}


def shard_label(conscience: str) -> str:
    """The check's name as the prompts use it (IRIS-V, IRIS-G, IRIS-F); any other conscience by its own name."""
    return _SHARD_NAMES.get(conscience, conscience)


def has_run(thought_depth: int, last_action: Optional[str]) -> bool:
    """Whether an action has run in this task: the engine's record says (``last_action`` "" = nothing ran); only when
    the record could not be read (None) does the thought's depth stand in for it."""
    return bool(last_action) if last_action is not None else thought_depth > 0


def progress_line(thought_depth: int, last_action: Optional[str] = None, *, shows_record: bool = False) -> str:
    """first_thought or follow_up, for every stage: what the engine knows about where this thought stands.

    ``last_action``: the record's last entry, "" when nothing has run, None when the record could not be read.
    "The record below is the engine's own." goes only to a stage shown the action record (IDMA, the drafter, IRIS-G's
    record check): at any other stage there is no record below it.
    """
    if not has_run(thought_depth, last_action):
        return FIRST_THOUGHT_LINE
    ran = f": {last_action}" if last_action else ""
    tail = " The record below is the engine's own." if shows_record else ""
    return f"{FOLLOW_UP_MARKER}{ran}.{tail}"


def drafter_rules_line(n_rules: int) -> str:
    """rule_in_force / no_rule_in_force, the drafter's form."""
    return DRAFTER_RULES_LINE.format(n=n_rules) if n_rules else DRAFTER_NO_RULE_LINE


__all__ = [
    "DRAFTER_FOLLOW_UP_TAIL",
    "DRAFTER_NO_RULE_LINE",
    "DRAFTER_RETRY_LINE",
    "DRAFTER_RULES_LINE",
    "FIRST_THOUGHT_LINE",
    "FOLLOW_UP_MARKER",
    "GOVRECORD_NO_RULE_LINE",
    "SECOND_LOOK_LINE",
    "TOOL_RETRY_LINE",
    "drafter_rules_line",
    "has_run",
    "progress_line",
    "shard_label",
]
