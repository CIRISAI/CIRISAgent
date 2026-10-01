"""The agent's single blob gate: every stranger's bytes pass here before a model, a parser or a tool sees them.

Contract: CIRISClient ``FSD/MEDIA_EDGE.md`` §9.4 (rules an agent MUST follow) and §9.6 (the checklist), over
CIRISConstitution rc5 CC 5.3.2.5 (full SHA-256 before consumption) and CC 5.3.2.6 (render tier is receiver
policy, computed from verified, sniffed bytes). The tier table is a PORT of CIRISClient ``RenderTier.decide``
(see ``sniff.py``), not a second table.

The checks run in this order, and the first refusal wins:

1. size     — the received length equals the declared ``size`` (§9.4 rule 2), before any hashing;
2. digest   — SHA-256 of the bytes equals the plaintext ``content_digest`` (rule 1). Never ``at_rest_sha256``,
              which is the sealed blob's hash and "NOT a digest of the file's bytes";
3. sniff    — the sniffed essence EQUALS the declared one; a mismatch is a refusal, not a correction (rule 3);
4. polyglot — no second file riding inside (a ZIP directory at the end, bytes after IEND / FFD9);
5. tier     — the tier and the purpose admit the bytes (rules 4–7);
6. caps     — the §3 byte and header-pixel caps for that type;
7. text     — ``text/plain`` only as valid UTF-8, with bidi / zero-width controls made VISIBLE (rule 6).

Two owner rulings (2026-10-01) are explicit, named branches below — search for ``RULING 1`` / ``RULING 2``.
"""

import hashlib
import hmac
import logging
import re
from enum import Enum
from typing import FrozenSet, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.logic.blobs import sniff as _s
from ciris_engine.logic.blobs.policy import (
    MediaPolicy,
    PolicySource,
    aload_media_policy,
    current_media_policy,
    load_media_policy,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BlobPurpose",
    "BlobRefusal",
    "BlobTier",
    "GateVerdict",
    "MediaPolicy",
    "PolicySource",
    "ReasonId",
    "admit_blob",
    "aload_media_policy",
    "load_media_policy",
    "log_refusal",
    "refusal_notice",
]


class BlobPurpose(str, Enum):
    """Why the bytes are being consumed."""

    MODEL_VISION = "model_vision"  # RULING 2: verified, sniffed, in-cap Tier A images to a vision model
    MODEL_TEXT = "model_text"  # text/plain into a prompt
    DOCUMENT_TEXT_EXTRACTION = "document_text_extraction"  # RULING 1: the PDF/DOCX exception
    TOOL_INPUT = "tool_input"  # bytes handed to a tool
    DESCRIBE_ONLY = "describe_only"  # metadata only, never bytes


class BlobTier(str, Enum):
    """CC 5.3.2.6's tiers, as RenderTier's decisions express them (RenderTier.kt:24-45)."""

    A_INLINE = "a_inline"  # Decision.Text / AwaitingNodeRendition: a Tier A essence in the policy table
    #: Tier B is "sender converts to a Tier-A form before hashing; raw arrival = C" (FSD §9.4 rule 5). The
    #: agent only ever holds raw bytes, so the gate never returns B: a raw B format is C_DOWNLOAD.
    B_CONVERT = "b_convert"
    C_DOWNLOAD = "c_download"  # Decision.DownloadOnly: PDF, 3D, raw Tier B, unknown binary, a narrowed-out format
    C_REFUSE = "c_refuse"  # Decision.Refused: HTML, SVG, archives, executables, scripts (RenderTier.kt:224)
    UNCLASSIFIED = "unclassified"  # refused before the bytes were sniffed (size, digest), or DESCRIBE_ONLY


class ReasonId(str, Enum):
    """Stable machine ids for a verdict."""

    ADMITTED = "blob.admitted"
    ADMITTED_DOCUMENT_EXCEPTION = "blob.admitted_document_exception"  # RULING 1
    DESCRIBE_ONLY = "blob.describe_only"
    SIZE_MISMATCH = "blob.size_mismatch"
    DIGEST_MISMATCH = "blob.digest_mismatch"
    UNVERIFIABLE = "blob.unverifiable"
    TYPE_MISMATCH = "blob.type_mismatch"
    POLYGLOT = "blob.polyglot"
    TIER_C = "blob.tier_c"
    PURPOSE_MISMATCH = "blob.purpose_mismatch"
    PROFILE_UNVERIFIED = "blob.profile_unverified"
    OVER_CAP = "blob.over_cap"
    MALFORMED_HEADER = "blob.malformed_header"
    INVALID_UTF8 = "blob.invalid_utf8"


