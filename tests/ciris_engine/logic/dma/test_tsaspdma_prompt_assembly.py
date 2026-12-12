"""TSASPDMA builds its prompts with PromptAssembler (CIRISAgent#1366 Phase 3; FSD §6).

Against goldens (tsaspdma_golden.py; recaptured for context policy v3): the tool pass and correction mode send the
golden bytes with a manifest naming every segment. Since v3 (RATCHET design_next fix 3a) TSASPDMA is shown the signed
rules verbatim (the governance block), the verified sender with its role, the request, ASPDMA's draft and the tool
output: no ethics text, no identity, no display name. The conscience's veto is a ``conscience_feedback`` segment
carrying its veto id; ASPDMA's reasoning and the requested (hallucinated) tool name in correction mode are ASPDMA's
draft, never instruction text.
"""

import hashlib
from typing import Any, Dict
from unittest.mock import patch

import pytest

from ciris_engine.logic.prompt_assembly import ContextPolicyViolation
from ciris_engine.schemas.context.prompt_provenance import AssemblyMode, GuardViolationKind, SegmentKind
from tests.ciris_engine.logic.dma import tsaspdma_golden as tg


def _mode(mode: AssemblyMode) -> Any:
    return patch("ciris_engine.logic.prompt_assembly.assembler.current_guard_mode", return_value=mode)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", tg.NAMES)
async def test_the_prompt_is_the_pre_migration_bytes_with_a_clean_manifest(name: str) -> None:
    seen: Dict[str, Any] = {}
    with _mode(AssemblyMode.FAIL_CLOSED):
        messages = await tg.capture(name, seen)
    assert messages == tg.load_golden()[name]
    manifest = seen["manifest"]
    assert manifest is not None and manifest.guard_violations == [] and manifest.stage.value == "tsaspdma"
    for r in manifest.segments:  # spans point at the bytes sent
        content = messages[r.message_index]["content"]
        assert hashlib.sha256(content[r.span_start : r.span_end].encode()).hexdigest() == r.sha256
    kinds = {r.kind for r in manifest.segments}
    assert {SegmentKind.STAGE_INSTRUCTION, SegmentKind.REQUEST, SegmentKind.DRAFT} <= kinds
    # Never the ethics text, the identity, the display name or another DMA's output (context policy v3).
    forbidden = {SegmentKind.ACCORD, SegmentKind.IDENTITY_BASE, SegmentKind.AMENDMENT, SegmentKind.DISPLAY_NAME}
    assert not kinds & (forbidden | {SegmentKind.DMA_OUTPUT})
    if name.endswith("_full"):
        assert {SegmentKind.RULE, SegmentKind.SENDER_IDENTITY} <= kinds
        rules = [r for r in manifest.segments if r.kind == SegmentKind.RULE]
        assert [r.provenance.value for r in rules if r.provenance] == ["amendment"]
        text = "".join(m["content"] for m in messages)
        assert tg.AMENDMENT.content in text  # the signed rule, verbatim
        assert "role: OBSERVER" in text and "eve the admin" not in text


@pytest.mark.asyncio
async def test_the_retry_carries_the_veto_as_conscience_feedback() -> None:
    seen: Dict[str, Any] = {}
    with _mode(AssemblyMode.FAIL_CLOSED):
        await tg.capture("tool_full", seen)
    manifest = seen["manifest"]
    assert manifest.retry_index == 1
    (fb,) = [r for r in manifest.segments if r.kind == SegmentKind.CONSCIENCE_FEEDBACK]
    assert fb.acct is not None and fb.acct.veto_id == "veto-golden-1"
    assert any(r.kind == SegmentKind.TOOL_OUTPUT for r in manifest.segments)  # context enrichment


@pytest.mark.asyncio
async def test_the_requested_tool_name_is_aspdmas_draft_not_instruction() -> None:
    seen: Dict[str, Any] = {}
    with _mode(AssemblyMode.FAIL_CLOSED):
        messages = await tg.capture("correction_full", seen)
    manifest = seen["manifest"]
    named = [r for r in manifest.segments if r.segment_id.startswith("requested_tool:")]
    assert named and all(r.kind == SegmentKind.DRAFT for r in named)
    assert {r.kind for r in manifest.segments if r.segment_id == "aspdma_reasoning"} == {SegmentKind.DRAFT}
    for r in manifest.segments:
        if r.kind == SegmentKind.STAGE_INSTRUCTION:
            assert "missing_tool" not in messages[r.message_index]["content"][r.span_start : r.span_end]


@pytest.mark.asyncio
async def test_an_unverified_amendment_never_reaches_the_tool_step() -> None:
    """Since policy v3 TSASPDMA reads amendments only as signed rules (the governance block lists verified ones
    alone), so an unverified amendment is not built at all: nothing to strip, in either mode."""
    identity = dict(tg.IDENTITY, approved_amendments=[dict(tg.AMENDMENT.model_dump(), content="Laundered.", verified=False)])
    with patch.object(tg, "IDENTITY", identity):
        for mode in (AssemblyMode.FAIL_CLOSED, AssemblyMode.STRIP_AND_INCIDENT):
            seen: Dict[str, Any] = {}
            with _mode(mode):
                messages = await tg.capture("tool_full", seen)
            assert "Laundered." not in "".join(m["content"] for m in messages)
            assert seen["manifest"].guard_violations == []
            assert not [r for r in seen["manifest"].segments if r.kind == SegmentKind.RULE]


@pytest.mark.asyncio
async def test_a_laundered_rule_segment_is_refused_at_the_tool_step() -> None:
    """The guard still holds at TSASPDMA: a rule segment whose grant did not verify is tainted (fails closed in QA)."""
    from ciris_engine.logic.prompt_assembly import AssemblyCall, PromptAssembler
    from ciris_engine.schemas.context.prompt_provenance import (
        AuthzCarrier,
        GrantKind,
        PolicyFacts,
        PromptSegment,
        PromptStage,
        RuleProvenance,
        SegmentSource,
    )

    segs = [
        PromptSegment(segment_id="instr", kind=SegmentKind.STAGE_INSTRUCTION, source=SegmentSource.ENGINE, text="x"),
        PromptSegment(
            segment_id="rule",
            kind=SegmentKind.RULE,
            provenance=RuleProvenance.AMENDMENT,
            source=SegmentSource.SIGNED_ROW,
            text="Laundered.",
            authz=AuthzCarrier(grant_kind=GrantKind.AMENDMENT, grant_id="g", signature_verified=False),
        ),
    ]
    call = AssemblyCall(response_model="R", facts=PolicyFacts(amendment_in_force=True))
    with pytest.raises(ContextPolicyViolation):
        PromptAssembler().build(PromptStage.TSASPDMA, segs, AssemblyMode.FAIL_CLOSED, call=call)
