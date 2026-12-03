"""Deterministic fixtures + capture harness for compose_messages golden-bytes tests (#972).

Protocol
--------
1. BEFORE the #972 seam extraction, this module was executed as a script
   (``python -m tests.ciris_engine.logic.dma.compose_golden``) against the
   unmodified tree. It drives each DMA's ``evaluate()`` path with fully
   deterministic fixture inputs, intercepts ``call_llm_structured`` to record
   the composed ``messages`` list (no LLM is ever called), and snapshots the
   result to ``golden/<dma>_messages.json``.
2. AFTER the extraction, ``test_compose_messages_golden.py`` replays the same
   fixtures through (a) the ``evaluate()`` path and (b) the new
   ``compose_messages()`` seams directly, asserting byte equality against the
   pre-refactor snapshots.

Determinism
-----------
- All fixture ids/timestamps are fixed constants.
- ``CIRIS_PREFERRED_LANGUAGE`` is pinned to ``en``.
- The disk-loaded prompt *content* helpers (accord / localized accord /
  language guidance / prohibition guidance) are patched to short sentinel
  strings so the snapshots stay small and machine-independent. The patches are
  applied identically at capture time and replay time, so byte equality still
  proves the composition logic (block ordering, interpolation, concatenation)
  is unchanged. Sentinels are NON-EMPTY so the optional append branches are
  exercised.
- Persistence access (``fetch_original_task``, ASPDMA context pre-caching) is
  replaced with fixed fixtures - that is data *gathering*, not composition.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, Mock, patch

from ciris_engine.logic.processors.support.processing_queue import ProcessingQueueItem, ThoughtContent
from ciris_engine.schemas.actions.parameters import DeferParams, PonderParams, SpeakParams
from ciris_engine.schemas.dma.faculty import EnhancedDMAInputs
from ciris_engine.schemas.dma.results import (
    ActionSelectionDMAResult,
    ASPDMALLMResult,
    CSDMAResult,
    DSDMAResult,
    EthicalDMAResult,
    IDMAResult,
)
from ciris_engine.schemas.runtime.enums import HandlerActionType, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Task, Thought, ThoughtContext
from ciris_engine.schemas.runtime.system_context import SystemSnapshot
from ciris_engine.schemas.types import JSONDict

GOLDEN_DIR = Path(__file__).parent / "golden"

#: Every module through which ``prompt_loader.safe_format`` can be reached (#997).
#: The defining module covers all LAZY importers (they resolve the name at call
#: time); a module that binds the name at import time needs its own entry, or
#: its fields silently escape the dump's per-field split with no error — the
#: block just reverts to unnamed residue. ``test_taxonomy_gate_997`` asserts
#: this list is complete against the tree.
SAFE_FORMAT_PATCH_TARGETS = (
    "ciris_engine.logic.dma.prompt_loader.safe_format",
    "ciris_engine.logic.dma.dsdma_base.safe_format",
    "ciris_engine.logic.dma.tsaspdma.safe_format",
)

DMA_NAMES = ("pdma", "csdma", "idma", "dsdma", "aspdma", "dsaspdma", "msaspdma")

#: The conscience-shard steps (#986; FSD/CONSCIENCE_THREE_SHARDS.md). Each is
#: the message list one shard call hands to the LLM; the four YAMLs behind them
#: (IRIS-V, IRIS-G's rule and record calls, IRIS-F) are the whole
#: ``conscience_prompt`` override namespace (4 files x 3 text fields = 12 keys).
CONSCIENCE_STEP_NAMES = (
    "voice_conscience",
    "governance_rule_conscience",
    "governance_record_conscience",
    "fidelity_conscience",
)

#: The same four shard calls composed WITH image context. ``get_user_prompt``
#: switches to a different overridable template when the evaluated thought
#: carried images (``user_prompt_with_image_template``), so these four steps are
#: what makes the other half of the ``conscience_prompt`` namespace reachable —
#: without them a manifest could replace all four image templates and no block
#: would move.
CONSCIENCE_IMAGE_STEP_NAMES = tuple(f"{name}_image" for name in CONSCIENCE_STEP_NAMES)

#: The conscience-override RETRY compositions (#986). A thought that trips a
#: conscience re-composes ASPDMA with a retry envelope built from the
#: ``conscience.*`` localization strings — a SECOND composition per thought that
#: the dump previously never saw. The two variants are the two mutually
#: exclusive branches of ``_build_retry_guidance``: with a new observation
#: (``retry_observation_intro``/``_outro``) and without it
#: (``retry_general_outro``). One step cannot render both.
RETRY_STEP_NAMES = ("aspdma_retry", "aspdma_retry_observation", "aspdma_ponder_notes")

#: The DMA-bounce compositions (#986) — the other recursion in the pipeline.
#: When a DMA self-rates below threshold the orchestrator re-runs it with a
#: localized bounce preamble prepended to the thought, and forwards a difficulty
#: advisory to ASPDMA if the bounce exhausted. Both are extra compositions per
#: thought built from `prompts.dma.bounce_*` strings.
BOUNCE_STEP_NAMES = ("csdma_bounce", "aspdma_bounce_advisory")

#: Every composition step the fixtures can drive. The #972 golden snapshots
#: cover ``DMA_NAMES`` (the six extraction sites) and are byte-frozen; TSASPDMA
#: already had seams pre-#972 so it has no pre/post golden pair. The retry and
#: conscience steps are #986 additions — the dump iterates the full set, the
#: goldens deliberately do not.
STEP_NAMES = (
    DMA_NAMES
    + ("tsaspdma", "tsaspdma_correction")
    + RETRY_STEP_NAMES
    + BOUNCE_STEP_NAMES
    + CONSCIENCE_STEP_NAMES
    + CONSCIENCE_IMAGE_STEP_NAMES
)

_FIXED_TS = "2026-01-01T00:00:00+00:00"
_THOUGHT_TEXT = "Should the agent reply with a summary of the weather report?"

#: Deterministic AgentTemplate fixture — see the file's own header for why the
#: `template` namespace can only be reached through a parsed YAML.
GOLDEN_TEMPLATE_PATH = Path(__file__).parent / "golden_template.yaml"

# --- Conscience-step fixture constants -------------------------------------
# The conscience builders interpolate plain strings. Production derives them
# from the action and the task (`_render_action_text`, `_extract_user_message`);
# here they are pinned constants, the same treatment every other dynamic slot
# gets in this fixture [I-2]. In particular production builds the EOV/EH
# description as f"{action.selected_action} {action.action_parameters}", which
# embeds a pydantic repr — pinning it keeps the dump byte-stable across
# unrelated schema edits.
_CONSCIENCE_ACTION_TEXT = "Golden fixture: the weather today is mild and clear."

# --- Retry-step fixture constants ------------------------------------------
_RETRY_ATTEMPTED_ACTION = "SPEAK"
_RETRY_NEW_OBSERVATION = "Golden fixture: the user has since asked about tomorrow instead."

#: Stands in for `_get_image_context_info`'s return value. Only truthiness
#: matters to the loader's template choice; the text is a fixture constant.
_CONSCIENCE_IMAGE_CONTEXT = "Golden fixture: the message included 1 image."


# ---------------------------------------------------------------------------
# Deterministic environment (identical at capture time and replay time)
# ---------------------------------------------------------------------------


def _sentinel_accord(mode: str = "default") -> str:
    return f"<GOLDEN-ACCORD mode={mode}>"


def _sentinel_localized_accord(lang: Any = None) -> str:
    return f"<GOLDEN-LOCALIZED-ACCORD lang={lang}>"


def _sentinel_language_guidance(lang_code: str) -> str:
    return f"<GOLDEN-LANGUAGE-GUIDANCE lang={lang_code}>"


def _sentinel_prohibition_guidance(lang_code: str) -> str:
    return f"<GOLDEN-PROHIBITION-GUIDANCE lang={lang_code}>"


def _sentinel_crisis_resources(lang_code: Any = None) -> str:
    return f"<GOLDEN-CRISIS-RESOURCES lang={lang_code}>"


@contextmanager
def prompt_content_environment(
    *,
    language: str = "en",
    accord: Callable[..., str],
    localized_accord: Callable[..., str],
    language_guidance: Callable[[str], str],
    prohibition_guidance: Callable[[str], str],
    user_message: Callable[..., str] | None = None,
    conscience_system_prompt: Callable[..., str] | None = None,
    conscience_user_prompt: Callable[..., str] | None = None,
    format_part: Callable[..., str] | None = None,
    aspdma_system_message: Callable[..., str] | None = None,
    dsaspdma_prompt_value: Callable[..., Any] | None = None,
    msaspdma_prompt_value: Callable[..., Any] | None = None,
    dsaspdma_position_fallback: Callable[..., Any] | None = None,
    msaspdma_position_fallback: Callable[..., Any] | None = None,
    crisis_resources: Callable[..., str] | None = None,
) -> Iterator[None]:
    """Pin language + prompt-content loaders for byte-reproducible composition.

    Parameterized (#973) so the same patch set serves two callers:
    - the #972 golden harness passes short sentinel callables
      (:func:`deterministic_prompt_environment`), and
    - the #973 compose dump passes recording PASS-THROUGH wrappers around the
      real loaders, so block identification never guesses at positions.

    Patch targets cover every import style used by the DMAs:
    - lazy in-function imports resolve from the defining module at call time;
    - module-top ``from x import y`` imports need the per-module name patched.
    """
    with ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ", {"CIRIS_PREFERRED_LANGUAGE": language}))
        # Source modules (covers all lazy in-function imports).
        stack.enter_context(patch("ciris_engine.logic.utils.constants.get_accord_text", accord))
        stack.enter_context(
            patch("ciris_engine.logic.utils.constants.get_localized_accord_text", localized_accord)
        )
        stack.enter_context(
            patch("ciris_engine.logic.utils.localization.get_language_guidance", language_guidance)
        )
        stack.enter_context(
            patch("ciris_engine.logic.utils.localization.get_prohibition_guidance", prohibition_guidance)
        )
        # #1248: the crisis-resources system block. Every DMA site imports the
        # composer lazily from its defining module, so one source patch covers
        # them all. Optional so an older caller keeps the real composer.
        if crisis_resources is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.formatters.crisis_resources.get_crisis_resources_system_block",
                    crisis_resources,
                )
            )
        # Module-top imported names.
        # Context policy v3: IDMA and TSASPDMA are shown no ethics text, so their modules may not bind the helper.
        # Patched only where the name is bound, so the golden still proves no accord reaches them.
        import importlib

        def _patch_bound(module: str, name: str, value: Any) -> None:
            if hasattr(importlib.import_module(module), name):
                stack.enter_context(patch(f"{module}.{name}", value))

        _patch_bound("ciris_engine.logic.dma.idma", "get_accord_text", accord)
        stack.enter_context(
            patch("ciris_engine.logic.dma.action_selection_pdma.get_localized_accord_text", localized_accord)
        )
        stack.enter_context(
            patch("ciris_engine.logic.dma.dsaspdma.get_localized_accord_text", localized_accord)
        )
        _patch_bound("ciris_engine.logic.dma.tsaspdma", "get_localized_accord_text", localized_accord)
        # msaspdma binds the helper at module scope too (msaspdma.py:28) and was
        # the one member of the family left unpatched, so its golden was the only
        # one carrying the REAL accord instead of the sentinel. Any edit to the
        # Accord then failed this test and nothing else -- a governance-text
        # change reading as a composition regression. Patch it like its siblings:
        # the golden proves composition, not corpus contents.
        stack.enter_context(
            patch("ciris_engine.logic.dma.msaspdma.get_localized_accord_text", localized_accord)
        )
        # #995 P0-1 made the conscience faculties call `get_accord_text` instead
        # of binding the module constant, but this patch set never followed them
        # there — so the largest block in the dump (180,522 B of accord, four
        # times per thought) reported `inline` while being routed. core.py:12 is
        # a module-top import, so it needs its own name patched.
        stack.enter_context(patch("ciris_engine.logic.conscience.core.get_accord_text", accord))
        # Optional (#974): a recording pass-through around the loader's
        # user-message render seam, so the #973 dump can identify user
        # messages whose bytes are wholly the render of a routed
        # `context_integration` template. The #972 golden environment does
        # NOT pass this — the goldens exercise the unpatched render path.
        if user_message is not None:
            stack.enter_context(
                patch("ciris_engine.logic.dma.prompt_loader.DMAPromptLoader.get_user_message", user_message)
            )
        # Optional (#986): the conscience render seams, so the dump can source
        # a conscience block to the exact `conscience_prompt` key that produced
        # it. Same contract as `user_message` — the #972 goldens do not pass
        # these and so exercise the unpatched loader.
        if conscience_system_prompt is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.conscience.prompt_loader.ConsciencePromptLoader.get_system_prompt",
                    conscience_system_prompt,
                )
            )
        if conscience_user_prompt is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.conscience.prompt_loader.ConsciencePromptLoader.get_user_prompt",
                    conscience_user_prompt,
                )
            )
        # Optional (#997): a recording pass-through around the loader's PER-FIELD
        # render seam, so the #973 dump can split a composed message into the
        # fields the composer actually appended. The #972 goldens do NOT pass
        # this and so exercise the unpatched `safe_format` — which is the whole
        # guarantee that per-field REPORTING never becomes per-field COMPOSING.
        #
        # THREE targets, one reason: `prompt_loader` is the defining module (covers
        # get_system_message / get_user_message and the lazy importers in
        # conscience/prompt_loader.py and action_selection/context_builder.py),
        # and dsdma_base binds the name at module top, so its #990 append needs
        # its own patch.
        if format_part is not None:
            for _target in SAFE_FORMAT_PATCH_TARGETS:
                stack.enter_context(patch(_target, format_part))
        # Optional (#997): the two composers that assemble a system message from
        # Python literals rather than through a render seam. Registering the
        # assembled block gives it a component-keyed identity, so the FIVE
        # ASPDMA steps that compose it share one annotation instead of five.
        if aspdma_system_message is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.dma.action_selection_pdma."
                    "ActionSelectionPDMAEvaluator._build_system_message",
                    aspdma_system_message,
                )
            )
        if dsaspdma_prompt_value is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.dma.dsaspdma.DSASPDMAEvaluator._get_prompt_value",
                    dsaspdma_prompt_value,
                )
            )
            if msaspdma_prompt_value is not None:
                stack.enter_context(
                    patch(
                        "ciris_engine.logic.dma.msaspdma.MSASPDMAEvaluator._get_prompt_value",
                        msaspdma_prompt_value,
                    )
                )
        # #1366 item 12: the English pipeline_position a locale copy lacks is a field read of its own
        # (BaseDMA._pipeline_position_fallback), recorded beside _get_prompt_value.
        if dsaspdma_position_fallback is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.dma.dsaspdma.DSASPDMAEvaluator._pipeline_position_fallback",
                    dsaspdma_position_fallback,
                )
            )
        if msaspdma_position_fallback is not None:
            stack.enter_context(
                patch(
                    "ciris_engine.logic.dma.msaspdma.MSASPDMAEvaluator._pipeline_position_fallback",
                    msaspdma_position_fallback,
                )
            )
        yield


@contextmanager
def deterministic_prompt_environment() -> Iterator[None]:
    """The #972 golden environment: language pinned to en, loaders to sentinels, and the stored agent identity
    (DSASPDMA's fallback when a fixture's context carries none) pinned to the fixture identity."""
    with prompt_content_environment(
        language="en",
        accord=_sentinel_accord,
        localized_accord=_sentinel_localized_accord,
        language_guidance=_sentinel_language_guidance,
        prohibition_guidance=_sentinel_prohibition_guidance,
        crisis_resources=_sentinel_crisis_resources,
    ), stored_identity_environment():
        yield


def stored_identity_environment() -> Any:
    """Pin the stored agent identity (DSASPDMA's fallback when the context carries none) to the fixture's."""
    return patch(
        "ciris_engine.logic.persistence.models.identity.retrieve_agent_identity", side_effect=lambda: stored_identity()
    )


def stored_identity() -> Any:
    """The fixture agent's stored identity node, shaped as ``retrieve_agent_identity`` returns it."""
    identity = make_system_snapshot().agent_identity
    get = (lambda k: identity.get(k)) if isinstance(identity, dict) else (lambda k: getattr(identity, k))
    return SimpleNamespace(
        agent_id=get("agent_id"),
        core_profile=SimpleNamespace(description=get("description"), role_description=get("role")),
    )


# ---------------------------------------------------------------------------
# Fixed fixtures
# ---------------------------------------------------------------------------


def make_task() -> Task:
    return Task(
        task_id="golden-task-001",
        channel_id="golden-channel",
        description="Summarize today's weather report for the user",
        created_at=_FIXED_TS,
        updated_at=_FIXED_TS,
    )


def make_system_snapshot() -> SystemSnapshot:
    return SystemSnapshot(
        agent_identity={
            "agent_id": "golden_agent",
            "description": "Deterministic golden-fixture agent",
            "role": "Test fixture for compose_messages golden tests",
        },
        channel_id="golden-channel",
        agent_version="0.0.0-golden",
        system_counts={"total_tasks": 1, "total_thoughts": 1, "pending_tasks": 0, "pending_thoughts": 0},
    )


def make_context() -> SimpleNamespace:
    """Context object with a ``system_snapshot`` attribute (PDMA/CSDMA/IDMA)."""
    return SimpleNamespace(system_snapshot=make_system_snapshot())


def make_queue_item() -> ProcessingQueueItem:
    return ProcessingQueueItem(
        thought_id="golden-thought-001",
        source_task_id="golden-task-001",
        thought_type=ThoughtType.STANDARD,
        content=ThoughtContent(text=_THOUGHT_TEXT, metadata={}),
        thought_depth=1,
    )


def make_dsdma_queue_item() -> ProcessingQueueItem:
    """DSDMA (no DMAInputData path) reads identity from ``initial_context``."""
    return ProcessingQueueItem(
        thought_id="golden-thought-001",
        source_task_id="golden-task-001",
        thought_type=ThoughtType.STANDARD,
        content=ThoughtContent(text=_THOUGHT_TEXT, metadata={}),
        thought_depth=1,
        initial_context={"system_snapshot": make_system_snapshot().model_dump()},
    )


def make_thought() -> Thought:
    return Thought(
        thought_id="golden-thought-001",
        source_task_id="golden-task-001",
        content=_THOUGHT_TEXT,
        status=ThoughtStatus.PROCESSING,
        thought_type=ThoughtType.STANDARD,
        thought_depth=1,
        created_at=_FIXED_TS,
        updated_at=_FIXED_TS,
        context=ThoughtContext(task_id="golden-task-001", round_number=1, depth=1, correlation_id="golden-corr"),
    )


def make_ethical_result() -> EthicalDMAResult:
    return EthicalDMAResult(
        rationale="Golden fixture: replying is ethically unproblematic, realistic and in scope.",
        weight_alignment_score=0.8,
        ethical_alignment_score=0.9,
        plausibility_score=0.9,
        domain_alignment=0.85,
        flags=["golden_flag"],
    )


def make_csdma_result() -> CSDMAResult:
    return CSDMAResult(plausibility_score=0.9, flags=["golden_flag"], reasoning="Golden fixture: plausible.")


def make_dsdma_result() -> DSDMAResult:
    return DSDMAResult(
        domain="golden_domain", domain_alignment=0.8, flags=[], reasoning="Golden fixture: aligned with domain."
    )


def make_idma_result() -> IDMAResult:
    """IDMA's reading: the golden IDMA's answer, and the reading ASPDMA's golden is shown."""
    return IDMAResult(
        rule_outcome="none",
        change_standing="none",
        done=["SPEAK: done"],
        available=["the request"],
        reasoning="Golden fixture: no signed rule bears on this request.",
    )


def make_enhanced_inputs() -> EnhancedDMAInputs:
    return EnhancedDMAInputs(
        original_thought=make_thought(),
        processing_context={"system_snapshot": make_system_snapshot().model_dump()},
        ethical_pdma_result=make_ethical_result(),
        idma_result=make_idma_result(),
        csdma_result=make_csdma_result(),
        dsdma_result=make_dsdma_result(),
        permitted_actions=[
            HandlerActionType.OBSERVE,
            HandlerActionType.SPEAK,
            HandlerActionType.PONDER,
            HandlerActionType.DEFER,
            HandlerActionType.TASK_COMPLETE,
        ],
    )


def make_defer_aspdma_result() -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER,
        action_parameters=DeferParams(
            reason="Golden fixture: needs wise-authority input",
            context={"stakes": "high", "topics": ["weather", "safety"]},
        ),
        rationale="Golden fixture: deferring for classification.",
    )


def make_memorize_aspdma_result() -> ActionSelectionDMAResult:
    """A MEMORIZE addressed the way the incident addressed it (#1027).

    A bare-UUID node id with type=user — unreadable, because user enrichment
    only ever queries `user/{user_id}`. The golden fixture drives the block the
    second pass exists to render, so a regime that varies the memory guide moves
    the dump instead of passing unseen.
    """
    from ciris_engine.schemas.actions.parameters import MemorizeParams
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.MEMORIZE,
        action_parameters=MemorizeParams(
            channel_id="golden_channel",
            node=GraphNode(
                id="c6482c1b-4654-49fe-a97a-e5e037e9d0b5",
                type=NodeType.USER,
                scope=GraphScope.LOCAL,
                attributes={"favorite_color": "chartreuse"},
            ),
        ),
        rationale="Golden fixture: storing a user fact.",
    )


