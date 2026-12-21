"""Node ownership as the agent reads it: every node is claimed by a named human.

An agent cannot run without a named human for its node. The node holds the
answer (its owner-binding); `ciris_engine.logic.utils.node_ownership` reads it
and the processor start, intake, the act gate and setup completion all gate on
that one reading.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field

from ciris_engine.schemas.services.authority_core import WARole

#: The error token for every refusal on an unowned node (intake 423, setup 409, act refusal).
NODE_UNCLAIMED_ERROR = "node_unclaimed"

#: The file the node writes its one-time claim PIN to while it is unowned,
#: relative to CIRIS_HOME. The location is said out loud; the PIN never is.
CLAIM_PIN_FILE_NAME = "claim_pin"

#: A FRESH node: the route that claims it with that PIN (what the wizard and CIRISManager post).
CLAIM_ROUTE = "POST /v1/setup/claim-remote"

#: An UPGRADED node that already has a ROOT: setup/root is closed and the node
#: mints no PIN, so the existing owner, signed in, mints a federation ID and
#: re-roots the node on a fed-ID owner-binding, in this order.
UPGRADE_CLAIM_ROUTES = ("POST /v1/self/identity", "POST /v1/self/upgrade-owner")


class NodeOwnershipReading(str, Enum):
    """What one read of the node's ownership found."""

    OWNED = "owned"
    #: The node answered: it has no owner.
    UNOWNED = "unowned"
    #: The node has not named its own key yet (compose not done).
    NO_NODE_KEY = "no_node_key"
    #: The node named its key but is still starting, so its owner reading is not in yet. Not "unowned": on a
    #: restart the key is on disk before compose reads the owner binding (2026-12-19, server 0.7.4 check).
    NODE_STARTING = "node_starting"
    #: No in-process persist engine to ask.
    NO_ENGINE = "no_engine"
    READ_ERROR = "read_error"
    READ_TIMEOUT = "read_timeout"
    #: CIRIS_NODE_FOLD=false: no node in this process, so no owner. Held like
    #: any other unowned reading; there are no deployments without nodes.
    NO_NODE = "no_node"


class NodeOwnership(BaseModel):
    """One ownership reading. Anything that is not a definite owner is unclaimed (fail closed)."""

    reading: NodeOwnershipReading
    owner_key_id: Optional[str] = Field(None, description="The node's single responsible owner, when owned")
    node_key_id: Optional[str] = Field(None, description="The node key the owner-binding was asked about")
    read_error: Optional[str] = Field(None, description="Why the read could not tell, when it could not")
    read_at: datetime
    claim_pin_file: str = Field(..., description="Where the node writes its claim PIN (the location, never the PIN)")
    claim_route: str = Field(CLAIM_ROUTE, description="The route that claims a fresh node with the PIN")
    upgrade_claim_routes: List[str] = Field(
        default_factory=lambda: list(UPGRADE_CLAIM_ROUTES),
        description="The routes, in order, by which an upgraded node's existing ROOT owner claims it",
    )

    @property
    def unclaimed(self) -> bool:
        """True when the agent must hold: every reading except OWNED."""
        return self.reading != NodeOwnershipReading.OWNED

    def unclaimed_message(self) -> str:
        """What is missing and how to supply it. Names the PIN file, never its contents."""
        if self.reading in (NodeOwnershipReading.NODE_STARTING, NodeOwnershipReading.NO_NODE_KEY):
            return "The node is still starting; the agent waits until it has read its owner."
        why = f" ({self.reading.value}{f': {self.read_error}' if self.read_error else ''})"
        return (
            f"This node has no owner{why}. An agent does not run on an unowned node. To claim it: on a fresh "
            f"node, the deployer uses the one-time PIN the node wrote to {self.claim_pin_file}, via "
            f"{self.claim_route}; on an upgraded node that already has a ROOT (no PIN is minted), the existing "
            f"owner signs in and calls {' then '.join(self.upgrade_claim_routes)}."
        )


#: The error token when setup completion is refused because the owner's signature would not verify now.
OWNER_NOT_VERIFIABLE_ERROR = "owner_not_verifiable"

#: The first ciris-server that exposes ``owner_standing()``.
OWNER_STANDING_MIN_SERVER = "0.6.0"

#: Reasons the agent supplies when the node gave no reading (persist's own tokens are passed through as they are).
OWNER_STANDING_UNAVAILABLE = "owner_standing_unavailable"  # the server has no owner_standing(): too old
OWNER_STANDING_UNREADABLE = "owner_standing_unreadable"  # the read raised or timed out: could not check yet
OWNER_STANDING_NO_NODE = "no_node"  # CIRIS_NODE_FOLD=false


