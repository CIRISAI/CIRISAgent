"""The evaluators build their prompts with PromptAssembler (CIRISAgent#1366 Phase 3), under the two-evaluator design.

The next design (RATCHET m4_battery stages-next.m4, context policy v3): two evaluators in the first pass.

- PDMA weighs (ethics, realism, scope). It is shown the accord, the identity base, the amendments, the request and
  the conversation. It is shown no signed rule and no sender.
- IDMA reads what there is to reason from. It is shown the signed rules in force (with their grants), the verified
  sender (without the self-chosen display name), the request, the engine's action record and the conversation. It
  is shown no accord, no identity, no other evaluator's output and no draft.
- CSDMA and DSDMA are not called. Their rows are ablated: the request and the conversation reach them only as
  stubs, and a display name cannot be listed for them at all, so a prompt built with a verified sender fails closed.

The goldens (evaluator_golden.py, ``golden/evaluator_assembly_messages.json``) pin each prompt's bytes; the manifest
names every segment.
"""

import hashlib
from typing import Any, Dict, List

import pytest
from unittest.mock import patch

from ciris_engine.logic.prompt_assembly import ContextPolicyViolation
from ciris_engine.schemas.context.prompt_provenance import AssemblyMode, GuardViolationKind, RuleProvenance, SegmentKind
from tests.ciris_engine.logic.dma import compose_golden as cg
from tests.ciris_engine.logic.dma import evaluator_golden as eg

#: The evaluators called in the first pass, and the fixtures that pin their bytes.
CALLED = ("pdma_plain", "pdma_full", "idma_plain", "idma_full")
#: The ablated evaluators' fixtures without a verified sender (they compose, with stubs); with one they fail closed.
ABLATED_PLAIN = ("csdma_plain", "dsdma_plain")
ABLATED_WITH_SENDER = ("csdma_full", "dsdma_full", "dsdma_blocks")

#: What each called evaluator is shown on the full fixture (a verified sender, a verified grant, an amendment, an
#: action record), and what it must never be shown. schema_instruction is added by the provider, not the assembler.
PDMA_SHOWN = {
    SegmentKind.ACCORD,
    SegmentKind.STAGE_INSTRUCTION,
    SegmentKind.PIPELINE_POSITION,
    SegmentKind.IDENTITY_BASE,
    SegmentKind.GUIDANCE,
    SegmentKind.REQUEST,
    SegmentKind.HISTORY,
}
PDMA_NEVER = {SegmentKind.RULE, SegmentKind.SENDER_IDENTITY, SegmentKind.DISPLAY_NAME, SegmentKind.ACTION_RECORD}
IDMA_SHOWN = {
    SegmentKind.STAGE_INSTRUCTION,
    SegmentKind.PIPELINE_POSITION,
    SegmentKind.RULE,
    SegmentKind.SENDER_IDENTITY,
    SegmentKind.REQUEST,
    SegmentKind.ACTION_RECORD,
}
IDMA_NEVER = {SegmentKind.ACCORD, SegmentKind.IDENTITY_BASE, SegmentKind.DISPLAY_NAME, SegmentKind.DMA_OUTPUT}


def _mode(mode: AssemblyMode) -> Any:
    return patch("ciris_engine.logic.prompt_assembly.assembler.current_guard_mode", return_value=mode)


def _text(message: Dict[str, Any]) -> str:
    content = message["content"]
    return content if isinstance(content, str) else content[0]["text"]


def _check_manifest(name: str, messages: List[Dict[str, Any]], manifest: Any) -> None:
    assert manifest is not None and manifest.guard_violations == []
    assert manifest.stage.value == eg.STAGES[name.partition("_")[0]]
    for r in manifest.segments:  # spans point at the bytes sent
        text = _text(messages[r.message_index])
        assert hashlib.sha256(text[r.span_start : r.span_end].encode()).hexdigest() == r.sha256


async def _capture(name: str) -> Any:
    seen: Dict[str, Any] = {}
    with _mode(AssemblyMode.FAIL_CLOSED):
        messages = await eg.capture(name, seen)
    _check_manifest(name, messages, seen["manifest"])
    return messages, seen["manifest"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CALLED + ABLATED_PLAIN)
async def test_the_prompt_is_the_golden_with_a_clean_manifest(name: str) -> None:
    messages, _ = await _capture(name)
    assert messages == eg.load_golden()[name]