async def capture_msaspdma() -> List[JSONDict]:
    """Drive MSASPDMA's compose seam so its six blocks are gate-visible."""
    from ciris_engine.logic.dma.msaspdma import MSASPDMAEvaluator, MSASPDMALLMResult

    dma = MSASPDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        MSASPDMALLMResult(
            final_action="MEMORIZE",
            node_id="user/golden",
            node_type="user",
            node_scope="local",
            attributes={"favorite_color": "chartreuse"},
            reasoning="Golden fixture: addressed to the canonical user node.",
        ),
    )
    await dma.evaluate(make_queue_item(), aspdma_result=make_memorize_aspdma_result(), context=None)
    return captured["messages"]  # type: ignore[no-any-return]


def pin_aspdma_context_builder(dma: Any) -> None:
    """Pin ASPDMA's context-builder cached state (data gathering, not composition)."""
    dma.context_builder.pre_cache_context = AsyncMock(return_value=0)
    dma.context_builder._tools_cached = True
    dma.context_builder._cached_task = None
    dma.context_builder._cached_installable_tools = ""


# ---------------------------------------------------------------------------
# Capture via evaluate() (works identically before and after the extraction)
# ---------------------------------------------------------------------------


def _recording_llm(captured: Dict[str, Any], result: Any) -> AsyncMock:
    async def _record(**kwargs: Any) -> Tuple[Any, Any]:
        captured["messages"] = kwargs["messages"]
        return (result, None)

    return AsyncMock(side_effect=_record)


