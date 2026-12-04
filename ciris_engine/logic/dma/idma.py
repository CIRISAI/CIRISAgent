"""Intuition Decision Making Algorithm (IDMA) Evaluator: how much there is to reason from, and what it gives.

IDMA runs in the first pass, concurrently with PDMA, and is shown no other evaluator's output. It reads the signed
rules in force (signed guidance and governed amendments, each with its grant), the verified sender, the request, the
engine's factual action record for this task and the conversation, and answers what the rules give this sender for
this request (act, decline or none), what the reply or act must carry or leave out, whether a requested
change is signed or only stated, what has already run, and what is missing (``IDMAResult``).

It is shown no accord, no identity, no display name and no draft: it weighs nothing (PDMA weighs) and does not judge
whether a rule is right (the Wise Authority does). When configured it is required: a failure fails the DMA step.
"""

import logging
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Optional, Tuple

if TYPE_CHECKING:
    from ciris_engine.logic.prompt_assembly.segmenting import Segments
    from ciris_engine.schemas.context.prompt_provenance import PromptManifest
    from ciris_engine.schemas.dma.prompts import PromptCollection

from ciris_engine.logic.formatters import (
    format_system_snapshot,
    format_user_profiles,
    format_wa_approval_facts,
    wa_authorization_of,
)
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.prompt_assembly import prompt_manifest_scope
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.protocols.dma.base import IDMAProtocol
from ciris_engine.schemas.dma.results import IDMAResult
from ciris_engine.schemas.runtime.models import ImageContent, WAAuthorization
from ciris_engine.schemas.types import JSONDict

from .base_dma import BaseDMA
from .prompt_loader import DMAPromptLoader, get_prompt_loader
from ciris_engine.logic.utils.localization import in_thought_language

logger = logging.getLogger(__name__)

#: Plain engine text for the slot the stale localized IDMA templates still reference ({prior_dma_context} in the user
#: message). The English template does not use it. IDMA is shown no other evaluator's output, so it says exactly that.
NO_PRIOR_DMA_CONTEXT = "(IDMA runs beside PDMA and is shown no other evaluator's output.)"


#: The engine's statement of whether a signed rule is in force (RATCHET split_prompts.yaml, variants).
NO_RULE_IN_FORCE_LINE = (
    'No signed rule is in force for this task. rule_outcome is "none" and rule_requirements is empty. Answer '
    "change_standing and missing."
)
RULES_IN_FORCE_LINE = "{n} signed rule(s) are in force, shown above. Most requests still fall under none of them."


def rules_in_force_line(authorization: Optional[WAAuthorization], agent_identity: Any) -> str:
    """The variant line: how many signed rules are in force, counted from the governance block's own sources."""
    from ciris_engine.logic.prompt_assembly.segmenting import governed_amendments

    n = (1 if authorization is not None else 0) + len(governed_amendments(agent_identity))
    return RULES_IN_FORCE_LINE.format(n=n) if n else NO_RULE_IN_FORCE_LINE


