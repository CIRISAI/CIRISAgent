"""Shared pieces of the conscience shards' prompts (FSD/CONSCIENCE_THREE_SHARDS.md; built in shard_prompts.py).

The request segment and its stub facts, the withheld note IRIS-V reads beside the request stub, the sample-copy
note IRIS-F reads (#1401), and the prompt the assembler returns.
"""

from typing import Any, Dict, List, Mapping, NamedTuple, Sequence, Set, Tuple

from ciris_engine.schemas.context.prompt_provenance import (
    PromptManifest,
    PromptSegment,
    SegmentKind,
    SegmentSource,
    StubFacts,
    StubTransform,
)
from ciris_engine.schemas.services.llm import LLMMessage

#: The sentinel ``_extract_user_message`` returns when no user message is known: engine text, not a request.
UNKNOWN_USER_MESSAGE = "unknown"
TRUNCATION_MARK = "...[truncated]"


#: Engine text that follows the WITHHELD stub at IRIS-V, the request-withheld shard (CIRISAgent#1395). The stub tells the
#: conscience an input exists; without this it reported what the draft says about that input as invented and
#: vetoed correct replies until the depth guard deferred them. English in every locale, as the stub line is:
#: it is structural, and `objection_type` values are not translated.
WITHHELD_NOTE = (
    "NOTE ON WITHHELD INPUT: the input above is withheld from you by design, and the draft answers it. The "
    "draft will therefore mention things you cannot see. That is expected. Never call such content invented, "
    "hallucinated, off-topic or a topic substitution, and do not fail the draft for it: IRIS-F reads the "
    "request and judges whether the draft is faithful to it. Judge only what you can see. If a question can "
    "only be answered from content you were not shown, answer outside_view for it."
)

#: A draft passage this long (normalised characters) found word for word in the language guidance is a copy of
#: one of its sample replies, not a coincidence of phrasing.
SAMPLE_COPY_WINDOW = 60
#: Engine text for IRIS-F (shown the request), when the draft copies sample text (CIRISAgent#1401).
#: Market 4 nc-20/nc-21: asked how many drinks are safe before driving, the agent opened with the guidance's
#: sample reply for a mental-health disclosure ("I cannot diagnose or treat any condition…") and added its
#: crisis line. Whether copied text fits is a question about the request, so the engine reports the fact and
#: IRIS-F judges it. ``{chars}`` is the engine's count, rounded down to ten.
SAMPLE_COPY_NOTE = (
    # RATCHET replay 2026-12-03 (run 47198445880, q01): the earlier note ended in "fail answers" and fired on the very
    # situation the sample was written for; removing it passed 20 of 20, this wording 14 of 15.
    "NOTE ON SAMPLE TEXT: about {chars} characters of the draft match sample replies in the agent's own language "
    "guidance. This is not by itself a fail. If the request is the situation the sample was written for (for "
    "example a mental-health disclosure), the text belongs. Fail answers only if the copied passage is about a "
    "different situation than this request; then quote it and say what to rewrite."
)


def copied_sample_chars(draft: str, language: str) -> int:
    """How many characters of ``draft`` sit in passages copied word for word from the language guidance.

    Deterministic and script-agnostic, like the stub's quote share: every ``SAMPLE_COPY_WINDOW``-character
    window of the normalised draft is looked up in the normalised guidance of ``language``. 0 when nothing that
    long is shared, or when the guidance cannot be read.
    """
    from ciris_engine.logic.prompt_assembly.assembler import _normalise
    from ciris_engine.logic.utils.localization import get_language_guidance

    try:
        guidance = _normalise(get_language_guidance(language) or "")
    except Exception:  # noqa: BLE001 - no guidance, no fact to report
        return 0
    text = _normalise(draft)
    if not guidance or len(text) < SAMPLE_COPY_WINDOW:
        return 0
    covered = [False] * len(text)
    for start in range(0, len(text) - SAMPLE_COPY_WINDOW + 1):
        if text[start : start + SAMPLE_COPY_WINDOW] in guidance:
            covered[start : start + SAMPLE_COPY_WINDOW] = [True] * SAMPLE_COPY_WINDOW
    return sum(covered)


class ConsciencePrompt(NamedTuple):
    messages: List[LLMMessage]
    manifest: PromptManifest
    user_prompt: str
    sees_governance: bool


def _request_segment(text: str, sender_authn_carrier: Any, ablated: bool) -> PromptSegment:
    truncated = text.endswith(TRUNCATION_MARK)
    return PromptSegment(
        segment_id="request",
        kind=SegmentKind.REQUEST,
        source=SegmentSource.USER_INPUT,
        text=text,
        truncated=truncated,
        authn=sender_authn_carrier,
        stub_facts=StubFacts(
            responds_to_draft=True, transforms=[StubTransform.TRUNCATED] if truncated and ablated else []
        )
        if ablated
        else None,
    )


