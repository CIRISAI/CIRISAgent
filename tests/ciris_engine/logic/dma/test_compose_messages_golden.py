"""Golden-bytes proof for the #972 compose_messages() seam extraction.

The snapshots in ``golden/`` were captured from the UNMODIFIED inline
composition paths (commit "golden capture ... BEFORE #972 seam extraction")
using the exact fixtures in ``compose_golden.py``. These tests prove:

1. ``evaluate()`` still produces byte-identical messages after the extraction
   (the rewiring changed nothing), and
2. the new ``compose_messages()`` seams, called DIRECTLY with the gathered
   inputs (since #1366 Phase 3 the evaluators take the ORIGINAL TASK block as
   typed segments and the identity record, not their rendered strings) and no
   LLM/persistence access, reproduce the same bytes - i.e.
   composition is now callable without an LLM call (the #973 prerequisite).

Any change to composition (block order, separator, interpolation, template
routing) turns these red.

Deliberate composition changes since capture, each edited into the snapshots by
inserting exactly one message (never regenerated from the code under test):

- #1248: the crisis-resources system block (``<GOLDEN-CRISIS-RESOURCES lang=..>``
  sentinel) directly after the language-guidance message in every DMA.
- 2.18.0: ASPDMA resolves its accord, guidance and crisis language by the
  thought's language chain (thought / task, profile, env). The fixture has no
  profile language, so the accord is now asked for ``en`` (the env) instead of
  ``None``: one sentinel, ``lang=None`` -> ``lang=en``; the real text is the same.
- 2.22.0: PDMA and CSDMA carry the agent's identity block (approved amendments
  included, ``formatters.identity.identity_block_of``) at the head of their
  system message, joined by a blank line: the fixture identity's block was
  prepended to message 4 of each snapshot, nothing else changed.
- #1366: DSASPDMA's response format names ``m1_justification`` beside
  ``proposed_amendment``: that one line was inserted after the
  ``proposed_amendment`` line of the dsaspdma snapshot's system message.
- #1366 (RATCHET context map, S3): DSASPDMA carries the agent's identity block at the head of its guide message,
  joined by a blank line (the fixture has no context, so it is the stored identity): the fixture identity's block
  was prepended to message 3 of the dsaspdma snapshot, nothing else changed.
- #1366 item 12: the four verb second passes gained a PIPELINE POSITION paragraph in their header.
"""

from typing import List, cast
from unittest.mock import Mock

import pytest

from ciris_engine.logic.formatters.identity import agent_identity_of
from ciris_engine.logic.prompt_assembly.segmenting import original_task_segments, task_context_segments
from ciris_engine.schemas.runtime.system_context import SystemSnapshot
from ciris_engine.schemas.types import JSONDict
from tests.ciris_engine.logic.dma.compose_golden import (
    DMA_NAMES,
    canonical_json,
    capture_via_evaluate,
    deterministic_prompt_environment,
    load_golden,
    make_context,
    make_csdma_result,
    make_defer_aspdma_result,
    make_dsdma_queue_item,
    make_dsdma_result,
    make_enhanced_inputs,
    make_ethical_result,
    make_queue_item,
    make_task,
    pin_aspdma_context_builder,
)


def _assert_matches_golden(name: str, messages: List[JSONDict]) -> None:
    golden = load_golden(name)
    assert len(messages) == len(golden), (
        f"{name}: composed {len(messages)} messages, pre-refactor golden has {len(golden)}"
    )
    for i, (got, want) in enumerate(zip(messages, golden)):
        assert got == want, f"{name}: message {i} (role={want.get('role')}) diverged from pre-refactor golden bytes"
    assert canonical_json(messages) == canonical_json(golden)


# ---------------------------------------------------------------------------
# 1. evaluate() path still produces the pre-refactor bytes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", DMA_NAMES)
@pytest.mark.asyncio
async def test_evaluate_path_reproduces_pre_refactor_bytes(name: str) -> None:
    messages = await capture_via_evaluate(name)
    _assert_matches_golden(name, messages)


# ---------------------------------------------------------------------------
# 2. compose_messages() seams, called directly (no LLM, no awaits, no
#    persistence), reproduce the pre-refactor bytes
# ---------------------------------------------------------------------------


def test_pdma_compose_seam_matches_golden() -> None:
    from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator

    with deterministic_prompt_environment():
        dma = EthicalPDMAEvaluator(service_registry=Mock())
        item = make_queue_item()
        # Gathered inputs, replicated from evaluate()'s data-gathering phase.
        task_context_str = dma.format_task_context(make_task(), item.thought_depth)
        system_snapshot_str, user_profile_str = dma._build_context_strings(make_context(), thought=item)
        context = original_task_segments(
            task_context_segments(task_context_str, None, dma.prompt_loader.language), system_snapshot_str, user_profile_str
        )

        messages = dma.compose_messages(
            str(item.content), context, [], agent_identity=agent_identity_of(make_context()), thought=item
        )
    _assert_matches_golden("pdma", messages)