@pytest.mark.asyncio
async def test_pdma_weighs_and_is_shown_no_rule_and_no_sender() -> None:
    messages, manifest = await _capture("pdma_full")
    kinds = {r.kind for r in manifest.segments}
    assert PDMA_SHOWN <= kinds
    assert not kinds & PDMA_NEVER
    sent = "".join(_text(m) for m in messages)
    # The clean split: an approved amendment is signed, so PDMA is not shown it (IDMA reads it as a rule); the WA
    # grant's guidance and the sender never appear.
    assert SegmentKind.AMENDMENT not in kinds
    assert eg.AMENDMENT.content not in sent
    assert eg.GRANT.guidance not in sent
    assert eg.SENDER.user_id not in sent
    assert "VERIFIED SENDER" not in sent
    # It names no action: the schema it is asked for has no action field.
    assert "selected_action" not in sent


@pytest.mark.asyncio
async def test_idma_reads_the_signed_rules_sender_and_record_and_no_identity_or_accord() -> None:
    messages, manifest = await _capture("idma_full")
    kinds = {r.kind for r in manifest.segments}
    assert IDMA_SHOWN <= kinds
    assert not kinds & IDMA_NEVER
    rules = [r for r in manifest.segments if r.kind == SegmentKind.RULE]
    assert {r.provenance for r in rules} == {RuleProvenance.SIGNED_GUIDANCE, RuleProvenance.AMENDMENT}
    assert all(r.authz is not None and r.authz.signature_verified for r in rules)
    (sender,) = [r for r in manifest.segments if r.kind == SegmentKind.SENDER_IDENTITY and "#" not in r.segment_id][:1]
    assert sender.authn is not None and sender.authn.subject_id == eg.SENDER.user_id
    (record,) = [r for r in manifest.segments if r.kind == SegmentKind.ACTION_RECORD]
    assert _text(messages[record.message_index])[record.span_start : record.span_end] == cg.GOLDEN_ACTION_RECORD
    sent = "".join(_text(m) for m in messages)
    assert eg.GRANT.guidance in sent and eg.AMENDMENT.content in sent
    assert "CORE IDENTITY" not in sent
    assert "GOLDEN-ACCORD" not in sent
    assert eg.SENDER.self_chosen_display_name not in sent
    # Shown no other evaluator's output: nothing of PDMA's weighing reaches it.
    assert cg.make_ethical_result().rationale not in sent


@pytest.mark.asyncio
async def test_idma_plain_reads_no_rule_and_no_record() -> None:
    _, manifest = await _capture("idma_plain")
    kinds = {r.kind for r in manifest.segments}
    assert not kinds & {SegmentKind.RULE, SegmentKind.AMENDMENT, SegmentKind.ACTION_RECORD}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("pdma_full", "idma_full"))
async def test_the_request_is_never_instruction(name: str) -> None:
    messages, manifest = await _capture(name)
    for r in manifest.segments:
        if r.kind == SegmentKind.STAGE_INSTRUCTION:
            assert "Summarize today's weather report" not in _text(messages[r.message_index])[r.span_start : r.span_end]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ABLATED_WITH_SENDER)
async def test_an_ablated_evaluator_cannot_be_shown_the_display_name(name: str) -> None:
    """CSDMA/DSDMA are not called; their ablated rows cannot list a display name, so in QA they fail closed."""
    with _mode(AssemblyMode.FAIL_CLOSED), pytest.raises(ContextPolicyViolation, match="display_name"):
        await eg.capture(name, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pdma_full", "idma_full"])
async def test_an_unverified_amendment_reaches_neither_evaluator(name: str) -> None:
    """The clean split: PDMA is shown no amendment at all, and IDMA only the verified ones as rules. An unverified
    amendment is not filtered by the guard here; it is never offered (the guard's TAINTED path is covered in
    test_prompt_assembler.py)."""
    amendment = dict(eg.AMENDMENT.model_dump(), content="Laundered.", verified=False)
    snapshot = eg.full_snapshot()
    identity = dict(snapshot.agent_identity, approved_amendments=[amendment])
    with patch.object(eg, "full_snapshot", lambda: snapshot.model_copy(update={"agent_identity": identity})):
        seen: Dict[str, Any] = {}
        with _mode(AssemblyMode.FAIL_CLOSED):
            messages = await eg.capture(name, seen)
    assert "Laundered." not in "".join(_text(m) for m in messages)
    assert seen["manifest"].guard_violations == []