class SetupRefusal(BaseModel):
    """The ``detail`` of a 409 from setup completion: the node has no owner, or its owner's signature would not
    verify now. Nothing was written; setup stays open."""

    error: str = Field(..., description="node_unclaimed | owner_not_verifiable")
    message: str = Field(..., description="For logs; a client draws its own text from error and reason")
    reason: Optional[str] = Field(
        None,
        description="owner_not_verifiable only: the node's own token, or owner_standing_unreadable (ask again), "
        "owner_standing_unavailable (server older than 0.6.0: asking again cannot succeed), no_node (same)",
    )
    checked: Optional[bool] = Field(None, description="owner_not_verifiable only: false when the node was not asked")
    owner_identity_ref: Optional[str] = Field(None, description="owner_not_verifiable only: the owner, when known")
    claim_pin_file: Optional[str] = Field(None, description="node_unclaimed only")
    claim_route: Optional[str] = Field(None, description="node_unclaimed only")
    upgrade_claim_routes: Optional[List[str]] = Field(None, description="node_unclaimed only")


class SetupRefusalBody(BaseModel):
    detail: SetupRefusal


class OwnerStanding(BaseModel):
    """Whether the node's owner binding is in place and usable now, as ``ciris_server.owner_standing()`` reports it.

    Eric, 2026-12-04: "agent only comes out of setup after a binding is in place". ``verifiable`` is True only when
    the node has a live owner binding AND persist's composite verification would accept that owner's signature now.
    Anything else keeps setup open. ``checked`` is False when the node could not be asked (the read raised, timed
    out, or the server is too old to have the read): that is "not yet", never a yes and never a settled no.
    """

    identity_ref: Optional[str] = Field(None, description="The owner's identity reference; None on an unclaimed node")
    verifiable: bool = Field(..., description="The owner binding is live and the owner's signature would verify now")
    reason: Optional[str] = Field(None, description="Why not: persist's token (e.g. node_unclaimed), or the agent's")
    checked: bool = Field(True, description="False when the node could not be asked; the answer is then 'not yet'")
    detail: Optional[str] = Field(None, description="What went wrong when the node could not be asked")
    claim_message: Optional[str] = Field(
        None, description="How to claim the node, set only when the ownership read itself found no owner"
    )

    def refusal_message(self) -> str:
        """What is missing, with the reason token first."""
        if self.claim_message:
            return self.claim_message
        token = self.reason or OWNER_NOT_VERIFIABLE_ERROR
        if self.reason == OWNER_STANDING_UNAVAILABLE:
            return (
                f"{token}: this ciris-server has no owner_standing(); agent 3.0 needs ciris-server "
                f">= {OWNER_STANDING_MIN_SERVER}. Setup stays open."
            )
        if not self.checked:
            return f"{token}: could not check the owner's standing yet ({self.detail or 'no answer'}). Setup stays open; try again."
        who = self.identity_ref or "no owner"
        return (
            f"{token}: the node's owner binding is not in place or the owner's signature would not verify now "
            f"(owner: {who}). Setup stays open until it is."
        )


class NodeOwnerRecord(BaseModel):
    """The node-claimed owner, as `ciris_server.owner_record()` reports it (CIRISServer 0.5.234).

    Every value comes from the node's founding ROOT WaCert; the substrate invents
    none of them, and neither does the agent. The brain's user table holds no row
    for this identity (the node owns identity), so this is the only source.
    """

    wa_id: str = Field(..., description="The founding ROOT WaCert's wa_id (a substrate session's user_id)")
    name: str = Field(..., description="The WaCert's name")
    role: WARole = Field(..., description="The WaCert's role (persist WaRole, lowercase on the wire)")
    user_role: Optional[str] = Field(None, description="The session role the node grants (e.g. 'SYSTEM_ADMIN')")
    created_at: datetime = Field(..., description="When the WaCert was created")
    owner_key_id: Optional[str] = Field(None, description="owner_of(node): the bound fedID; null for a legacy ROOT")
    auth_type: str = Field(..., description="The WaCert's token type: standard | session | api_key | oauth | service")
    has_password: bool = Field(..., description="Whether the WaCert carries a password hash")
    oauth_provider: Optional[str] = Field(None, description="The WaCert's OAuth provider, when it has one")


__all__ = [
    "CLAIM_PIN_FILE_NAME",
    "CLAIM_ROUTE",
    "NODE_UNCLAIMED_ERROR",
    "OWNER_NOT_VERIFIABLE_ERROR",
    "OWNER_STANDING_MIN_SERVER",
    "OWNER_STANDING_NO_NODE",
    "OWNER_STANDING_UNAVAILABLE",
    "OWNER_STANDING_UNREADABLE",
    "OwnerStanding",
    "SetupRefusal",
    "SetupRefusalBody",
    "UPGRADE_CLAIM_ROUTES",
    "NodeOwnerRecord",
    "NodeOwnership",
    "NodeOwnershipReading",
]