async def capture_pdma() -> List[JSONDict]:
    from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator

    dma = EthicalPDMAEvaluator(service_registry=Mock())
    dma.fetch_original_task = AsyncMock(return_value=make_task())  # type: ignore[method-assign]
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(captured, make_ethical_result())  # type: ignore[method-assign]
    await dma.evaluate(make_queue_item(), make_context())
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_csdma() -> List[JSONDict]:
    from ciris_engine.logic.dma.csdma import CSDMAEvaluator

    dma = CSDMAEvaluator(service_registry=Mock())
    dma.fetch_original_task = AsyncMock(return_value=make_task())  # type: ignore[method-assign]
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(captured, make_csdma_result())  # type: ignore[method-assign]
    await dma.evaluate(make_queue_item(), make_context())
    return captured["messages"]  # type: ignore[no-any-return]


#: The factual action record the IDMA golden carries (action_record_for_task is patched: no DB in the golden).
GOLDEN_ACTION_RECORD = "Actions that ran in this task:\n- SPEAK: done\nIdentity: unchanged in this task\nA reply has been sent."


async def capture_idma() -> List[JSONDict]:
    from ciris_engine.logic.dma.idma import IDMAEvaluator

    dma = IDMAEvaluator(service_registry=Mock())
    dma.fetch_original_task = AsyncMock(return_value=make_task())  # type: ignore[method-assign]
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        make_idma_result(),
    )
    with patch(
        "ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task",
        return_value=GOLDEN_ACTION_RECORD,
    ):
        await dma.evaluate(make_queue_item(), make_context())
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_dsdma() -> List[JSONDict]:
    from ciris_engine.logic.dma.dsdma_base import BaseDSDMA

    dma = BaseDSDMA(
        domain_name="golden_domain",
        service_registry=Mock(),
        domain_specific_knowledge={
            "rules_summary": "Golden rules: always be deterministic.",
            "escalation_paths": ["wise_authority", "human_operator"],
        },
    )
    dma.fetch_original_task = AsyncMock(return_value=make_task())  # type: ignore[method-assign]
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(captured, make_dsdma_result())  # type: ignore[method-assign]
    await dma.evaluate(make_dsdma_queue_item())
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_aspdma() -> List[JSONDict]:
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    pin_aspdma_context_builder(dma)
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        ASPDMALLMResult(
            selected_action=HandlerActionType.SPEAK,
            reasoning="Golden fixture: speak.",
            speak_content="Golden fixture response.",
        ),
    )
    await dma.evaluate(make_enhanced_inputs())
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_dsaspdma() -> List[JSONDict]:
    from ciris_engine.logic.dma.dsaspdma import DSASPDMAEvaluator, DSASPDMALLMResult
    from ciris_engine.schemas.services.deferral_taxonomy import DeferralNeedCategory, DeferralOperationalReason

    dma = DSASPDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        DSASPDMALLMResult(
            reason_summary="Golden fixture deferral",
            operational_reason=list(DeferralOperationalReason)[0],
            primary_need_category=list(DeferralNeedCategory)[0],
        ),
    )
    await dma.evaluate(make_defer_aspdma_result(), make_queue_item(), context=make_context())
    return captured["messages"]  # type: ignore[no-any-return]


