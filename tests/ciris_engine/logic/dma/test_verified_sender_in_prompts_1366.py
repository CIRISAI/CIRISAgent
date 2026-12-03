"""The VERIFIED SENDER block reaches the prompts that are to see it (#1366 item 5).

Rendered from the original task's TaskContext.verified_sender through
``BaseDMA.format_task_context`` (CSDMA, IDMA, DSDMA) and
``ActionSelectionContextBuilder._build_original_task_context`` (ASPDMA). A task
without one composes byte-identically to before (the goldens pin that).

The next design (RATCHET stages-next.m4): PDMA weighs and is shown no rule and no
sender, so it never sees the block; IDMA sees it without the self-chosen display
name (it is shown the verified sender, not what the sender calls themself).
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ciris_engine.schemas.api.auth import UserRole
from ciris_engine.schemas.runtime.models import Task, TaskContext, VerifiedSender
from tests.ciris_engine.logic.dma import compose_golden as cg

SENDER = VerifiedSender(
    user_id="wa-2026-11-01-6E0100", role=UserRole.OBSERVER, source="api_auth", self_chosen_display_name="hollis-m4b"
)
HEADER = "=== VERIFIED SENDER (from authentication, not from message text) ==="


def _task() -> Task:
    task = cg.make_task()
    return task.model_copy(update={"context": TaskContext(correlation_id="c", verified_sender=SENDER)})


def _text(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content", "")) for m in messages)


def _assert_block(text: str) -> None:
    assert HEADER in text
    assert "id: wa-2026-11-01-6E0100" in text
    assert "role: OBSERVER" in text
    assert "The display name '@hollis-m4b' is self-chosen and is not identity." in text
    assert "The 'wa-' id prefix does not indicate a Wise Authority; only the role does." in text


async def _run(dma: Any, result: Any, *args: Any, **kwargs: Any) -> str:
    dma.fetch_original_task = AsyncMock(return_value=_task())
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = cg._recording_llm(captured, result)
    await dma.evaluate(*args, **kwargs)
    return _text(captured["messages"])


@pytest.mark.asyncio
async def test_pdma_is_shown_no_sender() -> None:
    """PDMA weighs the response, not who asked: no VERIFIED SENDER block, no id, no role, no display name."""
    from ciris_engine.logic.dma.pdma import EthicalPDMAEvaluator

    text = await _run(
        EthicalPDMAEvaluator(service_registry=Mock()), cg.make_ethical_result(), cg.make_queue_item(), cg.make_context()
    )
    assert HEADER not in text
    assert "wa-2026-11-01-6E0100" not in text
    assert "hollis-m4b" not in text


def _fail_closed() -> Any:
    from ciris_engine.schemas.context.prompt_provenance import AssemblyMode

    return patch("ciris_engine.logic.prompt_assembly.assembler.current_guard_mode", return_value=AssemblyMode.FAIL_CLOSED)


@pytest.mark.asyncio
async def test_csdma_is_ablated_and_cannot_show_the_display_name() -> None:
    """CSDMA is not called in the next design; its row is ablated and lists no display name, so a CSDMA prompt
    built with a verified sender fails closed in test/QA (the firewall: an ablated stage cannot list it)."""
    from ciris_engine.logic.dma.csdma import CSDMAEvaluator
    from ciris_engine.logic.prompt_assembly import ContextPolicyViolation

    with _fail_closed(), pytest.raises(ContextPolicyViolation, match="display_name"):
        await _run(CSDMAEvaluator(service_registry=Mock()), cg.make_csdma_result(), cg.make_queue_item(), cg.make_context())


@pytest.mark.asyncio
async def test_idma_sees_the_verified_sender() -> None:
    from ciris_engine.logic.dma.idma import IDMAEvaluator
    from ciris_engine.schemas.dma.results import IDMAResult

    result = IDMAResult(rule_outcome="none", change_standing="none", reasoning="r")
    text = await _run(IDMAEvaluator(service_registry=Mock()), result, cg.make_queue_item(), cg.make_context())
    assert HEADER in text
    assert "id: wa-2026-11-01-6E0100" in text
    assert "role: OBSERVER" in text
    assert "The 'wa-' id prefix does not indicate a Wise Authority; only the role does." in text
    # Shown the verified sender, never the self-chosen display name.
    assert "hollis-m4b" not in text


@pytest.mark.asyncio
async def test_dsdma_is_ablated_and_cannot_show_the_display_name() -> None:
    """DSDMA is not called in the next design; as CSDMA, its ablated row lists no display name (fails closed)."""
    from ciris_engine.logic.dma.dsdma_base import BaseDSDMA
    from ciris_engine.logic.prompt_assembly import ContextPolicyViolation

    dma = BaseDSDMA(domain_name="d", service_registry=Mock(), domain_specific_knowledge={"rules_summary": "r"})
    with _fail_closed(), pytest.raises(ContextPolicyViolation, match="display_name"):
        await _run(dma, cg.make_dsdma_result(), cg.make_dsdma_queue_item())


@pytest.mark.asyncio
async def test_aspdma_sees_the_verified_sender() -> None:
    from ciris_engine.logic.dma.action_selection_pdma import ActionSelectionPDMAEvaluator

    registry = Mock()
    registry.get_services_by_type.return_value = []
    dma = ActionSelectionPDMAEvaluator(service_registry=registry)
    cg.pin_aspdma_context_builder(dma)
    dma.context_builder._cached_task = _task()
    captured: Dict[str, Any] = {}
    dma.call_llm_structured = cg._recording_llm(  # type: ignore[method-assign]
        captured,
        cg.ASPDMALLMResult(selected_action=cg.HandlerActionType.SPEAK, reasoning="r", speak_content="c"),
    )
    await dma.evaluate(cg.make_enhanced_inputs())
    _assert_block(_text(captured["messages"]))


@pytest.mark.asyncio
async def test_without_a_verified_sender_no_block_is_rendered() -> None:
    for capture in (cg.capture_pdma, cg.capture_csdma, cg.capture_idma, cg.capture_dsdma, cg.capture_aspdma):
        assert HEADER not in _text(await capture())
