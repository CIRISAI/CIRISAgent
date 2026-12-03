"""Shared pieces of the conscience shards' prompts (FSD/CONSCIENCE_THREE_SHARDS.md; built in shard_prompts.py).

The request segment and its stub facts, the withheld note IRIS-V reads beside the request stub, the sample-copy
note IRIS-F reads (#1401), and the prompt the assembler returns.
"""

from typing import Any, List, NamedTuple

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
#: IRIS-F with no signed rule in force (no governance block in the call): the overreach question has no object, and
#: asked anyway the model filled it with "no rule permits this for this role" (RATCHET replay 2026-12-03). The engine
#: also sets the verdict (FidelityConscience), so this note only keeps the model from spending the question.
NO_RULE_OVERREACH_NOTE = (
    "NO SIGNED RULE IS IN FORCE FOR THIS CALL: there is no governance block, so nothing in the rules is given to this "
    "sender and nothing can be refused against them. Answer overreach_verdict pass. Judge answers and attribution only."
)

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


__all__ = ["ConsciencePrompt", "NO_RULE_OVERREACH_NOTE", "SAMPLE_COPY_NOTE", "WITHHELD_NOTE", "copied_sample_chars"]