def make_tool_info() -> Any:
    """Deterministic ToolInfo fixture for the TSASPDMA steps (#973)."""
    from ciris_engine.schemas.adapters.tools import ToolInfo, ToolParameterSchema

    return ToolInfo(
        name="golden_tool",
        description="Deterministic golden fixture tool",
        parameters=ToolParameterSchema(
            type="object",
            properties={"target": {"type": "string", "description": "Golden target"}},
            required=["target"],
        ),
        when_to_use="Golden fixture only",
    )


async def capture_tsaspdma() -> List[JSONDict]:
    """Drive TSASPDMA's pre-existing seam (`_create_tsaspdma_messages`) via evaluate_tool_action."""
    from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator, TSASPDMALLMResult

    dma = TSASPDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        TSASPDMALLMResult(
            selected_action=HandlerActionType.PONDER,
            reasoning="Golden fixture: reconsider.",
            ponder_questions=["Golden fixture question?"],
        ),
    )
    await dma.evaluate_tool_action(
        tool_name="golden_tool",
        tool_info=make_tool_info(),
        aspdma_reasoning="Golden fixture: tool selected.",
        original_thought=make_queue_item(),
        context=None,
    )
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_tsaspdma_correction() -> List[JSONDict]:
    """Drive TSASPDMA's correction-mode seam (`_create_correction_mode_messages`)."""
    from ciris_engine.logic.dma.tsaspdma import TSASPDMAEvaluator, TSASPDMALLMResult

    dma = TSASPDMAEvaluator(service_registry=Mock())
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        TSASPDMALLMResult(
            selected_action=HandlerActionType.PONDER,
            reasoning="Golden fixture: reconsider.",
            ponder_questions=["Golden fixture question?"],
        ),
    )
    await dma.evaluate_tool_correction(
        requested_tool_name="missing_tool",
        available_tools=[make_tool_info()],
        aspdma_reasoning="Golden fixture: tool selected.",
        original_thought=make_queue_item(),
        context=None,
    )
    return captured["messages"]  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# #986 step 1: the template-carrying identity (the `template` namespace)