class GateVerdict(BaseModel):
    """The gate's one answer for one blob and one purpose."""

    admitted: bool
    tier: BlobTier
    declared_media_type: Optional[str]
    sniffed_media_type: Optional[str]
    reason_id: str = Field(..., description="Stable machine id, a ReasonId value")
    detail: str = Field(..., description="Human sentence")
    text: Optional[str] = Field(
        default=None,
        description="For an admitted text/plain blob: UTF-8 text with bidi/zero-width controls made VISIBLE",
    )
    digest_verified: bool = Field(default=False, description="True only when the full SHA-256 matched")
    size: int = Field(default=0, description="The received length in bytes")
    policy_source: PolicySource = Field(default=PolicySource.BUILT_IN, description="Which policy table decided")

    model_config = ConfigDict(extra="forbid", frozen=True)


#: Images a vision model may receive (RULING 2). The Tier A image essences of FSD §3. Audio and video are not
#: sent to models: the agent's multimodal path carries images only (``ImageContent`` / ``ImageContentBlock``),
#: and ruling 2 keeps that scope.
_VISION_IMAGES: FrozenSet[str] = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})

#: RULING 1: the only two Tier C formats the agent parses itself.
_EXTRACTION_FORMATS: FrozenSet[str] = frozenset({_s.PDF, _s.DOCX})

