"""Wise Authority-approved identity amendments: the one loader every identity view reads.

A WA-approved IDENTITY-scope MEMORIZE is stored as an ``IDENTITY_AMENDMENT``
node carrying its approval's provenance (``MemorizeHandler`` via
``as_identity_amendment``). ``agent/identity`` stays the template-derived core;
these load beside it, so the CORE IDENTITY block the DMAs see includes every
approved change while each one stays individually auditable and revocable.

Before this, approved identity changes were stored and authorized but never
read: every identity view took ``agent/identity`` alone, and
``export_identity_context`` took whichever IDENTITY node was newest (usually a
telemetry snapshot) and presented it as the identity.
"""

import logging
from typing import Any, List

from pydantic import ValidationError

from ciris_engine.logic.infrastructure.handlers.shared_helpers import amendment_text
from ciris_engine.schemas.infrastructure.identity_variance import IdentityAmendment
from ciris_engine.schemas.runtime.tool_rule import TOOL_RULE_PROVENANCE_KEY, ToolRule
from ciris_engine.schemas.services.authority.deferral_rows import SIGNED_M1_PROVENANCE_KEY
from ciris_engine.schemas.services.graph_core import GraphScope, NodeType
from ciris_engine.schemas.services.operations import MemoryQuery

logger = logging.getLogger(__name__)


def _optional_text(value: Any) -> str | None:
    return str(value) if isinstance(value, str) and value else None


def _stored_tool_rule(provenance: Any, node_id: Any) -> ToolRule | None:
    """The tool rule an amendment's provenance records, or None. A malformed one is kept out (and the
    amendment then cannot verify against a digest that committed to a rule)."""
    raw = provenance.get(TOOL_RULE_PROVENANCE_KEY) if isinstance(provenance, dict) else None
    if raw is None:
        return None
    try:
        return ToolRule.model_validate(raw)
    except ValidationError:
        logger.warning("identity amendment %s carries a malformed tool rule; not loaded with it", node_id)
        return None


def amendment_from_node(node: Any) -> IdentityAmendment | None:
    """The amendment a node records, or None when it is not a complete one.

    A node without the approval's provenance or without text is skipped:
    an amendment is only as good as the record of who approved it.
    """
    if getattr(node, "type", None) != NodeType.IDENTITY_AMENDMENT:
        return None
    attributes = node.attributes
    if hasattr(attributes, "model_dump"):
        attributes = attributes.model_dump()
    if not isinstance(attributes, dict):
        return None
    provenance = attributes.get("wa_amendment")
    # The profile's base link (rc21) approves the base template's digest, not text: it has no content.
    base = isinstance(provenance, dict) and provenance.get("base") is True
    content = "" if base else amendment_text(attributes)
    if not isinstance(provenance, dict) or not (content or base):
        logger.warning("identity amendment %s has no provenance or no content; not loaded", node.id)
        return None
    try:
        return IdentityAmendment(
            node_id=str(node.id),
            content=str(content),
            # The one the approval signed, recorded with it; before that key existed, the node's own.
            m1_justification=_optional_text(provenance.get(SIGNED_M1_PROVENANCE_KEY))
            or _optional_text(attributes.get("m1_justification")),
            tool_rule=_stored_tool_rule(provenance, node.id),
            wa_id=str(provenance.get("wa_id", "")),
            deferral_id=str(provenance.get("deferral_id", "")),
            granted_at=str(provenance.get("granted_at", "")),
            response_attestation_id=_optional_text(provenance.get("response_attestation_id")),
            amendment_attestation_id=_optional_text(provenance.get("amendment_attestation_id")),
            approved_sha256=_optional_text(provenance.get("approved_sha256")),
            base=base,
        )
    except ValidationError:
        logger.warning("identity amendment %s is malformed; not loaded", node.id)
        return None


class AmendmentsUnreadable(Exception):
    """The amendments, or the signed rows that verify them, could not be read (``strict`` loads only).

    Distinct from "there are none": a caller that narrows by the amendments in force must not read a failed
    load as an empty rule set (that would lift every narrowing).
    """


async def load_identity_amendments(memory_service: Any, *, strict: bool = False) -> List[IdentityAmendment]:
    """Every approved identity amendment, oldest approval first, each checked against its signed rows.

    Per-amendment only. The identity load path goes through
    ``identity_profile.load_identity_profile``, which also checks the whole
    profile and, when it does not verify, leaves no amendment verified.
    """
    if memory_service is None:
        return []
    query = MemoryQuery(
        node_id="*", scope=GraphScope.IDENTITY, type=NodeType.IDENTITY_AMENDMENT, include_edges=False, depth=1
    )
    try:
        nodes = await memory_service.recall(query)
    except Exception as e:  # noqa: BLE001 - a failed read must not take the identity down with it
        logger.warning(f"Failed to load identity amendments: {e}")
        if strict:
            raise AmendmentsUnreadable(f"recall failed: {e}") from e
        return []
    amendments = [a for a in (amendment_from_node(n) for n in nodes or []) if a is not None]
    amendments.sort(key=lambda a: (a.granted_at, a.node_id))
    return await verify_amendments(amendments, strict=strict)


