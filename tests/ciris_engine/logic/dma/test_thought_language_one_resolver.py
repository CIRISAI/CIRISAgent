"""One language per thought, from the message to every stage (#1366 follow-up).

RATCHET's context-map runs sent API messages with ``context.metadata.language =
"am"``. The consciences rendered Amharic; the DMAs rendered English (0 Ethiopic
characters out of 18,410 in the PDMA stage instruction). The thought carried the
language (the task's ``preferred_language``, inherited onto the thought's
context), but the DMAs looked for it on ``ProcessingQueueItem.preferred_language``
(no such field) and in a ``ProcessingThoughtContext`` (which keeps the task on
``initial_task_context``), so they fell to the user's profile -- whose
``preferred_language`` defaults to "en". The consciences read the thought's
inner context and got "am".

Every stage now resolves through ``resolve_thought_language``. These tests drive
a thought built the way the observer builds one from an API message whose
metadata says "am", for a user whose profile says "en", with the deployment
default "en" -- and assert each stage's own template text is Amharic. The
accord, language guidance, prohibition guidance and crisis resources are pinned
to ASCII sentinels (the polyglot accord always carries Ethiopic, which would make
the check vacuous), so any Ethiopic left can only come from the stage's template.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple
from unittest.mock import AsyncMock, Mock

import pytest

from ciris_engine.logic.adapters.base_observer import _resolve_observer_task_language
from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem
from ciris_engine.logic.utils.localization import (
    get_preferred_language,
    resolve_thought_language,
    thought_language_scope,
)
from ciris_engine.logic.utils.task_thought_factory import create_seed_thought_for_task, create_task
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.context.prompt_provenance import PromptStage
from ciris_engine.schemas.dma.results import CSDMAResult, DSDMAResult, EthicalDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType, TaskStatus
from ciris_engine.schemas.runtime.messages import IncomingMessage
from ciris_engine.schemas.runtime.models import Task
from ciris_engine.schemas.runtime.processing_context import ProcessingThoughtContext
from ciris_engine.schemas.runtime.system_context import SystemSnapshot, UserProfile
from ciris_engine.schemas.types import JSONDict
from tests.ciris_engine.logic.dma.compose_golden import (
    deterministic_prompt_environment,
    make_csdma_result,
    make_dsdma_result,
    make_ethical_result,
    pin_aspdma_context_builder,
)


# English templates carry a few Ethiopic characters of their own (PDMA's polyglot heading "ህሊና"); an am
# template carries thousands. A stage counts as rendered in Amharic only above this floor.
_AM_SYSTEM_FLOOR = 100


def _ethiopic(text: str) -> int:
    return sum(1 for ch in text if "ሀ" <= ch <= "፿")


def _text(messages: List[JSONDict], role: str) -> str:
    parts: List[str] = []
    for message in messages:
        if message.get("role") != role:
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return "\n".join(parts)


def _snapshot() -> SystemSnapshot:
    """The QA user's profile says "en" (the UserProfile default) -- the message's "am" must win."""
    return SystemSnapshot(
        agent_identity={"agent_id": "lang_agent", "description": "Localization fixture", "role": "Fixture"},
        channel_id="api_lang",
        agent_version="0.0.0-lang",
        system_counts={"total_tasks": 1, "total_thoughts": 1, "pending_tasks": 0, "pending_thoughts": 0},
        user_profiles=[
            UserProfile(user_id="qa_user", display_name="QA", created_at=datetime.now(timezone.utc))
        ],
    )


def _thought_from_message(language: str, tag: str = "lang") -> Tuple[Task, ProcessingQueueItem]:
    """Task + seed thought exactly as the observer builds them from an API message."""
    msg = IncomingMessage(
        message_id=f"msg-{tag}",
        author_id="qa_user",
        author_name="QA",
        content="What should I know about the weather today?",
        channel_id="api_lang",
        preferred_language=language,  # the API route's context.metadata.language
    )
    task = create_task(
        description=f"Respond to message from QA in #api_lang: '{msg.content}'",
        channel_id="api_lang",
        agent_occurrence_id="default",
        correlation_id=msg.message_id,
        status=TaskStatus.ACTIVE,
        task_id=f"task-{tag}",
        user_id="qa_user",
        preferred_language=_resolve_observer_task_language(msg),
    )
    thought = create_seed_thought_for_task(task=task)
    return task, ProcessingQueueItem.from_thought(thought, task_images=[])


def _processing_context(task: Task) -> ProcessingThoughtContext:
    """What ContextBuilder.build_thought_context hands every DMA."""
    snapshot = _snapshot()
    return ProcessingThoughtContext(
        system_snapshot=snapshot,
        user_profiles={p.user_id: p for p in snapshot.user_profiles},
        initial_task_context=task.context,
    )


def _recording_llm(captured: Dict[str, Any], result: Any) -> AsyncMock:
    async def _record(**kwargs: Any) -> Tuple[Any, Any]:
        captured["messages"] = kwargs["messages"]
        return (result, None)

    return AsyncMock(side_effect=_record)


async def _pdma(task: Task, item: ProcessingQueueItem, evaluator: Any = None) -> List[JSONDict]:
    from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator

    dma = evaluator or EthicalPDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.fetch_original_task = AsyncMock(return_value=task)
    dma.call_llm_structured = _recording_llm(captured, make_ethical_result())
    await dma.evaluate(item, _processing_context(task))
    return captured["messages"]  # type: ignore[no-any-return]


async def _csdma(task: Task, item: ProcessingQueueItem) -> List[JSONDict]:
    from ciris_engine.logic.dma.csdma import CSDMAEvaluator

    dma = CSDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.fetch_original_task = AsyncMock(return_value=task)
    dma.call_llm_structured = _recording_llm(captured, make_csdma_result())
    await dma.evaluate(item, _processing_context(task))
    return captured["messages"]  # type: ignore[no-any-return]


async def _idma(task: Task, item: ProcessingQueueItem) -> List[JSONDict]:
    from ciris_engine.logic.dma.idma import IDMAEvaluator
    from ciris_engine.schemas.dma.results import IDMAResult

    dma = IDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.fetch_original_task = AsyncMock(return_value=task)
    dma.call_llm_structured = _recording_llm(
        captured, IDMAResult(rule_outcome="none", change_standing="none", reasoning="ok")
    )
    await dma.evaluate(item, _processing_context(task))  # IDMA is shown no other evaluator's output
    return captured["messages"]  # type: ignore[no-any-return]


async def _dsdma(task: Task, item: ProcessingQueueItem) -> List[JSONDict]:
    from ciris_engine.logic.dma.dsdma_base import BaseDSDMA
    from ciris_engine.schemas.processors.dma import DMAMetadata

    dma = BaseDSDMA(domain_name="lang_domain", service_registry=Mock(), domain_specific_knowledge={})
    captured: Dict[str, Any] = {}
    dma.fetch_original_task = AsyncMock(return_value=task)
    dma.call_llm_structured = _recording_llm(captured, make_dsdma_result())
    # DSDMA's no-DMAInputData path reads the snapshot off the thought's initial context.
    initial = item.initial_context.model_dump() if hasattr(item.initial_context, "model_dump") else {}
    dsdma_item = item.model_copy(update={"initial_context": {**initial, "system_snapshot": _snapshot().model_dump()}})
    await dma.evaluate(dsdma_item, DMAMetadata())
    return captured["messages"]  # type: ignore[no-any-return]


async def _aspdma(task: Task, item: ProcessingQueueItem) -> List[JSONDict]:
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator
    from ciris_engine.schemas.dma.results import ASPDMALLMResult

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    pin_aspdma_context_builder(dma)
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(
        captured, ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="ok", speak_content="ok")
    )
    await dma.evaluate(_aspdma_inputs(task, item))
    return captured["messages"]  # type: ignore[no-any-return]


def _aspdma_inputs(task: Task, item: ProcessingQueueItem) -> Any:
    from ciris_engine.schemas.dma.faculty import EnhancedDMAInputs

    return EnhancedDMAInputs(
        original_thought=item,
        processing_context=_processing_context(task),
        ethical_pdma_result=make_ethical_result(),
        csdma_result=make_csdma_result(),
        dsdma_result=make_dsdma_result(),
        permitted_actions=[HandlerActionType.SPEAK, HandlerActionType.PONDER, HandlerActionType.TASK_COMPLETE],
    )


STAGES = {"pdma": _pdma, "csdma": _csdma, "dsdma": _dsdma, "idma": _idma, "aspdma": _aspdma}


#: PDMA and IDMA are ONE file for every locale (``UNIVERSAL_DMA_PROMPTS``; Eric, 2026-12-04: "PDMA universal IDMA
#: english only ... drafter and second passes localized"): stage name -> its template. CSDMA and DSDMA are not called
#: and joined them the same day, when their 56 locale copies were removed. Every other stage is localized.
UNIVERSAL_STAGES = {"pdma": "pdma_ethical", "idma": "idma", "csdma": "csdma_common_sense", "dsdma": "dsdma_base"}


def test_the_universal_stages_are_the_loaders() -> None:
    from ciris_engine.logic.dma.prompt_loader import UNIVERSAL_DMA_PROMPTS

    assert set(UNIVERSAL_STAGES.values()) == set(UNIVERSAL_DMA_PROMPTS)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", sorted(set(STAGES) - set(UNIVERSAL_STAGES)))
async def test_message_language_reaches_every_localized_dma(stage: str) -> None:
    """Message metadata "am", profile "en", deployment default "en": the stage renders its am template."""
    with deterministic_prompt_environment():
        assert get_preferred_language() == "en"
        task, item = _thought_from_message("am")
        messages = await STAGES[stage](task, item)
    system = _text(messages, "system")
    assert _ethiopic(system) > _AM_SYSTEM_FLOOR, f"{stage}: system prompt rendered without the am template"
    user = _text(messages, "user")
    assert _ethiopic(user) > 0, f"{stage}: user prompt rendered without the am template"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", sorted(UNIVERSAL_STAGES))
async def test_a_universal_dma_renders_its_one_template_for_an_am_thought(stage: str) -> None:
    """A universal stage has no am template: an am thought is rendered from the one base file, as an en thought is."""
    from ciris_engine.logic.dma.prompt_loader import UNIVERSAL_DMA_PROMPTS, DMAPromptLoader

    template = UNIVERSAL_STAGES[stage]
    am = DMAPromptLoader(language="am")
    assert not (am.localized_dir / f"{template}.yml").exists()
    served = am.load_prompt_template(template)
    assert served.served_language == UNIVERSAL_DMA_PROMPTS[template]
    position = am.pipeline_position(template)
    assert position and position == DMAPromptLoader(language="en").pipeline_position(template)

    with deterministic_prompt_environment():
        task, item = _thought_from_message("am")
        am_system = _text(await STAGES[stage](task, item), "system")
        task, item = _thought_from_message("en", "en")
        en_system = _text(await STAGES[stage](task, item), "system")
    # The base file's own paragraph ...
    assert position in am_system and position in en_system
    # ... and its own instructions: every line of the base template the en thought's prompt carries, the am
    # thought's carries too. (What differs between the two prompts is rendered around the template: the sender's
    # lines and the record, which follow the thought's language.)
    template_lines = [
        line.strip()
        for field in ("system_guidance_header", "system_guidance_header_tail")
        for line in (getattr(served, field, None) or "").splitlines()
        if len(line.strip()) > 20 and "{" not in line
    ]
    carried = [line for line in template_lines if line in en_system]
    assert len(carried) >= 5, f"{stage}: the en prompt carries too little of {template}.yml to compare"
    assert [line for line in carried if line not in am_system] == []


#: The three conscience shards (FSD/CONSCIENCE_THREE_SHARDS.md): name in conscience_golden.shard_classes().
CONSCIENCES = ("voice", "governance", "fidelity")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CONSCIENCES)
async def test_message_language_reaches_every_conscience(name: str) -> None:
    """Every shard resolves the thought's language with the DMAs' one resolver, and renders every call for it.

    IRIS-V is one polyglot prompt and IRIS-G engine English (one file for every locale), and IRIS-F's am copy is
    the lane's English seed until translated, so the check is the resolved language each call was assembled for,
    plus IRIS-V's locale slot, not Ethiopic template text.
    """
    from tests.ciris_engine.logic.conscience import conscience_golden as kg

    calls: List[Dict[str, Any]] = []
    with deterministic_prompt_environment():
        task, item = _thought_from_message("am")
        shard = kg.make_shard(kg.shard_classes()[name], calls, None)
        del shard._resolve_language  # the real resolver, not the golden harness's English pin
        context = ConscienceCheckContext(thought=item, task=task, system_snapshot=_snapshot())
        assert shard._resolve_language(context) == "am"
        await shard.check(kg.make_action(), context)
    assert calls, f"{name}: no model call"
    for call in calls:
        assert call["manifest"] is not None and call["manifest"].language == "am", (name, call["handler"])
    if name == "voice":
        (call,) = calls
        user = "\n".join(str(m.content) for m in call["messages"] if m.role == "user")
        assert "User's preferred locale: am" in user


def test_profile_en_and_message_am_resolve_am() -> None:
    """The explicit per-message choice outranks the stored profile: it is the user's latest word."""
    task, item = _thought_from_message("am")
    context = _processing_context(task)
    assert context.system_snapshot.user_profiles[0].preferred_language == "en"
    assert resolve_thought_language(item, context) == "am"
    # Through the context alone too (the ProcessingThoughtContext keeps the task on initial_task_context).
    assert resolve_thought_language(None, context) == "am"


