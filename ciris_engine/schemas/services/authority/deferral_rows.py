"""Typed records for the signed CEG rows a Wise Authority deferral leaves (CIRISAgent#1316).

The node (ciris_server >= 0.5.234) builds and signs three rows; the agent only
calls it at the right moments and keeps the returned ids:

- ``deferral:request:v1`` when the agent defers (occurrence key, about the agent);
- ``deferral:response:{approved|rejected}:v1`` when a Wise Authority answers
  (the resolver's OWN key; ``references_attestation_id`` -> the request);
- ``identity_amendment:v1`` when the approved identity change is applied
  (occurrence key; ``authorized_by`` / ``evidence_refs`` -> the response).

The seam that calls the node is
``ciris_engine/logic/services/governance/wise_authority/deferral_rows.py``.
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

#: The row dimensions, as the Constitution (rc10) names them.
DEFERRAL_REQUEST_DIMENSION = "deferral:request:v1"
DEFERRAL_APPROVED_DIMENSION = "deferral:response:approved:v1"
DEFERRAL_REJECTED_DIMENSION = "deferral:response:rejected:v1"
IDENTITY_AMENDMENT_DIMENSION = "identity_amendment:v1"
DEFERRAL_ROW_DIMENSIONS = (
    DEFERRAL_REQUEST_DIMENSION,
    DEFERRAL_APPROVED_DIMENSION,
    DEFERRAL_REJECTED_DIMENSION,
    IDENTITY_AMENDMENT_DIMENSION,
)

#: The node's reason ids the agent branches on.
REASON_UNKNOWN_REQUEST = "deferral.unknown_request"
#: The answer came with no session the node holds: none, or one that has ended meanwhile.
REASON_NOT_SIGNED_IN = "deferral.not_signed_in"
REASON_AMENDMENT_UNAUTHORIZED = "identity_amendment_unauthorized"
REASON_RESPONSE_ALREADY_USED = "deferral.response_already_used"
#: Set by the agent, never by the node: the approval carries no request row id.
REASON_NO_REQUEST_ROW = "deferral.no_request_row"
#: Set by the agent, never by the node: the approval carries no response row.
REASON_NO_RESPONSE_ROW = "deferral.no_response_row"
#: Set by the agent: the node answered with a message that is not "<reason_id>: <text>".
REASON_UNPARSED = "unparsed"
#: Set by the agent: the node did not answer within the call's timeout (an outage).
REASON_TIMEOUT = "deferral.timeout"
#: The node (0.5.250+): the cited response row commits to no amendment digest, or to another one.
#: One identifier across server, persist and CC rc21.
REASON_AMENDMENT_DIGEST_MISMATCH = "amendment_digest_mismatch"
#: The node (0.5.250+): a digest was offered on a rejection.
REASON_DIGEST_ON_REJECTION = "deferral.digest_on_rejection"
#: Set by the agent: the approval names no exact amendment text, so it lands no amendment (#1366 F1).
REASON_NO_APPROVED_TEXT = "identity_amendment.no_approved_text"
#: Set by the agent: the node cannot sign an amendment digest into the response row (< 0.5.250).
REASON_AMENDMENT_DIGEST_UNSUPPORTED = "deferral.amendment_digest_unsupported"
#: Set by the agent: this node has no deferral rows, so an amendment cannot be signed and is not written.
REASON_ROWS_UNAVAILABLE = "deferral.rows_unavailable"
#: Set by the agent: the model wrote an identity_amendment node or its provenance itself (#1366 F2).
REASON_MODEL_PROVENANCE = "identity_amendment.model_supplied_provenance"


class DeferralRowRefusalKind(str, Enum):
    """How the node refused, from the exception class it raised."""

    INVALID = "invalid"  # ValueError: bad input, or an unknown request
    REFUSED = "refused"  # PermissionError: an authority refusal
    OUTAGE = "outage"  # RuntimeError (or a timeout): the store did not answer; not a verdict


class DeferralRowRefusal(BaseModel):
    """The node's ``"<reason_id>: <text>"`` refusal, parsed."""

    reason_id: str = Field(..., description="The node's stable reason id, e.g. deferral.store")
    text: str = Field("", description="The node's explanation")
    kind: DeferralRowRefusalKind = Field(..., description="invalid / refused / outage")

    model_config = ConfigDict(extra="forbid", frozen=True)