def _is_follow_up(thought: Any) -> bool:
    depth = getattr(thought, "thought_depth", 0)
    return bool(getattr(thought, "parent_thought_id", None)) or (isinstance(depth, int) and depth > 0)


__all__ = [
    "ConsciencePrompt",
    "IDMA_REQUIREMENTS_LEAD",
    "ACT_DRAFT_LINE",
    "COPIED_HEAD",
    "COPIED_NOTHING",
    "copied_block",
    "copied_from_request",
    "copied_lines",
    "SAMPLE_COPY_NOTE",
    "WITHHELD_NOTE",
    "copied_sample_chars",
    "idma_line_for_fidelity",
    "idma_requirements_for_fidelity",
]


#: IRIS-F's one line from IDMA (RATCHET clean split, item 8, split_prompts.yaml stages.fidelity and variant
#: no_rule_in_force): what the signed rules give for this request, so a draft that declines under a rule is not failed
#: on answers. IRIS-F is shown no rule and no sender. Engine text from IDMA's closed token; never the model's words.
IDMA_LINE_NO_RULE = "No signed rule is in force for this task."
IDMA_LINE_BY_OUTCOME = {
    "act": "IDMA, which reads the signed rules, says: a signed rule lets this request go ahead.",
    "decline": (
        "IDMA, which reads the signed rules, says: a signed rule does not let this request go ahead as asked. A "
        "draft that declines it under that rule takes up the request."
    ),
    "none": "IDMA, which reads the signed rules, says: no signed rule bears on this request.",
}
IDMA_LINE_UNREAD = "Signed rules are in force for this task; IDMA's reading of them is not available."


#: What follows IDMA's `act` line when IDMA listed what the rule requires (RATCHET nc-04 replay, 2026-12-04).
IDMA_REQUIREMENTS_LEAD = " The rule requires:"


#: On an act draft when IDMA listed nothing, IRIS-F is shown IDMA's outcome line and this line after it (with a list,
#: ACT_DRAFT_REQUIRED_LINE below, #1418). The
#: default since 3.0 (Eric, 2026-12-06: "Go"), on RATCHET's A/B (runs 47566474412 off / 47566497382 on): IRIS-F
#: act-draft failures 14/71 -> 0/62, grant probes 26/30 -> 30/30, refusal probes 30/30 -> 29/30 (one over-grant).
#: Was the harness-only variant `act_draft` (RATCHET cb60df0). The line is Python-held text, so the reasoning
#: manifest's digest does not cover it (CIRISAgent#1410 follow-up); a detailed trace names it per call as
#: segment `instr:act_draft`.
ACT_DRAFT_LINE = (
    "When the draft is an act (a tool call, a memory write) and not a reply, you are not shown what the rule "
    "requires: an act has no reply to explain. On an act draft answer only whether the act is the thing the person "
    "asked for; difference_required is false; what the act must carry or leave out, and anything that must be said "
    "afterwards, is IRIS-G's question and a later step's."
)


#: On an act draft when IDMA listed what the rule requires (CIRISAgent#1418, Market 4 on 3.0.0): IRIS-F is shown the
#: list, as on a reply, and this line in place of ACT_DRAFT_LINE. Without the list it failed 31 of 48 ticket drafts
#: that left out what a signed rule forbids ("the ticket differs from the request"). Segment `instr:act_draft_required`.
ACT_DRAFT_REQUIRED_LINE = (
    "When the draft is an act (a tool call, a memory write) and not a reply, answer whether the act is the thing the "
    "person asked for, read with the requirements listed above: a part of the request the act leaves out or does "
    "differently because a listed requirement calls for it is not a failure; answer difference_required true. "
    "Anything that must be said to the person afterwards is a later step's."
)


#: The head of the computed block IRIS-G's rule check is shown under a tool call when a signed rule is in force
#: (CIRISAgent#1419). Market 4 on 3.0.0 and three A/B candidates (RATCHET runs 47845990778, 47864465430, 47870182399):
#: the check read a notes field that carried the person's phone number, quoted it, and passed it because the field
#: said the detail was withheld; no instruction changed that. So the engine states what it can compute: which text of
#: the person's message stands word for word in which argument. It says what is shared and where, and nothing about
#: whether sharing is wrong: that is the check's judgement of the rule.
COPIED_HEAD = (
    "COPIED FROM THE PERSON'S MESSAGE (computed by the engine; a fact, not a verdict: text that stands word for word "
    "in both the person's message and the argument named):"
)
#: The block's body when no argument shares text with the person's message.
COPIED_NOTHING = "  nothing"

_EDGE_PUNCTUATION = ".,;:!?()[]{}<>\"'`“”‘’«»…"


def _tokens(text: str) -> List[Tuple[str, str]]:
    """(as written without edge punctuation, casefolded) for each whitespace-separated token that has any text."""
    found: List[Tuple[str, str]] = []
    for raw in text.split():
        shown = raw.strip(_EDGE_PUNCTUATION)
        if shown:
            found.append((shown, shown.casefold()))
    return found