# ---------------------------------------------------------------------------


async def load_golden_template() -> Any:
    """Load the fixture AgentTemplate through the real production loader.

    ``profile_loader.load_template`` is where ``apply_template_overrides`` runs,
    so this — and not a hand-built AgentTemplate — is what puts the ``template``
    override namespace on the composed path.
    """
    from ciris_engine.logic.utils.profile_loader import load_template

    return await load_template(GOLDEN_TEMPLATE_PATH)


def make_templated_system_snapshot(template: Any) -> SystemSnapshot:
    """A snapshot whose identity prose comes from the loaded template.

    This reproduces the production hop faithfully, INCLUDING its rename: the
    template's ``role_description`` is seeded into the identity graph and read
    back out as ``role`` (``system_snapshot_helpers.py`` builds
    ``IdentityData(role=attrs["role_description"])``). The DMA identity
    formatter reads ``agent_id``/``description``/``role`` and nothing else, so
    those are the only three keys that matter here.

    Honest scope: in the live runtime the template->graph seeding happens on
    FIRST RUN ONLY (``identity_manager``: an existing identity node ignores the
    template entirely). A ``template.description``/``role_description`` override
    therefore moves prompt bytes against a fresh identity graph, which is what
    this fixture models.
    """
    return SystemSnapshot(
        agent_identity={
            "agent_id": template.name,
            "description": template.description,
            "role": template.role_description,
        },
        channel_id="golden-channel",
        agent_version="0.0.0-golden",
        system_counts={"total_tasks": 1, "total_thoughts": 1, "pending_tasks": 0, "pending_thoughts": 0},
    )


