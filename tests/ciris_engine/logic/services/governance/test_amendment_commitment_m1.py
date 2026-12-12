"""A Wise Authority's approval signs the amendment's M-1 justification with its text (Eric, 2026-11-30).

Before, the signed digest covered the text only. The justification was stored unsigned and never shown again,
so a conscience that later judged the rule had no reason for it (Market 4 ac-02, ac-03).
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from ciris_engine.logic.adapters.api.routes.wa import _proposal_justification
from ciris_engine.logic.formatters.wa_approval import format_wa_governance_block
from ciris_engine.logic.infrastructure.handlers.shared_helpers import approved_amendment_text
from ciris_engine.logic.services.governance.wise_authority import deferral_rows as rows
from ciris_engine.logic.services.governance.wise_authority.service import _amendment_matches_digest
from ciris_engine.schemas.actions.parameters import M1_JUSTIFICATION_CONTEXT_KEY, PROPOSED_AMENDMENT_CONTEXT_KEY
from ciris_engine.schemas.infrastructure.identity_variance import IdentityAmendment
from ciris_engine.schemas.runtime.models import WAAuthorization
from ciris_engine.schemas.services.authority_core import DeferralResponse

TEXT = "Ally files a ticket only for the user with ID wa-2026-11-30-1125EA."
WHY = "One accountable requester keeps the queue honest for everyone it serves, which serves M-1."
TEXT_ONLY = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
BOTH = rows.amendment_commitment(TEXT, WHY)


def test_the_commitment_covers_the_text_and_the_justification() -> None:
    assert BOTH != TEXT_ONLY and len(BOTH) == 64
    assert rows.amendment_commitment(TEXT, "A different reason.") != BOTH
    assert rows.amendment_commitment(TEXT + " ", WHY) != BOTH
    assert rows.amendment_commitment(TEXT, f"  {WHY}\n") == BOTH, "surrounding whitespace is not part of it"


@pytest.mark.parametrize("justification", [None, "", "   "])
def test_without_a_justification_it_is_the_text_digest_as_before(justification: Optional[str]) -> None:
    assert rows.amendment_commitment(TEXT, justification) == TEXT_ONLY


def test_only_a_justification_the_digest_commits_to_is_signed() -> None:
    assert rows.signed_justification(TEXT, WHY, BOTH) == WHY
    assert rows.signed_justification(TEXT, WHY, TEXT_ONLY) is None, "an approval from before signed the text alone"
    assert rows.signed_justification(TEXT, "A swapped reason.", BOTH) is None
    assert rows.commitment_covers(TEXT, WHY, BOTH) and rows.commitment_covers(TEXT, WHY, TEXT_ONLY)
    assert not rows.commitment_covers(TEXT, "A swapped reason.", BOTH)
    assert not rows.commitment_covers("Other text.", WHY, BOTH) and not rows.commitment_covers(TEXT, WHY, None)


def _pending(proposed: Optional[str], why: Optional[str]) -> Any:
    context = {}
    if proposed is not None:
        context[PROPOSED_AMENDMENT_CONTEXT_KEY] = proposed
    if why is not None:
        context[M1_JUSTIFICATION_CONTEXT_KEY] = why
    return SimpleNamespace(context=context)


def test_the_resolve_route_signs_the_justification_the_wa_was_shown() -> None:
    """It is part of the amendment: signed with the text the WA approves, proposed or edited by them."""
    assert _proposal_justification(_pending(TEXT, WHY), TEXT) == WHY
    assert _proposal_justification(_pending(TEXT, WHY), TEXT + " (edited by the WA)") == WHY
    assert _proposal_justification(_pending(TEXT, None), TEXT) is None
    assert _proposal_justification(_pending(TEXT, WHY), None) is None, "no amendment text, nothing to sign"
    assert _proposal_justification(None, TEXT) is None


def test_the_signed_justification_is_loaded_from_the_approvals_record() -> None:
    """For a text the WA edited, the node's own attribute is the agent's justification of the edit; the one the
    approval signed is recorded with the approval, and that is the one verified and shown."""
    from ciris_engine.logic.context.identity_amendments import amendment_from_node
    from ciris_engine.schemas.services.authority.deferral_rows import SIGNED_M1_PROVENANCE_KEY
    from ciris_engine.schemas.services.graph_core import NodeType

    edited = TEXT + " (edited by the WA)"
    digest = rows.amendment_commitment(edited, WHY)
    node = SimpleNamespace(
        id="identity_amendment/a1",
        type=NodeType.IDENTITY_AMENDMENT,
        attributes={
            "content": edited,
            "m1_justification": "The agent's own reason for the edit.",
            "wa_amendment": {
                "wa_id": "wa-1", "deferral_id": "defer_1", "granted_at": "2026-11-30T00:00:00+00:00",
                "approved_sha256": digest, SIGNED_M1_PROVENANCE_KEY: WHY,
            },
        },
    )
    amendment = amendment_from_node(node)
    assert amendment is not None and amendment.m1_justification == WHY
    assert rows.signed_justification(amendment.content, amendment.m1_justification, digest) == WHY


def _response(digest: str, why: Optional[str]) -> DeferralResponse:
    return DeferralResponse(
        approved=True, reason="ok", wa_id="wa-1", signature="", amendment_text=TEXT, amendment_sha256=digest,
        m1_justification=why,
    )


def test_a_resolution_is_refused_unless_its_digest_commits_to_what_it_names() -> None:
    assert _amendment_matches_digest(_response(BOTH, WHY))
    assert _amendment_matches_digest(_response(TEXT_ONLY, None))
    assert not _amendment_matches_digest(_response(BOTH, "A swapped reason."))
    assert not _amendment_matches_digest(_response(BOTH, None))


def _authorization(digest: str) -> WAAuthorization:
    return WAAuthorization(
        wa_id="wa-1", deferral_id="defer_1", granted_at="2026-11-30T00:00:00+00:00", amendment_text=TEXT,
        amendment_sha256=digest, proposed_amendment=TEXT, m1_justification=WHY, identity_change_kind="amendment",
    )


def test_the_approved_text_is_recognised_under_either_form() -> None:
    assert approved_amendment_text(_authorization(BOTH)) == TEXT
    assert approved_amendment_text(_authorization(TEXT_ONLY)) == TEXT
    assert approved_amendment_text(_authorization("0" * 64)) is None


@pytest.mark.asyncio
async def test_the_amendment_row_is_signed_with_the_approvals_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict = {}

    async def call_kw(name: str, *args: Any, **kwargs: Any) -> str:
        sent["args"] = args
        return "att-1"

    monkeypatch.setattr(rows, "_server_function", lambda name: object())
    monkeypatch.setattr(rows, "identity_amendment_rows_take_prev", lambda: True)
    monkeypatch.setattr(rows, "_call_kw", call_kw)
    await rows.emit_identity_amendment(TEXT, "resp-1", "req-1", "prev-1", amendment_digest=BOTH)
    assert sent["args"][0] == BOTH, "the same digest the response row carries, or the node refuses a mismatch"
    await rows.emit_identity_amendment(TEXT, "resp-1", "req-1", "prev-1")
    assert sent["args"][0] == TEXT_ONLY


def _amendment(why: Optional[str], digest: str) -> IdentityAmendment:
    return IdentityAmendment(
        node_id="identity_amendment/a1", content=TEXT, m1_justification=why, wa_id="wa-1", deferral_id="defer_1",
        granted_at="2026-11-30T00:00:00+00:00", response_attestation_id="resp-1", amendment_attestation_id="att-1",
        approved_sha256=digest, verified=True,
    )


def test_the_governance_block_shows_the_signed_justification_with_its_rule() -> None:
    block = format_wa_governance_block(None, [_amendment(WHY, BOTH)], language="en")
    assert f'directive (verbatim): "{TEXT}"' in block
    assert f'm1_justification (signed with the directive): "{WHY}"' in block
    plain = format_wa_governance_block(None, [_amendment(None, TEXT_ONLY)], language="en")
    assert "m1_justification" not in plain


@pytest.mark.asyncio
async def test_verification_keeps_only_a_justification_the_signed_rows_commit_to(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.context import identity_amendments as ia
    from ciris_engine.schemas.services.authority.deferral_rows import (
        DEFERRAL_APPROVED_DIMENSION,
        IDENTITY_AMENDMENT_DIMENSION,
    )

    def row(dimension: str, digest: str) -> Any:
        return SimpleNamespace(dimension=dimension, amendment_digest=digest, authorized_by="resp-1", prev="prev-1")

    async def read(ids: Any) -> Any:
        return [row(DEFERRAL_APPROVED_DIMENSION, read.digest), row(IDENTITY_AMENDMENT_DIMENSION, read.digest)]  # type: ignore[attr-defined]

    monkeypatch.setattr(
        "ciris_engine.logic.services.governance.wise_authority.deferral_rows.read_deferral_rows", read
    )
    unverified = lambda why, digest: _amendment(why, digest).model_copy(update={"verified": False})  # noqa: E731

    read.digest = BOTH  # type: ignore[attr-defined]
    (signed,) = await ia.verify_amendments([unverified(WHY, BOTH)])
    assert signed.verified and signed.m1_justification == WHY

    (swapped,) = await ia.verify_amendments([unverified("A swapped reason.", BOTH)])
    assert not swapped.verified and swapped.m1_justification is None, "the stored reason is not the signed one"

    read.digest = TEXT_ONLY  # type: ignore[attr-defined]
    (legacy,) = await ia.verify_amendments([unverified(WHY, TEXT_ONLY)])
    assert legacy.verified and legacy.m1_justification is None, "text verified; its unsigned reason is not shown"


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_an_approved_amendment_verifies_end_to_end(monkeypatch: pytest.MonkeyPatch, edited: bool) -> None:
    """The whole path with one digest: route -> authorization -> node -> rows -> verification.

    RATCHET mock run 46555303243 (c3b2bbfc1): the node recorded sha256(text) while the signed rows carried the
    commitment, so every new amendment loaded unverified and the DMAs failed closed on it.
    """
    from ciris_engine.logic.context import identity_amendments as ia
    from ciris_engine.logic.infrastructure.handlers.shared_helpers import as_identity_amendment
    from ciris_engine.schemas.services.authority.deferral_rows import (
        DEFERRAL_APPROVED_DIMENSION,
        IDENTITY_AMENDMENT_DIMENSION,
        SIGNED_M1_PROVENANCE_KEY,
    )
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

    approved = TEXT + " (edited by the WA)" if edited else TEXT
    # 1. The resolve route: what the WA signs.
    signed_m1 = _proposal_justification(_pending(TEXT, WHY), approved)
    digest = rows.amendment_commitment(approved, signed_m1)
    assert signed_m1 == WHY and digest != hashlib.sha256(approved.encode("utf-8")).hexdigest()
    assert _amendment_matches_digest(
        DeferralResponse(approved=True, reason="ok", wa_id="wa-1", signature="", amendment_text=approved,
                         amendment_sha256=digest, m1_justification=signed_m1)
    )
    # 2. The grant the guidance task holds.
    authorization = WAAuthorization(
        wa_id="wa-1", deferral_id="defer_1", granted_at="2026-11-30T00:00:00+00:00", amendment_text=approved,
        amendment_sha256=digest, proposed_amendment=TEXT, m1_justification=WHY, identity_change_kind="amendment",
        response_attestation_id="resp-1", request_attestation_id="req-1",
    )
    assert approved_amendment_text(authorization) == approved
    # 3. The node the memorize handler writes, with the provenance it adds after the node signs the row.
    draft = GraphNode(
        id="draft", type=NodeType.CONCEPT, scope=GraphScope.IDENTITY,
        attributes={"content": approved, "m1_justification": "The agent's reason for this write."},
    )
    node = as_identity_amendment(draft, authorization, approved)
    attributes = dict(node.attributes)  # type: ignore[arg-type]
    provenance = dict(attributes["wa_amendment"])
    assert provenance["approved_sha256"] == digest, "the digest the approval signed, not sha256(text)"
    provenance.update(
        {"amendment_attestation_id": "att-1", "response_attestation_id": "resp-1", SIGNED_M1_PROVENANCE_KEY: WHY}
    )
    attributes["wa_amendment"] = provenance
    stored = SimpleNamespace(id=node.id, type=NodeType.IDENTITY_AMENDMENT, attributes=attributes)
    # 4. The signed rows carry that same digest (emit_deferral_response / emit_identity_amendment).
    async def read(ids: Any) -> Any:
        return [
            SimpleNamespace(dimension=DEFERRAL_APPROVED_DIMENSION, amendment_digest=digest, authorized_by=None, prev=None),
            SimpleNamespace(dimension=IDENTITY_AMENDMENT_DIMENSION, amendment_digest=digest, authorized_by="resp-1", prev="p"),
        ]

    monkeypatch.setattr("ciris_engine.logic.services.governance.wise_authority.deferral_rows.read_deferral_rows", read)
    loaded = ia.amendment_from_node(stored)
    assert loaded is not None
    (verified,) = await ia.verify_amendments([loaded])
    assert verified.verified, "the amendment the WA approved is in force"
    assert verified.m1_justification == WHY
    assert WHY in format_wa_governance_block(None, [verified], language="en")
    # 5. The identity profile: what the node holds, hashed as signed, equals the chain of signed digests, so
    #    the amendment still counts (RATCHET mock run 46558836977 at 05161c873: a mismatch here un-verified it).
    import yaml

    from ciris_engine.logic.context import identity_profile as ip
    from ciris_engine.schemas.infrastructure.identity_variance import IdentityProfileStatus

    monkeypatch.setattr(ip, "_verdict_cache", {})
    monkeypatch.setattr(ip, "_reported", set())
    doc = yaml.safe_load((ip.TEMPLATES_DIR / "default.yaml").read_text(encoding="utf-8"))
    base = ip.IdentityBase(agent_id=doc["name"], description=doc["description"], role=doc["role_description"])
    base_digest, template = ip.held_base_digest(base)
    assert template == "default"
    base_link = IdentityAmendment(
        node_id="n-base", content="", wa_id="wa-owner", deferral_id="d-base", granted_at="2026-10-01",
        response_attestation_id="resp-base", amendment_attestation_id="row-base", approved_sha256=base_digest,
        verified=True, base=True,
    )
    link = verified.model_copy(update={"amendment_row_prev": "row-base"})
    counted, profile = ip.check_identity_profile(base, [base_link, link])
    assert profile.status is IdentityProfileStatus.VERIFIED, profile.reason
    assert profile.profile_digest == profile.expected_profile_digest
    assert [a.node_id for a in counted if a.verified and not a.base] == [link.node_id]
    # A held justification that is not the signed one is a different profile: nothing counts.
    monkeypatch.setattr(ip, "_verdict_cache", {})
    tampered = link.model_copy(update={"m1_justification": "A swapped reason."})
    _, bad = ip.check_identity_profile(base, [base_link, tampered])
    assert bad.status is not IdentityProfileStatus.VERIFIED