@pytest.mark.asyncio
async def test_concurrent_thoughts_in_different_languages_do_not_bleed() -> None:
    """One shared drafter, an am and an es thought interleaved across awaits.

    The drafter (ASPDMA) is the stage to ask this of: its template is localized. PDMA's and IDMA's are one file for
    every locale, so two languages' prompts for them have no template text to tell apart.
    """
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator
    from ciris_engine.logic.dma.prompt_loader import DMAPromptLoader
    from ciris_engine.schemas.dma.results import ASPDMALLMResult

    def template_lines(language: str) -> set:
        template = DMAPromptLoader(language=language).load_prompt_template("action_selection_pdma")
        assert template.served_language == language
        return {
            line.strip()
            for value in template.model_dump().values()
            if isinstance(value, str)
            for line in value.splitlines()
            if len(line.strip()) > 20 and "{" not in line
        }

    # The lines only each locale's own drafter template carries (not the other locale's, not the English one's).
    am_only = template_lines("am") - template_lines("es") - template_lines("en")
    es_only = template_lines("es") - template_lines("am") - template_lines("en")

    with deterministic_prompt_environment():
        registry = Mock()
        registry.get_services_by_type.return_value = []
        dma = ActionSelectionPDMAEvaluator(service_registry=registry)
        pin_aspdma_context_builder(dma)
        am_task, am_item = _thought_from_message("am", "am")
        es_task, es_item = _thought_from_message("es", "es")
        gate = asyncio.Event()
        captured: Dict[str, List[JSONDict]] = {}

        async def pre_cache(thought: Any) -> int:
            # Awaited inside each thought's language scope, before its prompt is composed.
            if thought.thought_id == am_item.thought_id:
                await gate.wait()  # the am thought resumes only after the es thought has composed
            return 0

        async def record(**kwargs: Any) -> Tuple[Any, Any]:
            captured[kwargs["thought_id"]] = kwargs["messages"]
            if kwargs["thought_id"] == es_item.thought_id:
                gate.set()
                await asyncio.sleep(0)  # still in flight while the am thought composes
            return (ASPDMALLMResult(selected_action=HandlerActionType.SPEAK, reasoning="ok", speak_content="ok"), None)

        dma.context_builder.pre_cache_context = pre_cache
        dma.call_llm_structured = AsyncMock(side_effect=record)  # type: ignore[method-assign]
        await asyncio.gather(
            dma.evaluate(_aspdma_inputs(am_task, am_item)),
            dma.evaluate(_aspdma_inputs(es_task, es_item)),
        )

    am_system = _text(captured[am_item.thought_id], "system")
    es_system = _text(captured[es_item.thought_id], "system")
    assert len([line for line in am_only if line in am_system]) >= 3, "the am prompt lacks the am template"
    assert len([line for line in es_only if line in es_system]) >= 3, "the es prompt lacks the es template"
    assert [line for line in es_only if line in am_system] == []
    assert [line for line in am_only if line in es_system] == []
    assert _ethiopic(am_system) > _AM_SYSTEM_FLOOR > _ethiopic(es_system)
    assert dma.thought_language == get_preferred_language(), "the evaluator kept a thought's language"


@pytest.mark.asyncio
async def test_language_scope_is_task_local() -> None:
    """Two concurrent scopes across awaits each read only their own language."""
    seen: Dict[str, List[str]] = {"am": [], "es": []}

    async def stage(language: str) -> None:
        from ciris_engine.logic.utils.localization import current_thought_language

        with thought_language_scope(language):
            for _ in range(3):
                await asyncio.sleep(0)
                seen[language].append(current_thought_language())

    await asyncio.gather(stage("am"), stage("es"))
    assert seen == {"am": ["am"] * 3, "es": ["es"] * 3}