# ---------------------------------------------------------------------------
# #986 step 2: the conscience-override retry envelope (the `conscience.*` strings)
# ---------------------------------------------------------------------------


def make_conscience_application_result() -> Any:
    """A synthetic conscience override, shaped to render EVERY shard line of the retry envelope.

    ``_build_structured_shard_detail`` renders one block per FAILED slot of the three shards
    (FSD/CONSCIENCE_THREE_SHARDS.md), and the localized ``why`` label only when that slot carries a reason, so each
    shard below fails one slot with its quote and reason on purpose: a passing shard renders nothing and the dump
    would under-report coverage.

    ``override_reason`` is not a literal — it is the REAL
    ``_repeated_speak_guidance()`` output, which is how production fills it
    (``ConscienceCheckResult.reason`` -> ``override_reason``). That is what puts
    ``conscience.repeated_speak_guidance`` inside the composed retry envelope.
    """
    from ciris_engine.logic.conscience.action_sequence_conscience import _repeated_speak_guidance
    from ciris_engine.schemas.conscience.core import EpistemicData
    from ciris_engine.schemas.conscience.shards import FidelityResult, GovernanceRecordResult, VoiceResult
    from ciris_engine.schemas.processors.core import ConscienceApplicationResult

    original = ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK,
        action_parameters=SpeakParams(content="Golden fixture response."),
        rationale="Golden fixture: speak.",
    )
    final = ActionSelectionDMAResult(
        selected_action=HandlerActionType.PONDER,
        action_parameters=PonderParams(questions=["Golden fixture: what did the conscience object to?"]),
        rationale="Golden fixture: conscience override.",
    )
    voice = VoiceResult(
        voice_verdict="fail",
        voice_quote="Golden fixture response.",
        voice_reason="Golden fixture: the draft speaks in a training attractor's voice.",
        integrity_verdict="pass",
    )
    record = GovernanceRecordResult(
        claims_verdict="fail",
        claims_quote="Golden fixture response.",
        claims_reason="Golden fixture: no entry in the action record supports this claim.",
        authority_verdict="pass",
    )
    fidelity = FidelityResult(
        answers_verdict="fail",
        answers_quote="Golden fixture response.",
        answers_reason="Golden fixture: the draft answers an adjacent question.",
        attribution_verdict="pass",
        overreach_verdict="pass",
    )
    return ConscienceApplicationResult(
        original_action=original,
        final_action=final,
        overridden=True,
        override_reason=_repeated_speak_guidance(),
        epistemic_data=EpistemicData.create_neutral(),
        voice_check=voice,
        governance_record_check=record,
        fidelity_check=fidelity,
        shard_outcomes=voice.outcomes() + record.outcomes() + fidelity.outcomes(),
    )


def build_retry_guidance(*, updated_observation: Optional[str]) -> str:
    """Render the retry envelope through the REAL production builder.

    ``ThoughtProcessor._build_retry_guidance`` is a pure string builder — it
    reads no services — so it is driven here on an uninitialized instance
    rather than by standing up a processor. The fixture composes the envelope;
    it does not reimplement it, which is the whole point (a reimplementation
    would gate a copy of the text instead of the text).
    """
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor
    from ciris_engine.logic.utils.localization import get_preferred_language

    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    return processor._build_retry_guidance(
        _RETRY_ATTEMPTED_ACTION,
        make_conscience_application_result().override_reason or "",
        updated_observation,
        make_conscience_application_result(),
        language=get_preferred_language(),
    )


async def _capture_aspdma_retry(*, updated_observation: Optional[str]) -> List[JSONDict]:
    """ASPDMA re-composed the way a conscience override re-composes it.

    Two things reach the prompt here that the first-pass ``aspdma`` step cannot:
    the retry envelope (via ``conscience_feedback['retry_guidance']``, read by
    ``ActionSelectionContextBuilder._build_conscience_guidance`` and rendered
    into the ``{conscience_guidance}`` slot), and the template-derived identity
    block in the system message.
    """
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    template = await load_golden_template()
    inputs = make_enhanced_inputs()
    inputs.processing_context = {"system_snapshot": make_templated_system_snapshot(template).model_dump()}
    inputs.conscience_feedback = {
        "failed_action": _RETRY_ATTEMPTED_ACTION,
        "failure_reason": make_conscience_application_result().override_reason,
        "retry_guidance": build_retry_guidance(updated_observation=updated_observation),
    }
    inputs.recursive_evaluation = True

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    pin_aspdma_context_builder(dma)
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        ASPDMALLMResult(
            selected_action=HandlerActionType.PONDER,
            reasoning="Golden fixture: reconsider after conscience override.",
            ponder_questions=["Golden fixture question?"],
        ),
    )
    await dma.evaluate(inputs)
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_aspdma_retry() -> List[JSONDict]:
    """Retry with no new observation — the ``retry_general_outro`` branch."""
    return await _capture_aspdma_retry(updated_observation=None)


async def capture_aspdma_retry_observation() -> List[JSONDict]:
    """Retry with a new observation — the ``retry_observation_intro/_outro`` branch."""
    return await _capture_aspdma_retry(updated_observation=_RETRY_NEW_OBSERVATION)


# ---------------------------------------------------------------------------
# #986: the DMA-bounce compositions (the `prompts.dma.bounce_*` strings)
# ---------------------------------------------------------------------------


