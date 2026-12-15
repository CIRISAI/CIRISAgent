from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Generic, List, Optional, Tuple, TypeVar, Union

import yaml
from pydantic import BaseModel

from ciris_engine.schemas.dma.sent_prompts import attach_sent_prompts, sent_prompts_from_messages
from ciris_engine.logic.registries.base import ServiceRegistry
from ciris_engine.protocols.services import LLMService
from ciris_engine.schemas.dma.prompts import PromptCollection
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.models import ImageContent, Task
from ciris_engine.schemas.services.llm import ContentBlock, ImageContentBlock, ImageURLDetail, TextContentBlock
from ciris_engine.schemas.types import JSONDict

if TYPE_CHECKING:
    from ciris_engine.protocols.faculties import EpistemicFaculty

logger = logging.getLogger(__name__)

InputT = TypeVar("InputT")
DMAResultT = TypeVar("DMAResultT", bound=BaseModel)


class BaseDMA(ABC, Generic[InputT, DMAResultT]):
    """Concrete base class for Decision Making Algorithms.

    This class provides the implementation of the BaseDMAInterface
    with backward compatibility for existing DMAs.
    """

    def _get_prompt_value(self, key: str) -> Optional[str]:
        """Read a prompt block from PromptCollection or dict overrides.

        Lives HERE, not on individual evaluators. It was defined on DSASPDMA
        alone, so MSASPDMA — written against the same `prompt_template_data`
        contract, using the same blocks — type-checked clean locally and failed
        CI with six "has no attribute" errors. Prompt access is a BaseDMA
        concern: every evaluator with a template needs it, and the next one
        should inherit it rather than rediscover the omission.
        """
        # getattr, not attribute access: `prompt_template_data` is supplied by
        # subclasses that HAVE a template, and not every DMA does. Declaring it
        # on the base would assert a property this class cannot provide.
        template = getattr(self, "prompt_template_data", None)
        if isinstance(template, PromptCollection):
            return template.get_prompt(key)
        if isinstance(template, dict):
            value = template.get(key)
            return str(value) if isinstance(value, str) else None
        return None

    def _require_prompt_value(self, key: str) -> str:
        """Read a required prompt block, or fail loudly during construction.

        Names the evaluator class in the error so a missing key points at the
        template that lacks it, rather than at whichever base method read it.
        """
        value = self._get_prompt_value(key)
        if value is None:
            raise ValueError(f"{type(self).__name__} prompt template missing required key: {key}")
        return value

    @property
    def thought_language(self) -> str:
        """The language of the thought this evaluator is evaluating right now.

        Never instance state: one evaluator serves every concurrent thought.
        It is the task-local scope its stage method opened with
        :func:`~ciris_engine.logic.utils.localization.in_thought_language`
        (resolved by ``resolve_thought_language``); outside one, the
        deployment default.
        """
        from ciris_engine.logic.utils.localization import current_thought_language

        return current_thought_language()

    @property
    def served_locale(self) -> Optional[str]:
        """Locale of the engine template file this evaluator is reading now, after any fallback to English.

        Recorded on the instruction pieces cut from it, so the manifest says which language each piece was in
        (and lists a missing locale file as a fallback). None when the template is not a loaded collection.
        """
        template = getattr(self, "prompt_template_data", None)
        return template.served_language if isinstance(template, PromptCollection) else None

    def _position_served(self, template_name: str) -> Tuple[str, Optional[str]]:
        """``(pipeline position paragraph, locale it was served in)`` from the engine template (English on the
        fallback branch). Tolerates a substituted loader in tests: a non-string locale reads as unknown."""
        loader: Any = getattr(self, "prompt_loader", None)
        if loader is None:
            return "", None
        served = getattr(loader, "pipeline_position_served", None)
        if served is None:
            return str(loader.pipeline_position(template_name) or ""), None
        try:
            text, locale = served(template_name)
        except (TypeError, ValueError):
            return str(loader.pipeline_position(template_name) or ""), None
        return text, locale if isinstance(locale, str) else None

    def _pipeline_position_locale(self) -> Optional[str]:
        """Locale of the paragraph :meth:`_position_entries` renders: this template's own, else the fallback's.

        Reads the field directly, never through ``_get_prompt_value``: that is the compose dump's recorded seam,
        and a second read there would add a block the prompt does not have.
        """
        own = getattr(getattr(self, "prompt_template_data", None), "pipeline_position", None)
        if isinstance(own, str) and own:
            return self.served_locale
        name = getattr(self, "_prompt_template_name", None)
        if getattr(self, "prompt_loader", None) is None or not isinstance(name, str):
            return None
        try:
            return self._position_served(name)[1]
        except FileNotFoundError:
            return None

    def _position_entries(self) -> List[Tuple[str, str]]:
        """The guide entries that follow ``system_guidance_header``: its pipeline position, then the rest of it.

        #1366 item 12: ``pipeline_position`` is a structural field of the ENGINE template (``prompt_template_data``
        is the loader's collection, which no agent-template override reaches), followed by
        ``system_guidance_header_tail``, so the three render the bytes the one header field did. A locale whose
        copy lacks the paragraph gets the English one; a missing tail adds nothing. Call it right after reading
        the header: the reads are the compose dump's field seam, and it records them in call order.
        """
        position = self._get_prompt_value("pipeline_position") or self._pipeline_position_fallback()
        tail = self._get_prompt_value("system_guidance_header_tail")
        entries: List[Tuple[str, str]] = []
        for key, value in (("pipeline_position", position), ("system_guidance_header_tail", tail)):
            if value:
                entries.append((key, value))
        return entries

    def _pipeline_position_fallback(self) -> Optional[str]:
        """The English ``pipeline_position`` a locale copy lacking the field renders (#1366 item 12).

        A field read of its own, beside ``_get_prompt_value``, so the compose dump records it at a named seam: read
        inline, the fallback paragraph reached the prompt unrecorded and the dump reported it as an unattributed
        ``gap`` between the header and the next field (the am DSASPDMA/MSASPDMA refusal before am translated it).
        """
        loader = getattr(self, "prompt_loader", None)
        name = getattr(self, "_prompt_template_name", None)
        if loader is not None and isinstance(name, str):
            text = loader.pipeline_position(name)
            return str(text) if text else None
        return None

    def __init__(
        self,
        service_registry: ServiceRegistry,
        model_name: Optional[str] = None,
        max_retries: int = 3,
        prompt_overrides: Optional[Union[Dict[str, str], PromptCollection]] = None,
        faculties: Optional[Dict[str, "EpistemicFaculty"]] = None,
        sink: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self.service_registry = service_registry
        self.model_name = model_name
        self.max_retries = max_retries
        self.faculties = faculties or {}
        self.sink = sink

        self.kwargs = kwargs

        self.prompts: Union[Dict[str, str], PromptCollection] = {}
        self._load_prompts(prompt_overrides)

    def _load_prompts(self, overrides: Optional[Union[Dict[str, str], PromptCollection]] = None) -> None:
        """Load prompts from YAML file or use defaults.

        First checks for PROMPT_FILE class attribute, then falls back to
        prompts/<class_name>.yml file in the same directory as the DMA.
        Finally falls back to DEFAULT_PROMPT or DEFAULT_PROMPT_TEMPLATE if defined.
        """
        prompt_file = None
        if hasattr(self.__class__, "PROMPT_FILE"):
            prompt_file = getattr(self.__class__, "PROMPT_FILE")
        else:
            dma_file = Path(self.__class__.__module__.replace(".", "/"))
            prompt_file = dma_file.parent / "prompts" / f"{self.__class__.__name__.lower()}.yml"

        if prompt_file and Path(prompt_file).exists():
            try:
                # If overrides is already a PromptCollection, use it directly
                if isinstance(overrides, PromptCollection):
                    self.prompts = overrides
                    return

                # encoding="utf-8" is REQUIRED, not tidiness. Without it Python
                # uses the locale default, which on Windows is cp1252, and the
                # prompt YAML failed to load entirely:
                #
                #   Failed to load prompts from ...\action_selection_pdma.yml:
                #   'charmap' codec can't decode byte 0x8f in position 7288
                #
                # It is caught and logged as a WARNING below, so the agent then
                # reasoned with fallback prompts and kept running -- a silent
                # behavioural change on one platform, not a crash anyone chases.
                with open(prompt_file, "r", encoding="utf-8") as f:
                    file_prompts = yaml.safe_load(f) or {}

                # Research-override application (#989). This path reads the YAML
                # directly and keeps a plain dict, so it never passed through
                # DMAPromptLoader — which meant thirteen dma_prompt keys were
                # silently unapplied while the loader logged successful
                # replacements for their siblings. A manifest that reports a
                # swap it did not perform is worse than one that cannot swap:
                # the campaign reads a success line and runs the original value.
                #
                # No-op when the research gate is closed (the helper returns the
                # mapping unchanged), so production composition is unaffected —
                # the #972 golden bytes prove it.
                from ciris_engine.logic.dma.prompt_loader import apply_research_overrides_to_mapping

                template_name = Path(prompt_file).stem
                file_prompts = apply_research_overrides_to_mapping(template_name, file_prompts)

                # Support both dict and PromptCollection. Caller-supplied
                # overrides still win over the manifest: they are explicit
                # construction arguments, not experiment configuration.
                if isinstance(overrides, dict):
                    self.prompts = {**file_prompts, **overrides}
                else:
                    self.prompts = file_prompts
                return
            except Exception as e:
                import logging

                logger = logging.getLogger(__name__)
                logger.warning(f"Failed to load prompts from {prompt_file}: {e}")

        # Handle overrides as PromptCollection
        if isinstance(overrides, PromptCollection):
            self.prompts = overrides
            return

        defaults = {}
        if hasattr(self, "DEFAULT_PROMPT"):
            defaults = getattr(self, "DEFAULT_PROMPT")
        elif hasattr(self, "DEFAULT_PROMPT_TEMPLATE"):
            defaults = getattr(self, "DEFAULT_PROMPT_TEMPLATE")

        if isinstance(overrides, dict):
            self.prompts = {**defaults, **overrides}
        else:
            self.prompts = defaults

    def get_accord_mode(self) -> str:
        """Get the accord mode from prompts configuration.

        Returns:
            'full' (default), 'compressed', or 'none'
        """
        if isinstance(self.prompts, PromptCollection):
            return getattr(self.prompts, "accord_mode", "full")
        elif isinstance(self.prompts, dict):
            # Check for accord_header key (legacy) or accord_mode
            accord_value = self.prompts.get("accord_header", self.prompts.get("accord_mode", "full"))
            if isinstance(accord_value, bool):
                # Legacy boolean - True means 'full', False means 'none'
                return "full" if accord_value else "none"
            return str(accord_value) if accord_value else "full"
        return "full"

    async def get_llm_service(self) -> Optional[LLMService]:
        """Return the LLM service for this DMA from the service registry."""
        service = await self.service_registry.get_service(
            handler=self.__class__.__name__,
            service_type=ServiceType.LLM,
        )
        return service

    async def call_llm_structured(
        self,
        messages: List[JSONDict],
        response_model: type,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        thought_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Tuple[Any, ...]:
        """Call LLM via sink for centralized failover, round-robin, and circuit breaker protection.

        Args:
            messages: List of message dictionaries
            response_model: Pydantic model for response
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            thought_id: Optional thought_id for resource tracking
            task_id: Optional task_id for ciris.ai billing (all calls with same task_id share 1 credit)

        Returns:
            Tuple[BaseModel, ResourceUsage]
        """
        if not self.sink:
            # Critical system failure - DMAs cannot function without the multi-service sink
            import logging

            logger = logging.getLogger(__name__)
            logger.critical(
                f"FATAL: No multi-service sink available for {self.__class__.__name__}. System cannot continue."
            )
            raise RuntimeError(
                f"FATAL: No multi-service sink available for {self.__class__.__name__}. DMAs require the sink for all LLM calls. System must shutdown."
            )

        # Use LLM bus for centralized failover, round-robin, and circuit breaker protection
        result = await self.sink.llm.call_llm_structured(
            messages=messages,
            response_model=response_model,
            handler_name=self.__class__.__name__,
            max_tokens=max_tokens,
            temperature=temperature,
            thought_id=thought_id,
            task_id=task_id,
        )

        # The sink returns Optional[tuple] which we need to ensure is a valid tuple
        if result is None:
            raise RuntimeError(f"Multi-service sink returned None for structured LLM call in {self.__class__.__name__}")

        # Ensure result is a tuple (it should be from the type annotation)
        if not isinstance(result, tuple):
            raise RuntimeError(f"Multi-service sink returned non-tuple: {type(result)}")

        # The prompts travel with THIS call's result, derived from THESE messages
        # (schemas/dma/sent_prompts.py). Never stored on the evaluator, which
        # every concurrent thought shares.
        if result:
            attach_sent_prompts(result[0], sent_prompts_from_messages(messages))
        return result

    async def apply_faculties(self, content: str, context: Optional[JSONDict] = None) -> Dict[str, BaseModel]:
        """Apply available epistemic faculties to content.

        Args:
            content: The content to analyze
            context: Optional context for analysis (FacultyContext or dict to convert)

        Returns:
            Dictionary mapping faculty name to evaluation result
        """
        from ciris_engine.schemas.dma.faculty import FacultyContext

        # Use Dict[str, BaseModel] to match return type
        results: Dict[str, BaseModel] = {}

        if not self.faculties:
            return results

        # Convert dict to FacultyContext if needed
        faculty_context: Optional[FacultyContext] = None
        if context is not None:
            if isinstance(context, dict):
                faculty_context = FacultyContext(**context)
            else:
                faculty_context = context

        for name, faculty in self.faculties.items():
            try:
                result = await faculty.analyze(content, faculty_context)
                results[name] = result
            except Exception as e:
                # Log error but don't fail the entire evaluation
                import logging

                logger = logging.getLogger(__name__)
                logger.warning(f"Faculty {name} failed to evaluate: {e}")
                continue

        return results

    def get_algorithm_type(self) -> str:
        """Get the type of decision making algorithm."""
        # Return class name by default
        return self.__class__.__name__

    async def fetch_original_task(self, source_task_id: str, agent_occurrence_id: str = "default") -> Optional[Task]:
        """Fetch the original task from persistence.

        Args:
            source_task_id: The task ID to fetch
            agent_occurrence_id: The occurrence ID for the task

        Returns:
            Task object if found, None otherwise
        """
        try:
            from ciris_engine.logic import persistence

            task = persistence.get_task_by_id(source_task_id, agent_occurrence_id)
            if task is None and agent_occurrence_id != "__shared__":
                # A shared coordination task (WAKEUP_SHARED_*, SHUTDOWN_SHARED_*) lives in
                # the __shared__ namespace while its seed thought is transferred to the
                # occurrence that runs it -- the same fallback as envelope_reader.py.
                task = persistence.get_task_by_id(source_task_id, "__shared__")
            if task:
                logger.debug(f"[DMA] Fetched original task: {source_task_id}")
            else:
                logger.warning(f"[DMA] Task {source_task_id} not found in persistence")
            return task
        except Exception as e:
            logger.error(f"[DMA] Failed to fetch task {source_task_id}: {e}")
            return None

    def _verified_sender_block(self, task: Optional[Task], thought: Any = None) -> str:
        """The VERIFIED SENDER block in this DMA's language; "" when there is none (#1366 item 5).

        The sender of the message the THOUGHT answers when it carries one (a
        message coalesced onto the task), else the task creator's.
        """
        from ciris_engine.logic.formatters.verified_sender import verified_sender_block_of

        loader = getattr(self, "prompt_loader", None)
        language = getattr(loader, "language", None)
        return verified_sender_block_of(thought, task, language=language if isinstance(language, str) else None)

    def format_task_context(
        self,
        task: Optional[Task],
        thought_depth: int = 0,
        thought: Any = None,
        include_sender: bool = True,
        shows_record: bool = False,
    ) -> str:
        """Format task context for inclusion in DMA prompts.

        Args:
            task: The original Task object (or None if not found)
            thought_depth: Current thought depth (0=initial, >0=follow-up)
            include_sender: False leaves out the VERIFIED SENDER block (a stage the policy shows no
                ``sender_identity``, e.g. PDMA)
            shows_record: the stage is shown the engine's action record (IDMA), so the follow-up line points at it

        Returns:
            Formatted string with task context for the prompt
        """
        if not task:
            return "(Original task not available)"

        parts = []
        parts.append(f'Task: "{task.description}"')
        parts.append(f"Task ID: {task.task_id}")

        if hasattr(task, "status") and task.status:
            parts.append(f"Status: {task.status}")

        # Include parent task context if available (for subtasks)
        if task.context and task.context.parent_task_id:
            parts.append(f"Parent Task ID: {task.context.parent_task_id}")

        # The sender as authentication verified it, apart from the message
        # text (#1366 item 5). Empty when the task carries no verified sender.
        sender_block = self._verified_sender_block(task, thought) if include_sender else ""
        if sender_block:
            parts.append("")
            parts.append(sender_block)

        # Where this thought stands, as an engine fact (RATCHET split_prompts.yaml variants first_thought and
        # follow_up): nothing has run yet, or the action that ran last. It replaces "FOLLOW-THROUGH REQUIRED ...
        # continues toward completing the original task", which asked every evaluator to push the task on.
        # segmenting.task_context_segments cuts it off the task's text as an instruction.
        from ciris_engine.logic.infrastructure.handlers.action_record import last_action_for_task
        from ciris_engine.logic.prompt_assembly.variant_lines import progress_line

        last = last_action_for_task(task.task_id, getattr(task, "agent_occurrence_id", None) or "default")
        parts.append("")
        parts.append(progress_line(thought_depth, last, shows_record=shows_record))

        return "\n".join(parts)

    @staticmethod
    def build_multimodal_content(
        text: str,
        images: List[ImageContent],
    ) -> Union[str, List[Dict[str, Any]]]:
        """
        Build content for an LLM message, supporting both text-only and multimodal.

        If no images are provided, returns the text string directly.
        If images are provided, returns a list of serialized content block dicts.

        Args:
            text: Text content of the message
            images: List of ImageContent objects (can be empty)

        Returns:
            Either a string (text-only) or List[Dict] (multimodal content blocks)
        """
        if not images:
            return text

        # Build content blocks for multimodal message and serialize to dicts
        # This ensures JSON serialization works when sent to LLM APIs
        content: List[Dict[str, Any]] = [TextContentBlock(text=text).model_dump()]

        for img in images:
            image_block = ImageContentBlock(image_url=ImageURLDetail(url=img.to_data_url()))
            content.append(image_block.model_dump())

        return content

    def build_user_message(
        self,
        text: str,
        images: Optional[List[ImageContent]] = None,
    ) -> JSONDict:
        """
        Build a user message dict for LLM calls, with optional multimodal support.

        Args:
            text: Text content of the message
            images: Optional list of ImageContent objects

        Returns:
            Message dict with role and content (text or multimodal)
        """
        content = self.build_multimodal_content(text, images or [])
        return {"role": "user", "content": content}

    @abstractmethod
    async def evaluate(self, *args: Any, **kwargs: Any) -> BaseModel:
        """Execute DMA evaluation and return a pydantic model.

        Note: This maintains the old signature for backward compatibility.
        New DMAs should use the typed interface methods.
        """
        raise NotImplementedError