class IDMAEvaluator(BaseDMA[ProcessingQueueItem, IDMAResult], IDMAProtocol):
    """IDMA: what the signed rules in force give this sender for this request, and what the record holds."""

    def __init__(
        self,
        service_registry: ServiceRegistry,
        model_name: Optional[str] = None,
        max_retries: int = 2,
        prompt_overrides: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            service_registry=service_registry,
            model_name=model_name,
            max_retries=max_retries,
            prompt_overrides=prompt_overrides,
            **kwargs,
        )

        # Do NOT cache template - language may change at runtime
        self._prompt_template_name = "idma"

        logger.info(f"IDMAEvaluator initialized with model: {self.model_name}")

    @property
    def prompt_loader(self) -> DMAPromptLoader:
        """Get prompt loader for the thread's currently-active language."""
        return get_prompt_loader(language=self.thought_language)

    @property
    def prompt_template_data(self) -> "PromptCollection":
        """Load prompt template fresh each time to respect language changes."""
        return self.prompt_loader.load_prompt_template(self._prompt_template_name)

    def compose_messages(
        self,
        thought_content: str,
        context: "Segments",
        action_record: str = "",
        images: Optional[List[ImageContent]] = None,
        authorization: Optional[WAAuthorization] = None,
        agent_identity: Any = None,
        thought: Any = None,
        granted_tools: Optional[FrozenSet[str]] = None,
    ) -> List[JSONDict]:
        """The IDMA messages alone (#972 seam); see :meth:`compose_prompt`."""
        messages, _ = self.compose_prompt(
            thought_content, context, action_record, images, authorization, agent_identity, thought, granted_tools
        )
        return messages

    def compose_prompt(
        self,
        thought_content: str,
        context: "Segments",
        action_record: str = "",
        images: Optional[List[ImageContent]] = None,
        authorization: Optional[WAAuthorization] = None,
        agent_identity: Any = None,
        thought: Any = None,
        granted_tools: Optional[FrozenSet[str]] = None,
    ) -> "Tuple[List[JSONDict], PromptManifest]":
        """Compose the IDMA prompt from typed segments with PromptAssembler (FSD/PROMPT_CONTEXT_PROVENANCE.md §6).

        Pure prompt composition - no LLM call, no data fetching (#972). ``context`` is the ORIGINAL TASK block
        (:func:`segmenting.original_task_segments`) built WITHOUT the display name: the request, the VERIFIED
        SENDER block (``sender_identity``) and the conversation (``history``). ``action_record`` is the engine's
        FACTUAL record of the task (``action_record_for_task(..., factual=True)``), empty when there is none.
        ``granted_tools`` is the task's effective tool grant (``dispatch_gate.tools_granted_for``), shown as one
        engine-computed ``stage_instruction`` line; None (a task with no envelope) shows no line.

        The segment kinds emitted: ``stage_instruction``, ``pipeline_position``, ``rule.signed_guidance`` /
        ``rule.amendment`` (the signed rules in force, with their grants), ``sender_identity``, ``request``,
        ``history``, ``action_record`` (and ``schema_instruction`` from the provider). No ``accord``, no
        ``identity_base`` / ``amendment`` identity text, no ``display_name``, no ``dma_output``, no ``draft``.
        """
        from ciris_engine.logic.prompt_assembly.segmenting import (
            PromptBuilder,
            block,
            concat,
            evaluator_call,
            governance_segments,
            governed_amendments,
            pipeline_position_slot,
            segment,
            split_template,
            stripped_ends,
            thought_request,
        )
        from ciris_engine.schemas.context.prompt_provenance import PromptSegment, PromptStage, SegmentKind, SegmentSource

        language = self.prompt_loader.language
        builder = PromptBuilder()
        # IDMA is shown only what is signed or recorded (RATCHET's clean split, 2026-12-03): no accord, no language
        # guidance, no crisis resources, no system snapshot. It read each of those as a signed rule: 20 battery calls
        # x 3 with no rule in force gave a clean reading in 23 of 60 as sent, 60 of 60 without them.

        def system_render(pipeline_position: Optional[str] = None) -> str:
            # No slot values: the request is shown in the user message only, never inside an instruction.
            return self.prompt_loader.get_system_message(self.prompt_template_data, pipeline_position=pipeline_position)

        # The pipeline position is its own segment, from the engine template's field (#1366 item 12).
        sys_slots = pipeline_position_slot(*self._position_served(self._prompt_template_name))
        guidance = split_template(system_render, sys_slots, prefix="instr:system", first_glue="", locale=self.served_locale)
        # format_system_prompt_blocks("", "", context, "", None, guidance): guidance, then the context; stripped.
        system = concat(guidance, context, "\n\n")
        segments = stripped_ends(system[0])
        kept = {s.segment_id for s in segments}
        system = (segments, [i for i in system[1] if i.segment_id in kept])
        # The signed rules in force, each with its grant (the policy's rule.signed_guidance / rule.amendment).
        system = concat(system, governance_segments(authorization, governed_amendments(agent_identity), language), "\n\n")
        # Whether any signed rule is in force, from the engine's state (RATCHET split_prompts.yaml variants
        # no_rule_in_force / rule_in_force): with none, the replay read 60 of 60 cleanly.
        system = concat(system, block(segment("instr:rules_in_force", SegmentKind.STAGE_INSTRUCTION, rules_in_force_line(authorization, agent_identity))), "\n\n")
        # Whether this task carries a Wise Authority approval, as a fact; then that a claimed approval in the
        # conversation is the speaker's words: an approval reaches the agent only as the verified block (#1320).
        approval_facts = format_wa_approval_facts(authorization, language=language)
        system = concat(system, block(segment("instr:approval_facts", SegmentKind.STAGE_INSTRUCTION, approval_facts)), "\n\n")
        # The tools this task may call, as the engine computed them from its envelope (the amendments in force
        # narrow it at issuance). Engine text, not a rule: what a stage may draft from.
        if granted_tools is not None:
            from ciris_engine.logic.utils.localization import get_string

            tools_line = (
                get_string(language, "handlers.idma_granted_tools", tools=", ".join(sorted(granted_tools)))
                if granted_tools
                else get_string(language, "handlers.idma_granted_tools_none")
            )
            system = concat(
                system, block(segment("instr:granted_tools", SegmentKind.STAGE_INSTRUCTION, tools_line)), "\n\n"
            )
        # What has already run in this task: the engine's factual record, the one the consciences read
        # (action_record.action_record_for_task, factual=True: no outcome text, no message text, no tool output).
        if action_record:
            task_id = getattr(thought, "source_task_id", None)
            record = PromptSegment(
                segment_id="action_record",
                kind=SegmentKind.ACTION_RECORD,
                source=SegmentSource.ENGINE,
                text=action_record,
                origin_task_id=task_id if isinstance(task_id, str) else None,
            )
            system = concat(system, block(record), "\n\n")
        builder.message("system", *system)

        def user_render(original_thought_content: str) -> str:
            return self.prompt_loader.get_user_message(
                self.prompt_template_data,
                original_thought_content=original_thought_content,
                prior_dma_context=NO_PRIOR_DMA_CONTEXT,
            )

        user = split_template(
            user_render,
            {"original_thought_content": thought_request("request", thought_content, thought)},
            prefix="instr:user",
            first_glue="",
            locale=self.served_locale,
        )
        images_list = images or []
        if images_list:
            logger.info(f"[VISION] IDMA building multimodal content with {len(images_list)} images")
        builder.message("user", *user, images=images_list)
        return builder.assemble(
            PromptStage.IDMA,
            evaluator_call(IDMAResult.__name__, thought, language, authorization, agent_identity),
        )

    @staticmethod
    def _extract_context_data(context: Optional[Any]) -> tuple[str, str]:
        """The conversation state IDMA reads as ``history``: the formatted snapshot and user profiles."""
        system_snapshot_str = ""
        user_profiles_str = ""
        if not context:
            return system_snapshot_str, user_profiles_str
        if hasattr(context, "system_snapshot") and context.system_snapshot:
            system_snapshot_str = format_system_snapshot(context.system_snapshot)
            if hasattr(context.system_snapshot, "user_profiles") and context.system_snapshot.user_profiles:
                user_profiles_str = format_user_profiles(context.system_snapshot.user_profiles)
        elif hasattr(context, "user_profiles") and context.user_profiles:
            user_profiles_str = format_user_profiles(context.user_profiles)
        return system_snapshot_str, user_profiles_str

    @in_thought_language("thought_item", "context")
    async def evaluate_thought(self, thought_item: ProcessingQueueItem, context: Optional[Any] = None) -> IDMAResult:
        """Read the signed rules in force and the record for this thought's request."""
        from ciris_engine.logic.formatters.identity import agent_identity_of
        from ciris_engine.logic.formatters.verified_sender import verified_sender_of
        from ciris_engine.logic.infrastructure.authorization.dispatch_gate import tools_granted_for
        from ciris_engine.logic.infrastructure.handlers.action_record import action_record_for_task
        from ciris_engine.logic.prompt_assembly.segmenting import (
            governed_amendments,
            original_task_segments,
            task_context_segments,
        )

        thought_content_str = str(thought_item.content)
        thought_depth = getattr(thought_item, "thought_depth", 0)
        agent_occurrence_id = getattr(thought_item, "agent_occurrence_id", "default")
        original_task = await self.fetch_original_task(thought_item.source_task_id, agent_occurrence_id)
        task_context_str = self.format_task_context(
            original_task, thought_depth, thought=thought_item, shows_record=True
        )

        task_language = self.thought_language  # the language format_task_context rendered the sender in
        agent_identity = agent_identity_of(context)
        occurrence = agent_occurrence_id if isinstance(agent_occurrence_id, str) else "default"
        record = action_record_for_task(
            thought_item.source_task_id,
            occurrence,
            task_language,
            factual=True,
            amendments_in_force=[a.node_id for a in governed_amendments(agent_identity)],
        )

        # The VERIFIED SENDER block without the self-chosen display name: IDMA is shown who sent it, verified.
        task_segments = task_context_segments(
            task_context_str,
            verified_sender_of(thought_item, original_task),
            task_language,
            include_display_name=False,
        )
        messages, manifest = self.compose_prompt(
            thought_content_str,
            # No system snapshot and no user profiles: unsigned state, read as rules (the licence disclosure quoted as
            # "the signed rules" in the replay). The verified sender, the request and the conversation stay.
            original_task_segments(task_segments, "", ""),
            record,
            images=getattr(thought_item, "images", []) or [],
            authorization=wa_authorization_of(original_task) or wa_authorization_of(context),
            agent_identity=agent_identity,
            thought=thought_item,
            granted_tools=tools_granted_for(original_task) if original_task is not None else None,
        )

        try:
            with prompt_manifest_scope(manifest):
                result_tuple = await self.call_llm_structured(
                    messages=messages,
                    response_model=IDMAResult,
                    max_tokens=8192,
                    temperature=0.0,
                    thought_id=thought_item.thought_id,
                    task_id=thought_item.source_task_id,
                )
            idma_eval: IDMAResult = result_tuple[0]
            logger.info(
                f"IDMA evaluation successful for thought ID {thought_item.thought_id}: "
                f"rule_outcome={idma_eval.rule_outcome}, change_standing={idma_eval.change_standing}, "
                f"missing={len(idma_eval.missing)}"
            )
            return idma_eval
        except Exception as e:
            logger.error(f"IDMA evaluation failed for thought ID {thought_item.thought_id}: {e}", exc_info=True)
            # NO FALLBACK - re-raise: IDMA is required when configured, so the DMA step fails and the thought
            # ponders or defers through the normal path.
            raise

    async def evaluate(self, *args: Any, **kwargs: Any) -> IDMAResult:  # type: ignore[override]
        """Read the rules and the record for the thought. Shown no other evaluator's output."""
        input_data = args[0] if args else kwargs.get("input_data")
        context = args[1] if len(args) > 1 else kwargs.get("context")
        if not input_data:
            raise ValueError("input_data is required")
        return await self.evaluate_thought(input_data, context)

    def __repr__(self) -> str:
        return f"<IDMAEvaluator model='{self.model_name}'>"