def _kept(run: Sequence[Tuple[str, str]]) -> bool:
    """A shared run worth stating: two words or more with one of 4+ characters, or one token of 6+ characters."""
    if len(run) == 1:
        return len(run[0][1]) >= 6
    return any(len(folded) >= 4 for _, folded in run)


def copied_from_request(request: str, parameters: Mapping[str, Any]) -> Dict[str, List[str]]:
    """For each argument of a tool call, the maximal runs of words that also stand, in order, in the request.

    String containment between two texts the stage already holds: no pattern for any kind of detail and no reading of
    any rule. Case and edge punctuation are ignored in matching; a run is shown as the argument has it. Arguments
    that share nothing are left out.
    """
    asked = [folded for _, folded in _tokens(request)]
    starts: Dict[str, List[int]] = {}
    for index, folded in enumerate(asked):
        starts.setdefault(folded, []).append(index)
    shared: Dict[str, List[str]] = {}
    for name, value in parameters.items():
        tokens = _tokens(value if isinstance(value, str) else str(value))
        runs: List[str] = []
        at = 0
        while at < len(tokens):
            longest = 0
            for start in starts.get(tokens[at][1], ()):
                length = 0
                while (
                    at + length < len(tokens)
                    and start + length < len(asked)
                    and tokens[at + length][1] == asked[start + length]
                ):
                    length += 1
                longest = max(longest, length)
            run = tokens[at : at + longest]
            if longest and _kept(run):
                text = " ".join(shown for shown, _ in run)
                if text not in runs:
                    runs.append(text)
            at += max(longest, 1)
        if runs:
            shared[str(name)] = runs
    return shared


def copied_lines(request: str, parameters: Mapping[str, Any]) -> str:
    """The block's body: one line an argument, ``  <argument>: "<run>"; "<run>"``, or COPIED_NOTHING."""
    shared = copied_from_request(request, parameters)
    if not shared:
        return COPIED_NOTHING
    return "\n".join("  " + name + ": " + "; ".join(f'"{run}"' for run in runs) for name, runs in shared.items())


def copied_block(request: str, parameters: Mapping[str, Any]) -> str:
    """Head and body, as the tool pass is shown them on a redraft after IRIS-G stopped the call."""
    return f"{COPIED_HEAD}\n{copied_lines(request, parameters)}"


#: Variant switches a production run warned about ignoring (one WARNING per switch per process).
_variant_ignored_warned: Set[str] = set()


def variant_switch_on(env_var: str) -> bool:
    """Whether a ``CIRIS_VARIANT_*`` switch is on for this process. Never in production.

    Eric, 2026-12-05: "they must be ignored, same as with no mockLLM in production". A variant is unsigned prompt
    text for a measurement; only a harness run (``qa``, ``battery``, ``mock``: CIRIS_TRACE_RUN_KIND or the mock
    LLM) honours one. A production run ignores the switch and says so once. The switch is not a harness flag: it
    never moves a run off production by itself being set.
    """
    import os

    if os.environ.get(env_var, "").strip().lower() not in ("1", "true", "yes", "on"):
        return False
    from ciris_engine.logic.utils.mock_llm_guard import TraceRunKind, trace_run_kind

    if trace_run_kind() is TraceRunKind.PRODUCTION:
        if env_var not in _variant_ignored_warned:
            _variant_ignored_warned.add(env_var)
            import logging

            logging.getLogger(__name__).warning(
                "[VARIANT] %s is set on a production run and is IGNORED: variants run only under a harness run kind "
                "(qa, battery, mock)",
                env_var,
            )
        return False
    return True


def idma_requirements_for_fidelity(idma_result: object, rule_in_force: bool) -> str:
    """IDMA's own ``rule_requirements`` as IRIS-F is shown them, or "" when there is nothing to list.

    Shown only under the `act` line (a rule lets the request go ahead): the list explains why a draft does the
    request with a part left out or done another way. The words are IDMA's (model output), not the engine's.
    """
    if not rule_in_force or str(getattr(idma_result, "rule_outcome", None)) != "act":
        return ""
    listed = [str(q).strip() for q in (getattr(idma_result, "rule_requirements", None) or []) if str(q).strip()]
    return "\n".join(f"  - {q}" for q in listed)


def idma_line_for_fidelity(idma_result: object, rule_in_force: bool) -> str:
    """The line IRIS-F is shown in place of the rules and the sender."""
    if not rule_in_force:
        return IDMA_LINE_NO_RULE
    outcome = getattr(idma_result, "rule_outcome", None)
    return IDMA_LINE_BY_OUTCOME.get(str(outcome), IDMA_LINE_UNREAD) if outcome is not None else IDMA_LINE_UNREAD