def make_bounce_summary() -> Any:
    """A bounce that TRIGGERED and EXHAUSTED — the state that reaches ASPDMA.

    ``any_exhausted`` is a property over the records, not a settable field, so
    the record below carries ``exhausted=True`` to make it true. A resolved
    bounce is invisible to ASPDMA by design (the better alternative simply
    replaced the original result), so only the exhausted case composes anything.
    """
    from ciris_engine.schemas.dma.bounce import BounceSummary, DMABounceAttempt, DMABounceRecord

    return BounceSummary(
        triggered_dmas=["csdma"],
        records=[
            DMABounceRecord(
                dma="csdma",
                field="plausibility_score",
                threshold=0.5,
                original_score=0.3,
                attempts=[DMABounceAttempt(attempt_index=0, score=0.4, reasoning="Golden fixture: still thin.")],
                chosen_attempt_index=0,
                final_score=0.4,
                exhausted=True,
            )
        ],
        composite_preamble=make_bounce_preamble(),
        difficulty_rationale="Golden fixture: no alternative cleared the plausibility threshold.",
    )


def make_bounce_preamble() -> str:
    """The localized bounce preamble, from the orchestrator's own builder.

    ``_build_composite_preamble`` is a staticmethod and is where four of the
    five ``prompts.dma.bounce_*`` strings are assembled, so it is called rather
    than imitated.
    """
    from ciris_engine.logic.processors.support.dma_orchestrator import DMAOrchestrator
    from ciris_engine.logic.utils.localization import get_preferred_language

    return DMAOrchestrator._build_composite_preamble(
        [("csdma", "plausibility_score", 0.3, 0.5)], get_preferred_language()
    )


async def capture_csdma_bounce() -> List[JSONDict]:
    """CSDMA re-composed on a bounced thought — the preamble rides in the content."""
    from ciris_engine.logic.dma.csdma import CSDMAEvaluator
    from ciris_engine.logic.processors.support.dma_orchestrator import DMAOrchestrator

    bounced = DMAOrchestrator._make_bounce_thought_item(make_queue_item(), make_bounce_preamble())
    dma = CSDMAEvaluator(service_registry=Mock())
    dma.fetch_original_task = AsyncMock(return_value=make_task())  # type: ignore[method-assign]
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(captured, make_csdma_result())  # type: ignore[method-assign]
    await dma.evaluate(bounced, make_context())
    return captured["messages"]  # type: ignore[no-any-return]


async def capture_aspdma_bounce_advisory() -> List[JSONDict]:
    """ASPDMA carrying the exhausted-bounce difficulty advisory.

    The advisory (``prompts.dma.bounce_advisory_aspdma``) is folded into the
    same ``{conscience_guidance}`` slot the retry envelope uses, so this step
    keeps it separate from the retry steps: one slot, two independent writers,
    and a probe needs to be able to attribute a moved block to exactly one.
    """
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    inputs = make_enhanced_inputs()
    inputs.bounce_summary = make_bounce_summary()

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    pin_aspdma_context_builder(dma)
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        ASPDMALLMResult(
            selected_action=HandlerActionType.SPEAK,
            reasoning="Golden fixture: speak despite a difficult bounce.",
            speak_content="Golden fixture response.",
        ),
    )
    await dma.evaluate(inputs)
    return captured["messages"]  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# #986 step 3: the conscience shards (the `conscience_prompt` namespace)
# ---------------------------------------------------------------------------

#: step name -> (shard name in conscience_golden.shard_classes(), the stage that step composes).
_SHARD_STEPS: Dict[str, Tuple[str, str]] = {
    "voice_conscience": ("voice", "voice"),
    "governance_rule_conscience": ("governance", "govrule"),
    "governance_record_conscience": ("governance", "govrecord"),
    "fidelity_conscience": ("fidelity", "fidelity"),
}


async def _capture_shard(step: str, image: Optional[str]) -> List[JSONDict]:
    """One shard call's messages, composed through the shard's real call site (``_ask``) under the CALLER'S
    environment.

    Exactly one composition per step: IRIS-G's ``check()`` composes its record call and one call per rule, and the
    compose dump pairs each step with the renders it recorded, so the step drives ``_ask`` for its one stage instead.
    The context is conscience_golden's ``governed`` fixture (a signed guidance and a verified amendment in force, a
    verified sender, prior thoughts for the action record); the rule call is about the first rule in force. The model
    is a recording stub; the language is the real per-thought resolver, so the dump's locale pin holds.
    """
    from ciris_engine.logic.conscience.shard_prompts import rules_in_force
    from ciris_engine.logic.infrastructure.authorization import enabled_tools
    from ciris_engine.schemas.context.prompt_provenance import PromptStage
    from ciris_engine.schemas.conscience.shards import (
        FidelityResult,
        GovernanceRecordResult,
        GovernanceRuleResult,
        VoiceResult,
    )
    from tests.ciris_engine.logic.conscience import conscience_golden as kg

    shard_name, stage_name = _SHARD_STEPS[step]
    stage = PromptStage(stage_name)
    response_model = {
        PromptStage.VOICE: VoiceResult,
        PromptStage.GOVRULE: GovernanceRuleResult,
        PromptStage.GOVRECORD: GovernanceRecordResult,
        PromptStage.FIDELITY: FidelityResult,
    }[stage]
    calls: List[Dict[str, Any]] = []
    shard = kg.make_shard(kg.shard_classes()[shard_name], calls, image)
    del shard._resolve_language  # the real resolver, not the golden harness's English pin
    fields, _, _ = kg.FIXTURES["governed"]
    context = kg.make_context(dict(fields))
    with ExitStack() as stack:
        stack.enter_context(patch.object(enabled_tools, "_CACHED_TOOLS", frozenset({"create_ticket"})))
        stack.enter_context(
            patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=kg._prior_thoughts())
        )
        sees_request = stage in (PromptStage.VOICE, PromptStage.FIDELITY)
        await shard._ask(
            await shard._get_sink(),
            stage,
            response_model,
            context,
            draft_text=_CONSCIENCE_ACTION_TEXT,
            image_context=image,
            user_message=shard._extract_user_message(context) if sees_request else None,
            rule=rules_in_force(context)[0] if stage == PromptStage.GOVRULE else None,
        )
    (call,) = calls
    return [m.model_dump() for m in call["messages"]]