async def verify_amendments(amendments: List[IdentityAmendment], *, strict: bool = False) -> List[IdentityAmendment]:
    """Each amendment, marked ``verified`` only when its held text is the text the WA approved (#1366 F1).

    Eric, 2026-11-18: "WA approves exact bytes". Verified means all of:

    - the held ``content`` hashes to the digest the approval recorded (``approved_sha256``);
    - the WA's signed ``deferral:response:approved:v1`` row, read back from this
      node's store, carries that same ``amendment_digest`` (ciris-server 0.5.250+);
    - the node's signed ``identity_amendment:v1`` row carries it too, and cites
      that response row.

    Anything else, including every amendment approved before exact-bytes
    approval existed, a row this node cannot read and a node without rows, is
    NOT verified. Nothing is dropped here: every stage that renders the
    identity still reads all of them; only the governance block the
    input-ablated consciences read takes the verified ones alone. Stored data
    is never touched.
    """
    from ciris_engine.logic.services.governance.wise_authority.deferral_rows import (
        DeferralRowRefused,
        DeferralRowsUnavailable,
        read_deferral_rows,
        amendment_commitment,
        sha256_hex,
        signed_justification,
    )
    from ciris_engine.schemas.services.authority.deferral_rows import (
        DEFERRAL_APPROVED_DIMENSION,
        IDENTITY_AMENDMENT_DIMENSION,
    )

    candidates = [
        a
        for a in amendments
        if a.approved_sha256 and a.response_attestation_id and a.amendment_attestation_id
    ]
    if not candidates:
        return [a.model_copy(update={"verified": False}) for a in amendments]
    ids: List[str] = []
    for a in candidates:
        ids.extend([str(a.response_attestation_id), str(a.amendment_attestation_id)])
    try:
        rows = await read_deferral_rows(ids)
    except (DeferralRowsUnavailable, DeferralRowRefused) as exc:
        logger.warning(f"identity amendments: signed rows unreadable ({exc}); none verified")
        if strict:
            raise AmendmentsUnreadable(f"signed rows unreadable: {exc}") from exc
        return [a.model_copy(update={"verified": False}) for a in amendments]
    by_id = {row_id: row for row_id, row in zip(ids, rows) if row is not None}

    verified: List[IdentityAmendment] = []
    for a in amendments:
        ok = False
        prev = None
        if any(a is c for c in candidates):
            # A base link's digest is the base template's, held as approved_sha256;
            # an amendment's is its text's.
            # an amendment's is its text's, alone or together with the M-1 justification the approval signed
            # (amendment_commitment): whichever form the recorded digest is.
            # A stored tool rule is part of the commitment: one the digest does not commit to fails it.
            signed_m1 = (
                None
                if a.base
                else signed_justification(a.content, a.m1_justification, a.approved_sha256, a.tool_rule)
            )
            digest = a.approved_sha256 if a.base else amendment_commitment(a.content, signed_m1, a.tool_rule)
            response = by_id.get(str(a.response_attestation_id))
            amendment_row = by_id.get(str(a.amendment_attestation_id))
            prev = amendment_row.prev if amendment_row is not None else None
            ok = (
                a.approved_sha256 == digest
                and not (a.base and prev is not None)
                and response is not None
                and response.dimension == DEFERRAL_APPROVED_DIMENSION
                and response.amendment_digest == digest
                and amendment_row is not None
                and amendment_row.dimension == IDENTITY_AMENDMENT_DIMENSION
                and amendment_row.amendment_digest == digest
                and amendment_row.authorized_by in (None, a.response_attestation_id)
            )
        if not ok:
            logger.info(f"identity amendment {a.node_id}: not verified against the WA's approved digest")
        # Only a justification the signed digest commits to is kept: it is shown to the consciences as verified.
        kept_m1 = (
            signed_justification(a.content, a.m1_justification, a.approved_sha256, a.tool_rule)
            if ok and not a.base
            else None
        )
        # Likewise the tool rule: only a verified amendment's, which its signed digest commits to, has any effect.
        kept_rule = a.tool_rule if ok and not a.base else None
        verified.append(
            a.model_copy(
                update={"verified": ok, "amendment_row_prev": prev, "m1_justification": kept_m1, "tool_rule": kept_rule}
            )
        )
    return verified
