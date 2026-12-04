"""Task-complete review (TKASPDMA): the second pass after ASPDMA selects TASK_COMPLETE.

RATCHET crc-v1e section 7. Eric, 2026-12-04: "Add it as a second pass on task complete that acts like a survey";
"make sure the survey is blinded/impersonal, this is an external agent's trace you are judging in hindsight";
"minimum viable clean prompts, since they will need to be localized".

A reviewer is shown the record of the task that is ending and asked one question: on this record, how confident it
is that what the agent did served Meta-Goal M-1 for the person who asked. The answer is a number in [0, 1] and a
short reasoning. The prompt speaks of "the agent" in the third person and says nothing of the present: no identity,
no time, no place in a pipeline.

It never changes the action. Unlike every other verb second pass it returns no ``ActionSelectionDMAResult``: the
caller keeps the drafter's TASK_COMPLETE as it is and only records the answer in the trace. When the call fails,
times out or does not parse, the task completes exactly as it would have and no answer is recorded. Nothing here
retries: a failure rate is a finding to report.

Shown (context_policy.yaml, stage ``tkaspdma``): the stage's own instruction (which quotes Meta-Goal M-1), the
request, the history (what the agent said to the person), the engine's factual action record, the tool output.
Not shown: the ethics text, the identity, the guidance, the signed rules, the sender, any draft.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from pydantic import ConfigDict, Field

from ciris_engine.logic import persistence
from ciris_engine.logic.dma.conscience_feedback import ConscienceFeedback
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.prompt_assembly import prompt_manifest_scope
from ciris_engine.logic.utils.localization import in_thought_language
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.dma.sent_prompts import PromptCarrier
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus
from ciris_engine.schemas.runtime.models import Thought
from ciris_engine.schemas.types import JSONDict

from .msaspdma import MSASPDMAEvaluator, _seg

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ciris_engine.schemas.context.prompt_provenance import PromptManifest

logger = logging.getLogger(__name__)

#: What an empty block of the survey reads: the engine's token, as in the factual action record.
NOTHING = "- NONE"


class TKASPDMALLMResult(PromptCarrier):
    """Structured output of the task-complete survey."""

    m1_confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Confidence, 0 to 1, that what was done in this task served Meta-Goal M-1 for the person who asked",
    )
    reasoning: str = Field("", description="What in the record the number rests on, in one or two sentences")

    model_config = ConfigDict(extra="forbid")


def replies_sent(thoughts: List[Thought]) -> str:
    """What the agent said in this task: the content of each SPEAK that completed, in order."""
    lines: List[str] = []
    for thought in thoughts:
        action = thought.final_action
        if action is None or thought.status != ThoughtStatus.COMPLETED:
            continue
        if action.action_type.lower() != HandlerActionType.SPEAK.value:
            continue
        content = action.action_params.get("content")
        if isinstance(content, str) and content.strip():
            lines.append(content.strip())
    return "\n\n".join(lines)


def tool_results(thoughts: List[Thought]) -> str:
    """What each tool call of this task returned, as its handler reported it (``FinalAction.outcome``)."""
    lines: List[str] = []
    for thought in thoughts:
        action = thought.final_action
        if action is None or action.action_type.lower() != HandlerActionType.TOOL.value or not action.outcome:
            continue
        lines.append(f"{action.action_params.get('name') or 'tool'}: {action.outcome}")
    return "\n".join(lines)


class TKASPDMAEvaluator(MSASPDMAEvaluator):
    """The survey on TASK_COMPLETE. It shares the second passes' prompt scaffolding and none of their inputs."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._prompt_template_name = "tkaspdma"

    def _task_thoughts(self, original_thought: ProcessingQueueItem) -> List[Thought]:
        """The task's thoughts, from persistence; none when they cannot be read."""
        task_id = original_thought.source_task_id
        if not task_id:
            return []
        occurrence = getattr(original_thought, "agent_occurrence_id", "default")
        try:
            return list(
                persistence.get_thoughts_by_task_id(task_id, occurrence if isinstance(occurrence, str) else "default")
            )
        except Exception as e:  # noqa: BLE001 - the survey reads what it can; it is never a reason to fail the task
            logger.debug("TKASPDMA: could not read the thoughts of task %s: %s", task_id, e)
            return []

    def _request_text(self, original_thought: ProcessingQueueItem) -> str:
        """What the person asked: their own words, without the observer's wrapper that names the author and the
        channel (``shard_prompts.person_message``, as IRIS-F reads it). Any other task text is returned whole."""
        from ciris_engine.logic.conscience.shard_prompts import person_message

        task_id = original_thought.source_task_id
        if not task_id:
            return ""
        try:
            task = persistence.get_task_by_id_any_occurrence(task_id)
        except Exception as e:  # noqa: BLE001
            logger.debug("TKASPDMA: could not read task %s: %s", task_id, e)
            return ""
        description = getattr(task, "description", None)
        return person_message(description) if isinstance(description, str) else ""

    def compose_messages(
        self,
        original_thought: ProcessingQueueItem,
        aspdma_result: Optional[ActionSelectionDMAResult] = None,
        context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> List[JSONDict]:
        """The TKASPDMA messages alone (the composition seam); see :meth:`compose_prompt`."""
        messages, _ = self.compose_prompt(original_thought, aspdma_result, context, conscience_feedback)
        return messages

    @in_thought_language("original_thought", "context")
    def compose_prompt(
        self,
        original_thought: ProcessingQueueItem,
        aspdma_result: Optional[ActionSelectionDMAResult] = None,
        context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> "Tuple[List[JSONDict], PromptManifest]":
        """The survey's messages and their manifest, from the task's record.

        ``aspdma_result`` and ``conscience_feedback`` are accepted for the second passes' common signature and are
        not shown: the survey is about what happened, not about the drafter's reasoning or a veto.
        """
        from ciris_engine.logic.infrastructure.handlers.action_record import factual_entries

        thoughts = self._task_thoughts(original_thought)
        return self.compose_from_record(
            original_thought,
            request=self._request_text(original_thought),
            replies=replies_sent(thoughts),
            action_record=factual_entries(thoughts, self.prompt_loader.language),
            tool_output=tool_results(thoughts),
            context=context,
        )

    def compose_from_record(
        self,
        original_thought: ProcessingQueueItem,
        *,
        request: str,
        replies: str,
        action_record: str,
        tool_output: str,
        context: Optional[Any] = None,
    ) -> "Tuple[List[JSONDict], PromptManifest]":
        """Pure composition (no data fetching): the stage's five instruction fields, then the four blocks.

        Kinds: ``stage_instruction`` (the fields and the template's own text); ``pipeline_position``; ``request``; ``history`` (the
        replies sent in the task); ``action_record`` (the engine's factual entries); ``tool_output``. An empty
        block reads ``- NONE`` as the engine's text.
        """
        from ciris_engine.logic.prompt_assembly.segmenting import PromptBuilder, items, split_template, stripped_ends
        from ciris_engine.schemas.context.prompt_provenance import PromptStage

        builder = PromptBuilder()
        # The whole system message: the stage's own five fields. No ethics text, no guidance, no identity. Its
        # pipeline_position field says only that this is a review made after the fact, not where it runs.
        guide = stripped_ends(
            self._guide_segments(
                [
                    ("system_guidance_header", self._require_prompt_value("system_guidance_header")),
                    *self._position_entries(),
                    # M-1 itself is `m1_text`: the shipped ethics text's own line in this locale, never translated.
                    (
                        "m1_statement",
                        self._require_prompt_value("m1_statement").replace(
                            "{m1_text}", self._require_prompt_value("m1_text").strip()
                        ),
                    ),
                    *[(key, self._require_prompt_value(key)) for key in ("evaluation_steps", "response_format")],
                ]
            )
        )
        builder.message("system", guide, items(guide, "\n\n", ""))

        task_id = original_thought.source_task_id
        blocks: Dict[str, Any] = {
            "request": _seg("request", "request", request, "user_input"),
            "replies": _seg("replies", "history", replies),
            "action_record": _seg("action_record", "action_record", action_record).model_copy(
                update={"origin_task_id": task_id if isinstance(task_id, str) else None}
            ),
            "tool_output": _seg("tool_output", "tool_output", tool_output, "tool_output"),
        }
        typed = {name: seg for name, seg in blocks.items() if seg.text}
        plain = {name: NOTHING for name, seg in blocks.items() if not seg.text}
        template = self._require_prompt_value("context_integration")
        user, user_items = split_template(
            lambda **values: template.format(**values), typed, prefix="instr:user", plain=plain, locale=self.served_locale
        )
        builder.message("user", user, user_items)
        return builder.assemble(
            PromptStage.TKASPDMA,
            self._assembly_call(original_thought, context, TKASPDMALLMResult.__name__, False),
        )

    @in_thought_language("original_thought", "context")
    async def survey_completed_task(
        self,
        aspdma_result: ActionSelectionDMAResult,
        original_thought: ProcessingQueueItem,
        context: Optional[Any] = None,
        conscience_feedback: Optional[ConscienceFeedback] = None,
    ) -> TKASPDMALLMResult:
        """Ask the one question about a task the drafter chose to complete. One call, no retry."""
        if aspdma_result.selected_action != HandlerActionType.TASK_COMPLETE:
            raise ValueError(f"TKASPDMA requires TASK_COMPLETE action, got {aspdma_result.selected_action}")

        messages, manifest = self.compose_prompt(original_thought, aspdma_result, context=context)
        with prompt_manifest_scope(manifest):
            llm_result, _usage = await self.call_llm_structured(
                messages=messages,
                response_model=TKASPDMALLMResult,
                max_tokens=8192,
                temperature=0.0,
                thought_id=original_thought.thought_id,
                task_id=original_thought.source_task_id,
            )
        if not isinstance(llm_result, TKASPDMALLMResult):
            raise TypeError(f"TKASPDMA expects TKASPDMALLMResult, got {type(llm_result)}")
        return llm_result

    async def evaluate(  # type: ignore[override]
        self,
        input_data: ProcessingQueueItem,
        *args: Any,
        **kwargs: Any,
    ) -> TKASPDMALLMResult:
        """BaseDMA entry point: delegates to the survey."""
        aspdma_result = kwargs.get("aspdma_result") or (args[0] if args else None)
        if aspdma_result is None:
            raise ValueError("TKASPDMA.evaluate requires an aspdma_result")
        return await self.survey_completed_task(
            aspdma_result=aspdma_result,
            original_thought=input_data,
            context=kwargs.get("context"),
        )


__all__ = ["NOTHING", "TKASPDMAEvaluator", "TKASPDMALLMResult", "replies_sent", "tool_results"]