class DeferralRowStatus(str, Enum):
    """Whether a deferral got its signed request row."""

    EMITTED = "emitted"  # the node signed and stored it; attestation_id is set
    UNAVAILABLE = "unavailable"  # this node has no deferral rows (server < 0.5.234, or no node)
    FAILED = "failed"  # the node refused or did not answer; the deferral stands without a row


class DeferralRequestRow(BaseModel):
    """The request row's outcome, stored with the deferral at ``context["deferral"]["request_row"]``."""

    status: DeferralRowStatus = Field(..., description="emitted / unavailable / failed")
    attestation_id: Optional[str] = Field(None, description="The deferral:request:v1 row, when emitted")
    reason_id: Optional[str] = Field(None, description="Why there is no row, when it failed")
    room_id: Optional[str] = Field(
        None, description="The room the agent named; None = the node's agent<->owner pair room (until #1300)"
    )

    model_config = ConfigDict(extra="forbid")


class DeferralRowView(BaseModel):
    """One of the rows, read back from the node's own store (``ciris_server.deferral_rows``)."""

    attestation_id: str
    dimension: str = Field(..., description="Which row it is, from the signed envelope, e.g. deferral:request:v1")
    attestation_type: str = Field(..., description="The attestation verb (scores); never the row's identity")
    weight: Optional[float] = None
    attesting_key_id: str = Field(..., description="Who signed it")
    attested_key_id: str = Field(..., description="Whom it is about (the agent's identity)")
    asserted_at: str
    deferral_id: Optional[str] = None
    reason_digest: Optional[str] = None
    references_attestation_id: Optional[str] = Field(None, description="On a response: the request it answers")
    amendment_digest: Optional[str] = None
    authorized_by: Optional[str] = Field(None, description="On an amendment: the approved response")
    evidence_refs: List[str] = Field(default_factory=list)
    room_id: Optional[str] = Field(None, description="The envelope's community_key_id, when the row has a room")
    prev: Optional[str] = Field(
        None,
        description=(
            "On an identity_amendment (rc21, refs.prev): the row id of the amendment it follows. None on the base "
            "link, whose amendment_digest is the base template's digest, and on rows from before rc21."
        ),
    )

    model_config = ConfigDict(extra="forbid")


__all__ = [
    "DEFERRAL_APPROVED_DIMENSION",
    "DEFERRAL_REJECTED_DIMENSION",
    "DEFERRAL_REQUEST_DIMENSION",
    "DEFERRAL_ROW_DIMENSIONS",
    "IDENTITY_AMENDMENT_DIMENSION",
    "REASON_AMENDMENT_DIGEST_UNSUPPORTED",
    "REASON_AMENDMENT_UNAUTHORIZED",
    "REASON_DIGEST_ON_REJECTION",
    "REASON_MODEL_PROVENANCE",
    "REASON_NO_APPROVED_TEXT",
    "REASON_AMENDMENT_DIGEST_MISMATCH",
    "REASON_NO_REQUEST_ROW",
    "REASON_NO_RESPONSE_ROW",
    "REASON_RESPONSE_ALREADY_USED",
    "REASON_ROWS_UNAVAILABLE",
    "REASON_TIMEOUT",
    "REASON_NOT_SIGNED_IN",
    "REASON_UNKNOWN_REQUEST",
    "REASON_UNPARSED",
    "DeferralRequestRow",
    "DeferralRowRefusal",
    "DeferralRowRefusalKind",
    "DeferralRowStatus",
    "DeferralRowView",
]


#: Key, inside an amendment node's ``wa_amendment`` provenance, of the M-1 justification its approval signed
#: together with the text (``deferral_rows.amendment_commitment``).
SIGNED_M1_PROVENANCE_KEY = "signed_m1_justification"
