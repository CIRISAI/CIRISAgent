"""ASPDMA builds its prompt with PromptAssembler (CIRISAgent#1366 Phase 3; FSD §6).

Against goldens captured from the unmigrated tree (aspdma_golden.py): every fixture sends the same bytes, now
with a manifest naming each segment. On a conscience retry the veto is a ``conscience_feedback`` segment with its
veto id (required on every retry, #1366 item 1); a verified WA grant is a ``wa_guidance`` segment carrying its
authz; each approved amendment is its own segment; the image rides after the text.
"""

import hashlib
from typing import Any
from unittest.mock import patch

import pytest

from ciris_engine.schemas.context.prompt_provenance import AssemblyMode, RuleProvenance, SegmentKind
from tests.ciris_engine.logic.dma import aspdma_golden as ag


def _qa() -> Any:
    return patch(
        "ciris_engine.logic.prompt_assembly.assembler.current_guard_mode", return_value=AssemblyMode.FAIL_CLOSED
    )


def _text(content: Any) -> str:
    return content if isinstance(content, str) else content[0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(ag.CAPTURES))
async def test_the_prompt_is_the_pre_migration_bytes_with_a_clean_manifest(name: str) -> None:
    with _qa():
        messages = await ag.capture(name)
    assert messages == ag.load_golden()[name]
    manifest = ag.LAST["manifest"]
    assert manifest is not None and manifest.stage.value == "aspdma" and manifest.guard_violations == []
    for r in manifest.segments:
        content = _text(messages[r.message_index]["content"])
        assert hashlib.sha256(content[r.span_start : r.span_end].encode()).hexdigest() == r.sha256
    kinds = {r.kind for r in manifest.segments}
    assert {SegmentKind.ACCORD, SegmentKind.IDENTITY_BASE, SegmentKind.REQUEST, SegmentKind.DMA_OUTPUT} <= kinds
    retry = name.startswith("retry")
    assert (manifest.retry_index > 0) is retry
    assert (SegmentKind.CONSCIENCE_FEEDBACK in kinds) is retry


@pytest.mark.asyncio
async def test_the_retry_veto_and_the_governed_carriers() -> None:
    with _qa():
        await ag.capture("retry")
    (fb,) = [r for r in ag.LAST["manifest"].segments if r.kind == SegmentKind.CONSCIENCE_FEEDBACK]
    assert fb.acct is not None
    with _qa():
        messages = await ag.capture("governed")
    segments = ag.LAST["manifest"].segments
    # The grant is one rule.signed_guidance segment (the former wa_guidance kind is merged into it, 2026-11-18).
    assert not [r for r in segments if r.kind == SegmentKind.WA_GUIDANCE]
    (grant,) = [r for r in segments if r.segment_id == "rule:wa_grant"]
    assert grant.kind == SegmentKind.RULE and grant.provenance == RuleProvenance.SIGNED_GUIDANCE
    assert grant.authz is not None and grant.authz.grant_id == ag.GRANT.deferral_id and grant.authz.signature_verified
    (amendment,) = [r for r in segments if r.kind == SegmentKind.AMENDMENT]
    assert amendment.authz is not None and amendment.authz.grant_id == ag.AMENDMENT.node_id
    assert messages[-1]["content"][1]["type"] == "image_url"  # the image after the text block


@pytest.mark.asyncio
async def test_aspdma_is_shown_the_signed_rules_verbatim() -> None:
    """RATCHET design_next fix 3a (option C): ASPDMA is shown the signed rules in force, verbatim, as the governance
    block every judge reads: the WA's resolution as ``rule.signed_guidance`` and each approved amendment's text as
    ``rule.amendment``, each with its grant. No computed scope line."""
    with _qa():
        messages = await ag.capture("governed")
    segments = ag.LAST["manifest"].segments
    rules = [r for r in segments if r.kind == SegmentKind.RULE and r.segment_id.startswith("governance:entry:")]
    assert [r.provenance for r in rules] == [RuleProvenance.SIGNED_GUIDANCE, RuleProvenance.AMENDMENT]
    assert all(r.authz is not None and r.authz.signature_verified for r in rules)
    (amendment,) = [r for r in rules if r.provenance == RuleProvenance.AMENDMENT]
    body = _text(messages[amendment.message_index]["content"])[amendment.span_start : amendment.span_end]
    assert ag.AMENDMENT.content in body
    with _qa():
        plain = await ag.capture("first_pass")
    assert not [r for r in ag.LAST["manifest"].segments if r.segment_id.startswith("governance:")]
    assert "=== VERIFIED WISE AUTHORITY GOVERNANCE ===" not in "".join(_text(m["content"]) for m in plain)


def test_aspdma_prompt_names_neither_csdma_nor_dsdma_nor_a_recommended_action() -> None:
    """The ask (design_next): the signed rules, IDMA's reading and PDMA's weighing; after a veto the vetoed action is
    not drafted again, and the decline a rule calls for is an answer."""
    from pathlib import Path

    import yaml

    from ciris_engine.logic.dma import action_selection_pdma

    data = yaml.safe_load((Path(action_selection_pdma.__file__).parent / "prompts" / "action_selection_pdma.yml").read_text())
    shown = {k: v for k, v in data.items() if isinstance(v, str)}
    for key, text in shown.items():
        assert "CSDMA" not in text and "DSDMA" not in text, key
        assert "PDMA Recommendation" not in text and "recommended action" not in text.lower(), key
    assert "Given the signed rules in force, IDMA's reading" in shown["system_header"]
    contract = " ".join(shown["stage_contract"].split())
    assert "do not draft the vetoed action again" in contract
    assert "A decline that a signed rule calls for is a valid answer. DEFER, PONDER and SPEAK stay available." in contract