#: Tier A formats whose §3 constraints are not about bytes or header pixels: ``video/mp4`` needs ``codecs``
#: (avc1 ≤ L4.1 + mp4a.40.2), dimensions and ``mp4san`` (§3). The gate has no codecs input and runs no MP4
#: parser, so it cannot confirm that profile, and does not pretend to.
_PROFILE_UNCHECKABLE: FrozenSet[str] = frozenset({"video/mp4"})

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _normalise_digest(expected: str) -> Optional[str]:
    """``sha256:<hex>`` / ``sha-256:<hex>`` / ``<hex>`` -> lowercase hex, or None when it is not a SHA-256."""
    value = expected.strip().lower()
    for prefix in ("sha256:", "sha-256:", "sha256-"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return value if _HEX64.match(value) else None


def _tier_of(sniffed: str, policy: MediaPolicy) -> BlobTier:
    """RenderTier.decide's tier (RenderTier.kt:59-64): refuse-set first, then the policy's Tier A, else download."""
    if sniffed in _s.TIER_C_REFUSE:  # :61
        return BlobTier.C_REFUSE
    if sniffed == _s.DOCX:
        # Office is CC 5.3.2.6 "C — refuse"; RenderTier would have called it application/zip (:224).
        return BlobTier.C_REFUSE
    if sniffed in policy.tier_a:  # :59, :63
        return BlobTier.A_INLINE
    return BlobTier.C_DOWNLOAD  # :63


def admit_blob(
    data: bytes,
    *,
    purpose: BlobPurpose,
    declared_media_type: Optional[str],
    declared_size: Optional[int],
    expected_sha256: Optional[str],
    require_digest: bool = True,
    policy: Optional[MediaPolicy] = None,
) -> GateVerdict:
    """Decide whether ``data`` may be consumed for ``purpose``. Never raises on hostile input.

    Args:
        data: The received bytes (plaintext).
        purpose: Why they are being consumed.
        declared_media_type: The sender's / node's label. A claim to compare, never a permission.
        declared_size: The declared ``size``. Required when ``require_digest`` is True (CC 3.3.13: REQUIRED).
        expected_sha256: The plaintext ``content_digest`` (hex, optionally ``sha256:``-prefixed). NEVER
            ``at_rest_sha256``. None means the bytes cannot be verified.
        require_digest: True for node blobs (rule 1). A chat attachment carries no node digest, and its call
            site must pass False EXPLICITLY; the gate never skips the digest on its own. A digest that IS
            given is always checked, whatever this flag says.
        policy: The policy in force; None uses the last loaded one (``load_media_policy``) or the built-in.
    """
    pol = policy if policy is not None else current_media_policy()
    claim = _s.essence(declared_media_type)
    size = len(data)

    def verdict(
        admitted: bool,
        tier: BlobTier,
        reason: ReasonId,
        detail: str,
        *,
        sniffed: Optional[str] = None,
        text: Optional[str] = None,
        verified: bool = False,
    ) -> GateVerdict:
        return GateVerdict(
            admitted=admitted,
            tier=tier,
            declared_media_type=claim,
            sniffed_media_type=sniffed,
            reason_id=reason.value,
            detail=detail,
            text=text,
            digest_verified=verified,
            size=size,
            policy_source=pol.source,
        )

    # DESCRIBE_ONLY: the bytes are not consumed, so they are not even sniffed. The file is described from
    # its row (name, type, size, cohort, custody) — FSD §9.4 rule 4.
    if purpose is BlobPurpose.DESCRIBE_ONLY:
        return verdict(
            False,
            BlobTier.UNCLASSIFIED,
            ReasonId.DESCRIBE_ONLY,
            "Described from its metadata only; the contents are not read.",
        )

    # 1. Size before hash (CC 5.3.2.5; FSD §9.4 rule 2): a mismatch is refused without reading the rest.
    if declared_size is not None:
        if declared_size != size:
            return verdict(
                False,
                BlobTier.UNCLASSIFIED,
                ReasonId.SIZE_MISMATCH,
                f"Received {size} bytes but the file declares {declared_size}; refused before hashing.",
            )
    elif require_digest:
        return verdict(
            False,
            BlobTier.UNCLASSIFIED,
            ReasonId.UNVERIFIABLE,
            "The file declares no size, so its length cannot be checked before hashing (CC 3.3.13: size is REQUIRED).",
        )

    # 2. Full SHA-256 before any decode, parse or model call (CC 5.3.2.5; FSD §9.4 rule 1).
    verified = False
    if expected_sha256 is not None:
        want = _normalise_digest(expected_sha256)
        if want is None:
            return verdict(
                False,
                BlobTier.UNCLASSIFIED,
                ReasonId.UNVERIFIABLE,
                "The stated content digest is not a SHA-256, so the bytes cannot be verified.",
            )
        got = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(got, want):
            return verdict(
                False,
                BlobTier.UNCLASSIFIED,
                ReasonId.DIGEST_MISMATCH,
                "The bytes do not hash to the stated content digest; they were discarded.",
            )
        verified = True
    elif require_digest:
        return verdict(
            False,
            BlobTier.UNCLASSIFIED,
            ReasonId.UNVERIFIABLE,
            "No plaintext content digest was given (node older than 0.5.217, or a file over 64 MiB), "
            "so this file could not be verified and was not read.",
        )

    # 3. Sniff, and sniffed must EQUAL declared (CC 5.3.2.6; RenderTier.kt:49-57, :62-63).
    sniffed = _s.sniff(data)
    if sniffed == _s.ZIP:
        sniffed = _s.refine_zip(data)  # agent extension: name a DOCX so ruling 1 can match it (sniff.py)
    if claim is None:
        # RenderTier.kt:62 — "An absent claim can never EQUAL a sniffed essence, so it never renders."
        return verdict(
            False,
            _tier_of(sniffed, pol),
            ReasonId.TYPE_MISMATCH,
            f"The file declares no type; its bytes look like {sniffed}, and an undeclared file is not read.",
            sniffed=sniffed,
            verified=verified,
        )
    if claim == _s.TEXT_PLAIN and sniffed == _s.OCTET:
        # RenderTier.kt:57 — claimed as text, but not valid UTF-8 (or holds NUL): a replacement would be a guess.
        return verdict(
            False,
            BlobTier.A_INLINE,
            ReasonId.INVALID_UTF8,
            "The file says it is text, but it is not valid UTF-8; it was not repaired or read.",
            sniffed=sniffed,
            verified=verified,
        )
    if claim != sniffed:
        # RenderTier.kt:54-56 (a mismatch) and :63 (an octet-stream claim or unknown bytes never equal).
        return verdict(
            False,
            _tier_of(sniffed, pol),
            ReasonId.TYPE_MISMATCH,
            f"The file says {claim} but its bytes are {sniffed}; a mismatch is a refusal, not a correction.",
            sniffed=sniffed,
            verified=verified,
        )

    # 4. Polyglots: a second file riding inside this one (RenderTier.kt:51-53).
    #    RenderTier runs this BEFORE the type match ("its bytes can also confuse every check below"); the
    #    agent contract orders it after. Both are refusals, so only the reason id can differ.
    polyglot: Optional[str] = None
    if sniffed not in (_s.ZIP, _s.DOCX) and _s.has_zip_directory(data):  # :52
        polyglot = "a ZIP directory sits in its last 64 KB"
    elif _s.has_trailer(sniffed, data):  # :53
        polyglot = "bytes follow the image's own end marker"
    elif sniffed == _s.DOCX and _s.zip_has_trailer(data):  # agent extension (sniff.py)
        polyglot = "bytes follow the document's ZIP directory"
    elif sniffed == _s.PDF and _s.pdf_has_trailer(data):  # agent extension (sniff.py)
        polyglot = "its last 1 KB holds no %%EOF"
    if polyglot is not None:
        return verdict(
            False,
            _tier_of(sniffed, pol),
            ReasonId.POLYGLOT,
            f"A second file rides inside this {sniffed}: {polyglot}.",
            sniffed=sniffed,
            verified=verified,
        )

    # 5. Tier and purpose (FSD §9.4 rules 4-7).
    tier = _tier_of(sniffed, pol)

    if purpose is BlobPurpose.DOCUMENT_TEXT_EXTRACTION:
        # RULING 1 (product owner, 2026-10-01): the agent KEEPS its in-process PDF/DOCX text extraction
        # (``ciris_engine/logic/adapters/document_parser.py``, pypdf / docx2txt). This is a deliberate,
        # DOCUMENTED exception to CC 5.3.2.6 Tier C ("PDF ... C — download"; "Office ... C — refuse") and to
        # FSD §9.4 rule 4. It reaches here only after size, digest, sniffed == declared (a PDF must sniff as
        # %PDF-, a DOCX as an OOXML ZIP) and the polyglot checks; it admits these two formats and nothing else.
        if sniffed not in _EXTRACTION_FORMATS:
            return verdict(
                False,
                tier,
                ReasonId.TIER_C if tier is not BlobTier.A_INLINE else ReasonId.PURPOSE_MISMATCH,
                f"Only PDF and DOCX text is extracted; a {sniffed} file is described from its metadata only.",
                sniffed=sniffed,
                verified=verified,
            )
        if size > pol.extraction_max_bytes:
            return verdict(
                False,
                tier,
                ReasonId.OVER_CAP,
                f"{size} bytes is over the {pol.extraction_max_bytes}-byte cap for document text extraction.",
                sniffed=sniffed,
                verified=verified,
            )
        return verdict(
            True,
            tier,
            ReasonId.ADMITTED_DOCUMENT_EXCEPTION,
            f"Admitted for text extraction under the documented {sniffed} exception to CC 5.3.2.6 Tier C.",
            sniffed=sniffed,
            verified=verified,
        )

    if tier is not BlobTier.A_INLINE:
        # FSD §9.4 rules 4, 5, 8: Tier C (and raw Tier B, which is C) is never decoded, parsed or sent on.
        return verdict(
            False,
            tier,
            ReasonId.TIER_C,
            f"A {sniffed} file is Tier C here: it is described from its metadata and its contents are not read.",
            sniffed=sniffed,
            verified=verified,
        )

    if purpose is BlobPurpose.MODEL_VISION:
        # RULING 2 (product owner, 2026-10-01; FSD §9.4 rule 7 is the agent's to decide): verified, sniffed,
        # in-cap Tier A image ORIGINALS may go to a vision-model provider. Images only — audio and video are
        # not sent to models (the agent's multimodal path carries images alone), and audio/mpeg's ID3 APIC is
        # never decoded because audio/mpeg never reaches a model at all.
        if sniffed not in _VISION_IMAGES:
            return verdict(
                False,
                tier,
                ReasonId.PURPOSE_MISMATCH,
                f"A {sniffed} file is not an image, and only images are sent to a vision model.",
                sniffed=sniffed,
                verified=verified,
            )
    elif purpose is BlobPurpose.MODEL_TEXT:
        if sniffed != _s.TEXT_PLAIN:
            return verdict(
                False,
                tier,
                ReasonId.PURPOSE_MISMATCH,
                f"A {sniffed} file is not text, so it does not go into a prompt as text.",
                sniffed=sniffed,
                verified=verified,
            )
    elif purpose is BlobPurpose.TOOL_INPUT:
        if sniffed in _PROFILE_UNCHECKABLE:
            return verdict(
                False,
                tier,
                ReasonId.PROFILE_UNVERIFIED,
                f"A {sniffed} file is Tier A only in the avc1/mp4a profile, which this gate cannot confirm.",
                sniffed=sniffed,
                verified=verified,
            )

    # 6. Caps (FSD §3), from the header, before anything decodes.
    cap = pol.tier_a[sniffed]
    if size > cap.max_bytes:
        return verdict(
            False,
            tier,
            ReasonId.OVER_CAP,
            f"{size} bytes is over the {cap.max_bytes}-byte cap for {sniffed}.",
            sniffed=sniffed,
            verified=verified,
        )
    if cap.max_pixels is not None:
        dims = _s.image_dimensions(sniffed, data)
        if dims is None:
            return verdict(
                False,
                tier,
                ReasonId.MALFORMED_HEADER,
                f"The {sniffed} header does not state its size, so its pixel cap cannot be checked.",
                sniffed=sniffed,
                verified=verified,
            )
        pixels = dims[0] * dims[1]
        if pixels > cap.max_pixels:
            return verdict(
                False,
                tier,
                ReasonId.OVER_CAP,
                f"{dims[0]}x{dims[1]} is {pixels} pixels, over the {cap.max_pixels}-pixel cap for {sniffed}.",
                sniffed=sniffed,
                verified=verified,
            )

    # 7. Text: valid UTF-8 only, controls made visible (CC 5.3.2.6 text/plain row; RenderTier.kt:65-67).
    text: Optional[str] = None
    if sniffed == _s.TEXT_PLAIN:
        decoded = _s.decode_utf8(data)
        if decoded is None:
            return verdict(
                False,
                tier,
                ReasonId.INVALID_UTF8,
                "The text is not valid UTF-8; it was not repaired or read.",
                sniffed=sniffed,
                verified=verified,
            )
        text = _s.show_controls(decoded.removeprefix("﻿"))

    return verdict(
        True,
        tier,
        ReasonId.ADMITTED,
        f"Admitted: {sniffed}, {'verified' if verified else 'unverified (no node digest)'}, within its caps.",
        sniffed=sniffed,
        text=text,
        verified=verified,
    )


class BlobRefusal(BaseModel):
    """A refused blob and the name it arrived under — collected by call sites so a refusal is never silent."""

    name: Optional[str] = Field(default=None, description="The sender's filename, display only")
    verdict: GateVerdict

    model_config = ConfigDict(extra="forbid", frozen=True)

    def notice(self) -> str:
        """The sentence this refusal leaves in the conversation."""
        return refusal_notice(self.verdict, self.name)


def log_refusal(verdict: GateVerdict, *, where: str, name: Optional[str] = None) -> None:
    """One log line per refusal, so a refused attachment is never a silent drop."""
    if verdict.admitted:
        return
    logger.warning(
        "[BLOB-GATE] %s refused %s: %s (%s; declared=%s sniffed=%s size=%d policy=%s)",
        where,
        repr(name) if name else "a blob",
        verdict.reason_id,
        verdict.detail,
        verdict.declared_media_type,
        verdict.sniffed_media_type,
        verdict.size,
        verdict.policy_source.value,
    )


def refusal_notice(verdict: GateVerdict, name: Optional[str]) -> str:
    """The sentence a refused attachment leaves in the conversation."""
    # The name is the sender's text too: its controls are shown, not obeyed.
    label = _s.show_controls(name) if name else "attachment"
    return f"[Attachment '{label}' not read: {verdict.detail} ({verdict.reason_id})]"