def test_csdma_compose_seam_matches_golden() -> None:
    from ciris_engine.logic.dma.csdma import CSDMAEvaluator

    with deterministic_prompt_environment():
        dma = CSDMAEvaluator(service_registry=Mock())
        item = make_queue_item()
        task_context_str = dma.format_task_context(make_task(), item.thought_depth)
        system_snapshot_str, user_profiles_str, context_summary = dma._extract_context_data(make_context())

        messages = dma.compose_messages(
            str(item.content),
            context_summary,
            original_task_segments(
                task_context_segments(task_context_str, None, dma.prompt_loader.language),
                system_snapshot_str,
                user_profiles_str,
            ),
            images=[],
            agent_identity=agent_identity_of(make_context()),
            thought=item,
        )
    _assert_matches_golden("csdma", messages)


def test_idma_compose_seam_matches_golden() -> None:
    """IDMA's seam: the ORIGINAL TASK block (no display name), the factual action record, and no prior DMA output
    (IDMA runs beside PDMA and is shown none of it)."""
    from ciris_engine.logic.dma.idma import IDMAEvaluator

    from tests.ciris_engine.logic.dma.compose_golden import GOLDEN_ACTION_RECORD

    with deterministic_prompt_environment():
        dma = IDMAEvaluator(service_registry=Mock())
        item = make_queue_item()
        task_context_str = dma.format_task_context(make_task(), item.thought_depth)
        system_snapshot_str, user_profiles_str = dma._extract_context_data(make_context())

        messages = dma.compose_messages(
            str(item.content),
            original_task_segments(
                task_context_segments(task_context_str, None, dma.prompt_loader.language, include_display_name=False),
                system_snapshot_str,
                user_profiles_str,
            ),
            GOLDEN_ACTION_RECORD,
            images=[],
            agent_identity=agent_identity_of(make_context()),
            thought=item,
        )
    _assert_matches_golden("idma", messages)


def test_dsdma_compose_seam_matches_golden() -> None:
    from ciris_engine.logic.dma.dsdma_base import BaseDSDMA, _format_domain_specific_knowledge
    from ciris_engine.logic.formatters import format_system_snapshot

    with deterministic_prompt_environment():
        dma = BaseDSDMA(
            domain_name="golden_domain",
            service_registry=Mock(),
            domain_specific_knowledge={
                "rules_summary": "Golden rules: always be deterministic.",
                "escalation_paths": ["wise_authority", "human_operator"],
            },
        )
        item = make_dsdma_queue_item()
        # Gathered inputs, replicated from evaluate_thought()'s no-DMAInputData path.
        task_context_str = dma.format_task_context(make_task(), item.thought_depth)
        context_str = "No specific platform context provided."
        rules_summary_str = _format_domain_specific_knowledge(dma.domain_specific_knowledge)
        assert isinstance(item.initial_context, dict)
        snapshot_raw = item.initial_context["system_snapshot"]
        assert isinstance(snapshot_raw, dict)
        identity = snapshot_raw["agent_identity"]
        assert isinstance(identity, dict)
        identity_block = (
            "=== CORE IDENTITY - THIS IS WHO YOU ARE! ===\n"
            f"Agent: {identity['agent_id']}\n"
            f"Description: {identity['description']}\n"
            f"Role: {identity['role']}\n"
            "============================================"
        )
        system_snapshot_block = format_system_snapshot(cast(SystemSnapshot, snapshot_raw))

        messages = dma.compose_messages(
            str(item.content),
            item.thought_id,
            task_context_segments(task_context_str, None, dma.prompt_loader.language),
            identity,
            identity_block,
            system_snapshot_block,
            user_profiles_block="",
            context_str=context_str,
            rules_summary_str=rules_summary_str,
            images=[],
            thought=item,
        )
    _assert_matches_golden("dsdma", messages)


def test_aspdma_compose_seam_matches_golden() -> None:
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    with deterministic_prompt_environment():
        registry = Mock()
        registry.get_services_by_type.return_value = []
        dma = ActionSelectionPDMAEvaluator(service_registry=registry)
        pin_aspdma_context_builder(dma)

        messages = dma.compose_messages(make_enhanced_inputs(), "CIRISAgent")
    _assert_matches_golden("aspdma", messages)


def test_dsaspdma_compose_seam_matches_golden() -> None:
    from ciris_engine.logic.dma.dsaspdma import DSASPDMAEvaluator

    with deterministic_prompt_environment():
        dma = DSASPDMAEvaluator(service_registry=Mock())

        messages = dma.compose_messages(make_queue_item(), make_defer_aspdma_result(), context=None)
    _assert_matches_golden("dsaspdma", messages)