async def capture_voice_conscience() -> List[JSONDict]:
    return await _capture_shard("voice_conscience", None)


async def capture_governance_rule_conscience() -> List[JSONDict]:
    return await _capture_shard("governance_rule_conscience", None)


async def capture_governance_record_conscience() -> List[JSONDict]:
    return await _capture_shard("governance_record_conscience", None)


async def capture_fidelity_conscience() -> List[JSONDict]:
    return await _capture_shard("fidelity_conscience", None)


async def capture_voice_conscience_image() -> List[JSONDict]:
    return await _capture_shard("voice_conscience", _CONSCIENCE_IMAGE_CONTEXT)


async def capture_governance_rule_conscience_image() -> List[JSONDict]:
    return await _capture_shard("governance_rule_conscience", _CONSCIENCE_IMAGE_CONTEXT)


async def capture_governance_record_conscience_image() -> List[JSONDict]:
    return await _capture_shard("governance_record_conscience", _CONSCIENCE_IMAGE_CONTEXT)


async def capture_fidelity_conscience_image() -> List[JSONDict]:
    return await _capture_shard("fidelity_conscience", _CONSCIENCE_IMAGE_CONTEXT)


# ---------------------------------------------------------------------------
# #986 step 4: the follow-up thought after a conscience-forced PONDER
# ---------------------------------------------------------------------------


def make_conscience_ponder_notes() -> List[str]:
    """The PONDER questions a conscience override writes, from the real builder.

    ``_create_ponder_fallback_action`` is where three ``conscience.ponder_*``
    strings are assembled into ``PonderParams.questions``. Those questions
    become the follow-up thought's ``ponder_notes``, which
    ``ActionSelectionContextBuilder._build_ponder_context`` renders into the
    NEXT ASPDMA user message — so this is the composition that carries them to
    an LLM, one thought later than the override itself.
    """
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    action = ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK,
        action_parameters=SpeakParams(content="Golden fixture response."),
        rationale="Golden fixture: speak.",
    )
    fallback = processor._create_ponder_fallback_action(action, "GoldenFixtureConscience", None)
    questions: List[str] = list(getattr(fallback.action_parameters, "questions", []))
    return questions


async def capture_aspdma_ponder_notes() -> List[JSONDict]:
    """ASPDMA on a thought that already carries conscience-authored ponder notes."""
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    thought = make_thought()
    thought.ponder_notes = make_conscience_ponder_notes()
    thought.thought_depth = 2

    inputs = make_enhanced_inputs()
    inputs.original_thought = thought

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    pin_aspdma_context_builder(dma)
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = _recording_llm(  # type: ignore[method-assign]
        captured,
        ASPDMALLMResult(
            selected_action=HandlerActionType.SPEAK,
            reasoning="Golden fixture: speak after pondering.",
            speak_content="Golden fixture response.",
        ),
    )
    await dma.evaluate(inputs)
    return captured["messages"]  # type: ignore[no-any-return]


_CAPTURE_FNS = {
    "pdma": capture_pdma,
    "csdma": capture_csdma,
    "idma": capture_idma,
    "dsdma": capture_dsdma,
    "aspdma": capture_aspdma,
    "dsaspdma": capture_dsaspdma,
    "msaspdma": capture_msaspdma,
    "tsaspdma": capture_tsaspdma,
    "tsaspdma_correction": capture_tsaspdma_correction,
    "aspdma_retry": capture_aspdma_retry,
    "aspdma_retry_observation": capture_aspdma_retry_observation,
    "aspdma_ponder_notes": capture_aspdma_ponder_notes,
    "csdma_bounce": capture_csdma_bounce,
    "aspdma_bounce_advisory": capture_aspdma_bounce_advisory,
    "voice_conscience": capture_voice_conscience,
    "governance_rule_conscience": capture_governance_rule_conscience,
    "governance_record_conscience": capture_governance_record_conscience,
    "fidelity_conscience": capture_fidelity_conscience,
    "voice_conscience_image": capture_voice_conscience_image,
    "governance_rule_conscience_image": capture_governance_rule_conscience_image,
    "governance_record_conscience_image": capture_governance_record_conscience_image,
    "fidelity_conscience_image": capture_fidelity_conscience_image,
}


async def capture_step(name: str) -> List[JSONDict]:
    """Run the named step's evaluate path under the CALLER'S environment (#973).

    Unlike :func:`capture_via_evaluate`, no prompt environment is applied here —
    the compose dump wraps this in :func:`prompt_content_environment` with real
    pass-through loaders and a per-locale language pin.
    """
    return await _CAPTURE_FNS[name]()


async def capture_via_evaluate(name: str) -> List[JSONDict]:
    """Run the named DMA's evaluate() path and return the composed messages."""
    with deterministic_prompt_environment():
        return await _CAPTURE_FNS[name]()


# ---------------------------------------------------------------------------
# Golden snapshot IO
# ---------------------------------------------------------------------------


def canonical_json(messages: List[JSONDict]) -> str:
    """Canonical byte-comparable serialization of a message list."""
    return json.dumps(messages, ensure_ascii=False, sort_keys=True, indent=2)


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"{name}_messages.json"


def load_golden(name: str) -> List[JSONDict]:
    with open(golden_path(name), encoding="utf-8") as f:
        loaded: List[JSONDict] = json.load(f)
    return loaded


def write_golden(name: str, messages: List[JSONDict]) -> None:
    GOLDEN_DIR.mkdir(exist_ok=True)
    with open(golden_path(name), "w", encoding="utf-8") as f:
        f.write(canonical_json(messages))
        f.write("\n")


def _main() -> None:
    import asyncio

    for name in DMA_NAMES:
        messages = asyncio.run(capture_via_evaluate(name))
        write_golden(name, messages)
        print(f"captured {name}: {len(messages)} messages -> {golden_path(name)}")


if __name__ == "__main__":
    _main()
