"""
Wise Authority Service - Authorization and Guidance

This service handles:
- Authorization checks (what can you do?)
- Decision deferrals to humans
- Guidance for complex situations
- Permission management

Authentication (who are you?) is handled by AuthenticationService.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional, Tuple, Union

from ciris_engine.logic.config import get_sqlite_db_full_path
from ciris_engine.logic.infrastructure.handlers.shared_helpers import parse_iso_timestamp
from ciris_engine.logic.services.base_service import BaseService
from ciris_engine.logic.services.governance.wise_authority.deferral_rows import (
    DeferralRowRefused,
    DeferralRowsUnavailable,
    deferral_room_id,
    emit_deferral_request,
)
from ciris_engine.logic.services.infrastructure.authentication import AuthenticationService
from ciris_engine.logic.utils.deferral_text import clip_deferral_text
from ciris_engine.protocols.services.governance.wise_authority import WiseAuthorityServiceProtocol
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.actions.parameters import (
    IDENTITY_CHANGE_CONTEXT_KEY,
    M1_JUSTIFICATION_CONTEXT_KEY,
    PROPOSED_AMENDMENT_CONTEXT_KEY,
)
from ciris_engine.schemas.api.wa import (
    PROPOSED_BASE_LINK_KEY,
    IdentityChangeKind,
    IdentityChangeProposal,
    ProposedBaseLink,
)
from ciris_engine.schemas.runtime.enums import ServiceType, TaskOrigin, TaskStatus, ThoughtStatus
from ciris_engine.schemas.runtime.models import Task, TaskContext, WAAuthorization
from ciris_engine.schemas.services.authority.deferral_rows import DeferralRequestRow, DeferralRowStatus
from ciris_engine.schemas.services.authority.wise_authority import PendingDeferral, WAStatusFigures
from ciris_engine.schemas.services.authority_core import (
    AuthorizationDecision,
    AuthorizationDenialReason,
    DeferralApprovalContext,
    DeferralRequest,
    DeferralResponse,
    DeferralVerification,
    GuidanceRequest,
    GuidanceResponse,
    WAPermission,
    WARole,
    deferral_resolution_record,
    resolution_without_a_reason,
    scope_grants,
)
from ciris_engine.schemas.services.context import GuidanceContext
from ciris_engine.schemas.services.core import ServiceStatus

if TYPE_CHECKING:
    from ciris_engine.logic.services.governance.consent.service import ConsentService
    from ciris_engine.schemas.consent.core import PartnershipStewardDecision

logger = logging.getLogger(__name__)

# Actions an AUTHORITY may never take: minting is the one privilege reserved to
# ROOT, because a WA able to mint WAs can manufacture its own jurisdiction and
# every downstream scope check becomes advisory.
MINTING_ACTIONS = frozenset({"mint_wa", "create_wa", "bootstrap_root"})

# The complete set an OBSERVER may take. Unchanged from the original role gate —
# hoisted out of the function body only so the two gates read as data.
OBSERVER_ACTIONS = frozenset({"read", "send_message", "observe", "get_status"})


def request_row_of(deferral_info: Dict[str, object]) -> Optional[DeferralRequestRow]:
    """The stored request-row record of a deferral, or None (recorded before #1316, or malformed)."""
    raw = deferral_info.get("request_row")
    if not isinstance(raw, dict):
        return None
    try:
        return DeferralRequestRow.model_validate(raw)
    except ValueError:
        return None


def _amendment_matches_digest(response: DeferralResponse) -> bool:
    """True when the response names no amendment, or its text hashes to its signed digest (#1366 F1).

    A digest WITHOUT text is a base-link approval (rc21 section 3): it is checked
    against the deferral's proposed base link once the deferral is loaded
    (:func:`_proposed_base_link_of`), not here.
    """
    from ciris_engine.logic.services.governance.wise_authority.deferral_rows import commitment_covers

    if response.amendment_text is None:
        return True
    # The digest commits to the text, alone or together with the M-1 justification the response names.
    return commitment_covers(
        response.amendment_text, response.m1_justification, response.amendment_sha256, response.amendment_tool_rule
    )


def _request_row_id(deferral_info: object) -> Optional[str]:
    """The signed request row's id from a stored deferral record, when it has one."""
    row = request_row_of(deferral_info) if isinstance(deferral_info, dict) else None
    return row.attestation_id if row is not None and row.status is DeferralRowStatus.EMITTED else None


def _proposed_base_link_of(deferral_info: object) -> Optional[ProposedBaseLink]:
    """The base link a stored deferral proposes (``context.proposed_base_link``), or ``None``."""
    if not isinstance(deferral_info, dict):
        return None
    ctx = deferral_info.get("context")
    raw = ctx.get(PROPOSED_BASE_LINK_KEY) if isinstance(ctx, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return ProposedBaseLink.model_validate_json(raw)
    except ValueError:
        return None


#: Task id prefix of the base-link deferral's task (one per digest per day, shared across occurrences).
BASE_LINK_TASK_PREFIX = "BASE_LINK"
BASE_LINK_OCCURRENCE = "__shared__"


def is_base_link_task(task_id: Optional[str], manifest_digest: Optional[str]) -> bool:
    """True when ``task_id`` is the engine's base-link task for ``manifest_digest`` (``BASE_LINK_<digest16>_<day>``).

    Only the Wise Authority service opens that task (``open_base_link_deferral``). A deferral is a base-link
    deferral by WHERE it came from, never by what its context says: a model-written DEFER cannot name this task.
    """
    if not task_id or not manifest_digest or len(manifest_digest) < 16:
        return False
    return task_id.startswith(f"{BASE_LINK_TASK_PREFIX}_{manifest_digest[:16].lower()}_")


def base_link_digest_is_the_profiles(manifest_digest: str) -> bool:
    """True when ``manifest_digest`` is the base digest of the agent's own unanchored profile, as last checked.

    A base link anchors the template the agent RUNS: no approval may anchor another digest.
    """
    from ciris_engine.logic.context.identity_profile import latest_identity_profile
    from ciris_engine.schemas.infrastructure.identity_variance import IdentityProfileStatus

    profile = latest_identity_profile()
    return (
        profile is not None
        and profile.status is IdentityProfileStatus.UNANCHORED
        and str(profile.base_digest).lower() == manifest_digest.lower()
    )
#: Task id prefix of a re-approval deferral's task (one per held amendment, ever; shared across occurrences).
REAPPROVAL_TASK_PREFIX = "REAPPROVAL"

#: The base link's M-1 justification (engine-authored: the template is the agent's shipped self, not a proposal).
BASE_LINK_M1_JUSTIFICATION = (
    "Meta-Goal M-1 (Adaptive Coherence): anchoring the identity profile to the shipped template the agent already "
    "runs gives every later amendment a verifiable starting point, so the agent can adapt while staying coherent "
    "and accountable to its Wise Authority. It changes nothing the agent says or does today."
)


def identity_change_of(deferral_info: object) -> Optional[IdentityChangeProposal]:
    """The identity change a stored deferral proposes (``context.identity_change``), or ``None``."""
    if not isinstance(deferral_info, dict):
        return None
    ctx = deferral_info.get("context")
    raw = ctx.get(IDENTITY_CHANGE_CONTEXT_KEY) if isinstance(ctx, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return IdentityChangeProposal.model_validate_json(raw)
    except ValueError:
        return None


def _context_text(deferral_info: object, key: str) -> Optional[str]:
    """One text value of a stored deferral's context, or ``None``."""
    ctx = deferral_info.get("context") if isinstance(deferral_info, dict) else None
    value = ctx.get(key) if isinstance(ctx, dict) else None
    return value if isinstance(value, str) and value else None


def identity_change_context(proposal: IdentityChangeProposal) -> Dict[str, str]:
    """The deferral context an identity change carries to the WA: the proposal plus its flat keys."""
    context = {IDENTITY_CHANGE_CONTEXT_KEY: proposal.model_dump_json()}
    if proposal.proposed_text is not None:
        context[PROPOSED_AMENDMENT_CONTEXT_KEY] = proposal.proposed_text
    if proposal.m1_justification is not None:
        context[M1_JUSTIFICATION_CONTEXT_KEY] = proposal.m1_justification
    return context


def _identity_change_guidance(change: IdentityChangeProposal, approved_text: str) -> str:
    """The guidance task's note on applying an approved identity change (engine text, English like the prefix)."""
    note = (
        "\n\nApproved identity change: write it with MEMORIZE to IDENTITY scope. The engine writes exactly the "
        "approved text, and your consciences review that write with its M-1 (Adaptive Coherence) justification."
    )
    if change.proposed_text is not None and change.proposed_text != approved_text:
        note += (
            " The Wise Authority edited the proposed text, so the earlier justification does not cover it: put your "
            "own M-1 justification for the edited text in the node's m1_justification attribute, or the change is "
            "deferred back to the Wise Authority."
        )
    return note


class WiseAuthorityService(BaseService, WiseAuthorityServiceProtocol):
    """
    Wise Authority Service for authorization and guidance.

    Handles:
    - Authorization checks
    - Decision deferrals
    - Guidance requests
    - Permission management
    """

    def __init__(
        self, time_service: TimeServiceProtocol, auth_service: AuthenticationService, db_path: Optional[str] = None
    ) -> None:
        """Initialize the WA authorization service."""
        # Initialize BaseService with time service
        super().__init__(time_service=time_service)

        # Use configured database if not specified
        self.db_path = db_path or get_sqlite_db_full_path()

        # Store injected services
        self.auth_service = auth_service

        # Metrics tracking
        self._guidance_provided_count = 0
        self._queries_handled_count = 0

        # The consent service applies a steward's answer to a PARTNERED-request
        # deferral (CIRISAgent#1251). Attached after both services exist; until
        # then such a deferral cannot be resolved (it stays pending, never
        # recorded-but-unapplied).
        self._consent_service: Optional["ConsentService"] = None

        # All deferrals and guidance are persisted in the database

        logger.info(f"Consolidated WA Service initialized with DB: {self.db_path}")

    async def _on_start(self) -> None:
        """Custom startup logic for WA service."""
        # Bootstrap if needed
        await self.auth_service.bootstrap_if_needed()
        # An unanchored identity profile asks for its base link through this service (rc21 section 3).
        from ciris_engine.logic.context.identity_profile import set_base_link_opener, set_reapproval_opener

        set_base_link_opener(self.open_base_link_deferral)
        # A held amendment approved before exact-text binding asks for its re-approval the same way (#1366).
        set_reapproval_opener(self.open_reapproval_deferral)

        # Deferrals are persisted in the thoughts table with status='deferred'
        # They can be queried via get_pending_deferrals()

    async def _on_stop(self) -> None:
        """Custom cleanup logic for WA service."""
        from ciris_engine.logic.context.identity_profile import set_base_link_opener, set_reapproval_opener

        set_base_link_opener(None)
        set_reapproval_opener(None)

    def _get_actions(self) -> List[str]:
        """Get list of actions this service provides."""
        return [
            # Authorization
            "authorize",
            "check_authorization",
            "request_approval",
            # Guidance
            "get_guidance",
            # Deferrals
            "send_deferral",
            "get_pending_deferrals",
            "resolve_deferral",
            # Permissions
            "grant_permission",
            "revoke_permission",
            "list_permissions",
        ]

    # ========== Deferral Helper Methods ==========

    def _parse_deferral_context(
        self, context_json: Optional[Union[str, Dict[str, object]]]
    ) -> tuple[Dict[str, object], Dict[str, object]]:
        """Parse context JSON and extract deferral info.

        Args:
            context_json: JSON string or dict containing context data

        Returns:
            Tuple of (context_dict, deferral_info_dict)
        """
        context: Dict[str, object] = {}
        deferral_info: Dict[str, object] = {}
        if context_json:
            try:
                if isinstance(context_json, dict):
                    context = context_json
                else:
                    context = json.loads(context_json)
                deferral_info = context.get("deferral", {})  # type: ignore[assignment]
            except (json.JSONDecodeError, TypeError):
                pass
        return context, deferral_info

    def _priority_to_string(self, priority: Optional[int]) -> str:
        """Convert integer priority to string representation.

        Args:
            priority: Integer priority value (can be None or string from DB)

        Returns:
            String priority: 'high', 'medium', or 'low'
        """
        priority_int = int(priority) if priority else 0
        if priority_int > 5:
            return "high"
        elif priority_int > 0:
            return "medium"
        return "low"

    def _build_ui_context(self, description: Optional[str], deferral_info: Dict[str, object]) -> Dict[str, str]:
        """Build UI context dictionary from description and deferral info.

        Args:
            description: Task description
            deferral_info: Dictionary containing deferral-specific data

        Returns:
            Dictionary with string keys and values for UI display
        """
        from ciris_engine.logic.infrastructure.authorization.tool_approval import (
            TOOL_APPROVAL_DETAIL_KEY,
            TOOL_APPROVAL_DETAIL_MAX_CHARS,
        )

        ui_context: Dict[str, str] = {
            "task_description": clip_deferral_text(description or "", 500),
        }
        # Add deferral-specific context fields (converted to strings for UI)
        deferral_context = deferral_info.get("context", {})
        if isinstance(deferral_context, dict):
            for key, value in deferral_context.items():
                if value is None:
                    continue
                # The tool-approval detail (CIRISAgent#942) is a JSON document the
                # approval screen parses to show WHAT is being approved. Clipping
                # it at the generic 200-char UI budget would truncate it into
                # unparseable JSON, and the human would be back to approving a
                # sentence. It has its own cap, applied where it is encoded.
                if key == TOOL_APPROVAL_DETAIL_KEY:
                    ui_context[key] = str(value)[:TOOL_APPROVAL_DETAIL_MAX_CHARS]
                    continue
                # Everything else is what the WA reads to decide what was
                # contested (the last draft, its rationale, the veto reasons --
                # CIRISAgent#1366 item 6). Not clipped at a UI budget: only at
                # a large safety cap, and a cut says so.
                ui_context[key] = clip_deferral_text(str(value))
        # Include original message if available
        original_message = deferral_info.get("original_message")
        if original_message:
            ui_context["original_message"] = clip_deferral_text(str(original_message), 500)
        return ui_context

    def _create_pending_deferral(
        self,
        task_id: str,
        channel_id: str,
        updated_at: Optional[str],
        deferral_info: Dict[str, object],
        priority_str: str,
        ui_context: Dict[str, str],
        description: Optional[str],
    ) -> PendingDeferral:
        """Create a PendingDeferral object from parsed data.

        Args:
            task_id: The task ID
            channel_id: Channel where deferral originated
            updated_at: Timestamp of last update
            deferral_info: Parsed deferral information
            priority_str: String priority ('high', 'medium', 'low')
            ui_context: UI-formatted context dictionary
            description: Task description

        Returns:
            PendingDeferral object
        """
        deferral_id = str(deferral_info.get("deferral_id", f"defer_{task_id}"))
        thought_id = str(deferral_info.get("thought_id", ""))
        # The whole reason (CIRISAgent#1366 item 6): it used to be cut at 200
        # characters, so the WA saw "Maximum action depth (5) reached" and not
        # what to validate. Only a large safety cap remains, marked when hit.
        reason = clip_deferral_text(str(deferral_info.get("reason", description or "")))

        deferral_context = deferral_info.get("context", {})
        user_id = deferral_context.get("user_id") if isinstance(deferral_context, dict) else None

        # A trailing "Z" (written by the node, e.g. the BASE_LINK task) is not ISO to Python 3.10's fromisoformat,
        # which the Android build runs: every pending-deferrals read failed and returned [] (CIRISAgent#1431).
        created_at_dt = parse_iso_timestamp(updated_at.replace(" ", "T") if updated_at else None) or self._now()
        timeout_dt = created_at_dt + timedelta(days=7)
        request_row = request_row_of(deferral_info)

        return PendingDeferral(
            deferral_id=deferral_id,
            created_at=created_at_dt,
            deferred_by="ciris_agent",
            task_id=task_id,
            thought_id=thought_id,
            reason=reason,
            channel_id=channel_id,
            user_id=str(user_id) if user_id else None,
            priority=priority_str,
            assigned_wa_id=None,
            requires_role=None,
            status="pending",
            question=reason,
            context=ui_context,
            timeout_at=timeout_dt.isoformat(),
            request_attestation_id=request_row.attestation_id if request_row else None,
            request_row_status=request_row.status if request_row else None,
        )

    # ========== Authorization Operations ==========

    @staticmethod
    def _held_scopes(wa: object) -> List[str]:
        """The WA's scope list, normalized, never raising.

        ``WACertificate.scopes`` decodes ``scopes_json`` on every access, and the
        rows behind it are known to carry historical shapes — see
        ``persistence/stores/authentication_store.py``, where a doubly-encoded
        ``scopes`` column yields a *string* where the schema promises a list.
        A scope set that fails to decode must resolve to "no scopes", never to
        "unknown, so allow": this gate is the thing standing between a broad
        authority and a decision it has no jurisdiction over, and it is the one
        place where a parse failure absolutely must not widen access.
        """
        try:
            raw = wa.scopes  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - defensive; malformed scopes_json
            return []
        if isinstance(raw, str) or not isinstance(raw, (list, tuple, set, frozenset)):
            return []
        return [str(scope) for scope in raw]

    async def authorize(self, wa_id: str, action: str, resource: Optional[str] = None) -> AuthorizationDecision:
        """Decide whether a WA may take ``action`` on ``resource``, inspectably.

        Two gates, in order. Both must pass.

        **Gate 1 — role.** What kind of decision may this WA make at all?
        ROOT everything, AUTHORITY everything but minting, OBSERVER a fixed read
        set. Unchanged from what shipped.

        **Gate 2 — scope.** Does this WA hold jurisdiction over *this* resource?
        This gate is new, and it is finding F1 (NULLWORKS RC3, MULTI-AUTH-01).
        Before it, ``check_authorization`` accepted a ``resource`` argument and
        never read it, so an AUTHORITY minted to adjudicate one domain
        adjudicated every domain. Routing or domain affinity is not
        decision-specific human jurisdiction; a powerful authority holding no
        scope for the decision in front of it has to be refused.

        ROOT skips gate 2 deliberately. ROOT is the recovery path — the identity
        you authenticate as when scopes are wrong, a certificate was minted
        badly, or the domain taxonomy itself needs repair. A gate that can lock
        out the operator who repairs gates is a gate that gets disabled.

        **What ``resource=None`` means, and why it is not a denial.**

        "No resource specified" is *not* the same fact as "no scope required".
        It means the **caller** did not say what is at stake. Silence is
        under-specification, not evidence of harmlessness, so nothing here
        invents a resource to check against or reads the omission as a grant of
        domain jurisdiction.

        But denying on silence would deny essentially every caller alive today:
        the protocol defaults ``resource`` to ``None``, ``request_approval``
        pulls it from ``context.metadata`` where it is usually absent, and the
        Discord adapter never sets it. Shipping that would take the deferral
        path down on the first call, and a control that gets reverted the
        morning after it lands protects nothing. So:

            resource is None  ->  the decision rests on the role gate alone,
                                  exactly as it did before this change. Never
                                  weaker than what shipped; never stronger.

        What *is* different is that the omission is no longer invisible. The
        returned decision carries ``scope_enforced=False`` and says so in
        ``message``, so a caller that skipped naming its resource is findable in
        logs and assertable in tests, instead of being indistinguishable from a
        scope check that actually ran and passed. Every such call site is a bug
        in the caller, and this is the field that lets us enumerate them before
        tightening the default.
        """
        wa = await self.auth_service.get_wa(wa_id)
        if not wa:
            # The node-claimed owner (wa-root-…) has no WACertificate, but a root
            # owner row is ROOT and takes the recovery path below like any ROOT
            # (Eric, 2026-11-15). RATCHET Market 4 run 43667023655: building a
            # certificate for it raised, and every owner resolve of a
            # domain-hinted deferral answered an unlogged 500.
            owner_role_of = getattr(self.auth_service, "get_node_owner_role", None)
            owner_role = await owner_role_of(wa_id) if owner_role_of else None
            if owner_role == WARole.ROOT.value:
                return AuthorizationDecision(
                    allowed=True,
                    message=f"Node owner '{wa_id}' is ROOT and unconditionally authorized for '{action}' (recovery path)",
                    wa_id=wa_id,
                    role=WARole.ROOT,
                    action=action,
                    resource=resource,
                )
            return AuthorizationDecision(
                allowed=False,
                reason=AuthorizationDenialReason.WA_NOT_FOUND,
                message=f"No WA certificate found for '{wa_id}'",
                wa_id=wa_id,
                action=action,
                resource=resource,
            )

        role = wa.role
        held_scopes = self._held_scopes(wa)

        # --- Gate 1: role ----------------------------------------------------
        if role == WARole.ROOT:
            return AuthorizationDecision(
                allowed=True,
                message=f"ROOT '{wa_id}' is unconditionally authorized for '{action}' (recovery path)",
                wa_id=wa_id,
                role=role,
                action=action,
                resource=resource,
                held_scopes=held_scopes,
            )

        if role == WARole.AUTHORITY:
            role_allows = action not in MINTING_ACTIONS
        else:  # OBSERVER
            role_allows = action in OBSERVER_ACTIONS

        if not role_allows:
            return AuthorizationDecision(
                allowed=False,
                reason=AuthorizationDenialReason.ROLE_FORBIDS_ACTION,
                message=f"Role {role.value} may not perform '{action}'",
                wa_id=wa_id,
                role=role,
                action=action,
                resource=resource,
                held_scopes=held_scopes,
            )

        # --- Gate 2: resource scope ------------------------------------------
        if resource is None:
            return AuthorizationDecision(
                allowed=True,
                message=(
                    f"Role {role.value} permits '{action}'; caller named no resource, "
                    "so no jurisdiction check was possible (role gate only)"
                ),
                wa_id=wa_id,
                role=role,
                action=action,
                resource=None,
                scope_enforced=False,
                held_scopes=held_scopes,
            )

        required_scope = f"{action}:{resource}"
        if not any(scope_grants(scope, action, resource) for scope in held_scopes):
            return AuthorizationDecision(
                allowed=False,
                reason=AuthorizationDenialReason.SCOPE_ABSENT,
                message=(
                    f"Role {role.value} permits '{action}', but WA '{wa_id}' holds no scope "
                    f"covering resource '{resource}'. Required: a scope granting '{required_scope}'; "
                    f"held: {held_scopes}"
                ),
                wa_id=wa_id,
                role=role,
                action=action,
                resource=resource,
                scope_enforced=True,
                required_scope=required_scope,
                held_scopes=held_scopes,
            )

        return AuthorizationDecision(
            allowed=True,
            message=f"WA '{wa_id}' holds scope for '{action}' on '{resource}'",
            wa_id=wa_id,
            role=role,
            action=action,
            resource=resource,
            scope_enforced=True,
            required_scope=required_scope,
            held_scopes=held_scopes,
        )

    async def check_authorization(self, wa_id: str, action: str, resource: Optional[str] = None) -> bool:
        """Check if a WA is authorized for an action on a resource.

        Boolean face of :meth:`authorize`, kept because it is the protocol
        signature every adapter implements. The reasoning is not thrown away
        when it collapses to a bool — a denial is logged with the scope that was
        demanded and the scopes the WA actually held, because "an approval was
        refused and nobody could see why" is the condition that let this gate
        stay decorative for as long as it did. Callers that need the reasoning
        as a value should call :meth:`authorize` directly.
        """
        decision = await self.authorize(wa_id, action, resource)

        if not decision.allowed:
            logger.warning(
                "WA authorization DENIED [%s]: %s",
                decision.reason.value if decision.reason else "unspecified",
                decision.message,
            )
        elif not decision.scope_enforced:
            # INFO, not WARNING: this is the behaviour that already shipped, so
            # it is not itself an incident, and check_authorization sits on the
            # deferral path where a per-call warning would train operators to
            # filter the log. The fact is carried structurally on the decision
            # for anything that wants to assert on it.
            logger.info(
                "WA authorization allowed WITHOUT a jurisdiction check (caller named no resource): %s",
                decision.message,
            )

        return decision.allowed

    async def request_approval(self, action: str, context: DeferralApprovalContext) -> bool:
        """Request approval for an action - may defer to human.

        Returns True if immediately approved (e.g., requester is ROOT),
        False if deferred to human WA.
        """
        # Check if requester can self-approve.
        #
        # Uses authorize() rather than check_authorization() so the *reason* for
        # a refusal survives into the deferral below. A human opening this
        # deferral needs to know whether it reached them because the requester's
        # role forbids the action outright or because the requester is a real
        # authority who simply holds no jurisdiction over this resource — those
        # are different situations and they want different answers.
        resource = context.metadata.get("resource") if context.metadata else None
        decision = await self.authorize(context.requester_id, action, resource)

        if decision.allowed:
            logger.info(f"Action {action} auto-approved for {context.requester_id}: {decision.message}")
            return True

        logger.info(
            "Action %s not self-approvable for %s [%s]: %s",
            action,
            context.requester_id,
            decision.reason.value if decision.reason else "unspecified",
            decision.message,
        )

        # Create a deferral for human approval
        deferral_context = {
            "action": action,
            "requester": context.requester_id,
            "authorization_denial_reason": decision.reason.value if decision.reason else "unspecified",
        }
        if decision.required_scope:
            deferral_context["required_scope"] = decision.required_scope
        # Flatten action params into context
        for key, value in context.action_params.items():
            deferral_context[f"param_{key}"] = str(value)

        deferral = DeferralRequest(
            task_id=context.task_id,
            thought_id=context.thought_id,
            reason=f"Action '{action}' requires human approval",
            defer_until=(
                self._time_service.now() + timedelta(hours=24)
                if self._time_service
                else datetime.now() + timedelta(hours=24)
            ),
            context=deferral_context,
        )

        deferral_id = await self.send_deferral(deferral)
        logger.info(f"Created deferral {deferral_id} for action {action}")
        return False

    async def grant_permission(self, wa_id: str, permission: str, resource: Optional[str] = None) -> bool:
        """Grant a permission to a WA.

        In our simplified model, permissions are role-based.
        This method could be used to promote a WA to a higher role.
        """
        # For beta, we don't support dynamic permission grants
        # Permissions are determined by role
        _ = permission  # Unused in current implementation
        _ = resource  # Unused in current implementation
        logger.warning(
            "grant_permission called but permissions are role-based. " "Use update_wa to change roles instead."
        )
        return False

    async def revoke_permission(self, wa_id: str, permission: str, resource: Optional[str] = None) -> bool:
        """Revoke a permission from a WA.

        In our simplified model, permissions are role-based.
        This method could be used to demote or deactivate a WA.
        """
        # For beta, we don't support dynamic permission revocation
        # Permissions are determined by role
        _ = permission  # Unused in current implementation
        _ = resource  # Unused in current implementation
        logger.warning(
            "revoke_permission called but permissions are role-based. "
            "Use update_wa to change roles or revoke_wa to deactivate."
        )
        return False

    async def list_permissions(self, wa_id: str) -> List[WAPermission]:
        """List all permissions for a WA.

        Returns permissions based on the WA's role.
        """
        wa = await self.auth_service.get_wa(wa_id)
        if not wa:
            return []

        # Define role-based permissions
        role_permissions = {
            WARole.ROOT: ["*"],  # Root can do everything
            WARole.AUTHORITY: [
                "read",
                "write",
                "approve_deferrals",
                "provide_guidance",
                "manage_tasks",
                "access_audit",
                "manage_memory",
            ],
            WARole.OBSERVER: ["read", "send_message", "observe"],
        }

        permissions = role_permissions.get(wa.role, [])

        # Convert to WAPermission objects for protocol compliance
        return [
            WAPermission(
                permission_id=f"{wa.wa_id}_{perm}",
                wa_id=wa.wa_id,
                permission_type="role_based",
                permission_name=perm,
                resource=None,
                granted_by="system",
                granted_at=wa.created_at,
                expires_at=None,
                metadata={"role": wa.role.value},
            )
            for perm in permissions
        ]

    # ========== Deferral Operations ==========

    async def send_deferral(self, deferral: DeferralRequest) -> str:
        """Send a deferral to appropriate WA.

        Stores the deferral in the tasks table by updating the task status to 'deferred'
        and storing deferral metadata in context_json.
        """
        try:
            # Generate deferral ID
            timestamp = self._time_service.timestamp() if self._time_service else datetime.now().timestamp()
            deferral_id = f"defer_{deferral.task_id}_{timestamp}"

            import json

            # Routed through persist substrate (CIRISAgent#763).
            from ciris_engine.logic.persistence.models.graph import get_persist_engine
            from ciris_engine.logic.persistence.models.tasks import _persist_row_to_task, _task_to_persist_payload

            engine = get_persist_engine()
            if engine is None:
                raise RuntimeError("persist engine not initialized — cannot send deferral")

            raw = engine.task_get(deferral.task_id)
            if raw is None:
                logger.error(f"Task {deferral.task_id} not found for deferral")
                raise ValueError(f"Task {deferral.task_id} not found")

            row = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(row, dict):
                logger.error(f"Task {deferral.task_id} returned non-dict row")
                raise ValueError(f"Task {deferral.task_id} not found")

            existing_task = _persist_row_to_task(row)
            existing_context: Dict[str, object] = {}
            ctx = row.get("context")
            if isinstance(ctx, str):
                try:
                    parsed_ctx = json.loads(ctx)
                    if isinstance(parsed_ctx, dict):
                        existing_context = parsed_ctx
                except json.JSONDecodeError:
                    existing_context = {}
            elif isinstance(ctx, dict):
                existing_context = dict(ctx)

            existing_context["deferral"] = {
                "deferral_id": deferral_id,
                "thought_id": deferral.thought_id,
                "reason": deferral.reason,
                "defer_until": deferral.defer_until.isoformat() if deferral.defer_until else None,
                "requires_wa_approval": True,
                "context": deferral.context or {},
                "created_at": self._now().isoformat(),
                # The signed deferral:request:v1 row (#1316), or why there is none.
                "request_row": (await self._emit_request_row(deferral_id, deferral)).model_dump(mode="json"),
            }

            # Build an upsert payload preserving every field while flipping
            # status + replacing context. We can't use task_update_status
            # because that wouldn't carry the deferral metadata into
            # context_json.
            payload = _task_to_persist_payload(existing_task)
            payload["status"] = TaskStatus.DEFERRED.value
            payload["context"] = existing_context
            payload["updated_at"] = self._now().isoformat()
            engine.task_upsert(json.dumps(payload))

            logger.info(f"Task {deferral.task_id} marked as deferred - visible via /v1/wa/deferrals API")

            return deferral_id
        except Exception as e:
            logger.error(f"Failed to send deferral: {e}")
            raise

    async def _emit_request_row(self, deferral_id: str, deferral: DeferralRequest) -> DeferralRequestRow:
        """Have the node sign ``deferral:request:v1`` for this deferral (CIRISAgent#1316).

        Never raises: a failed emit must not lose the deferral. The deferral
        stands, is recorded as having no request row, and one WARNING names the
        node's reason. A node without rows (server < 0.5.234) is recorded as
        ``unavailable``, and nothing pretends a row exists.
        """
        room_id = deferral_room_id()
        try:
            attestation_id = await emit_deferral_request(
                deferral_id,
                deferral.task_id,
                deferral.thought_id,
                deferral.reason,
                domain_hint=deferral.context.get("domain_hint"),
                room_id=room_id,
            )
        except DeferralRowsUnavailable:
            logger.debug("Deferral %s: this node has no deferral rows; recorded without a request row", deferral_id)
            return DeferralRequestRow(status=DeferralRowStatus.UNAVAILABLE)
        except DeferralRowRefused as refused:
            logger.warning(
                "Deferral %s stands WITHOUT a signed request row: the node refused it (%s, %s): %s",
                deferral_id,
                refused.refusal.reason_id,
                refused.refusal.kind.value,
                refused.refusal.text,
            )
            return DeferralRequestRow(status=DeferralRowStatus.FAILED, reason_id=refused.refusal.reason_id)
        logger.info("Deferral %s: signed request row %s", deferral_id, attestation_id)
        return DeferralRequestRow(status=DeferralRowStatus.EMITTED, attestation_id=attestation_id, room_id=room_id)

    def _deferred_seed_thought(self, task: Task) -> str:
        """The thought an engine-opened deferral names: the task's seed thought, written DEFERRED.

        The node's deferral:request:v1 refuses an empty thought_id (server 0.5.250: ``deferral.bad_input``), and
        without that signed request row a Wise Authority's answer has nothing to answer (409), so a base link or
        a re-approval could never be resolved and no profile could be anchored. The seed thought is DEFERRED like
        its task, so no processor takes it up as work.
        """
        from ciris_engine.logic.persistence.models.thoughts import add_thought
        from ciris_engine.logic.utils.task_thought_factory import create_seed_thought_for_task

        seed = create_seed_thought_for_task(task=task, time_service=self._time_service)
        seed = seed.model_copy(update={"status": ThoughtStatus.DEFERRED})
        add_thought(seed)
        return seed.thought_id

    async def open_base_link_deferral(self, proposal: ProposedBaseLink) -> Optional[str]:
        """Open ONE deferral asking a Wise Authority to approve the profile's base link (rc21 section 3).

        Idempotent: a pending deferral that already proposes a base link is
        returned instead of opening another, and the task id is deterministic
        (one per digest per day, in the shared occurrence), so concurrent
        occurrences converge on one task. The task is written DEFERRED, so no
        processor ever picks it up as work.
        """
        for pending in await self.get_pending_deferrals():
            # Matched on the engine's own task id, never on a context key a DEFER could carry.
            if is_base_link_task(pending.task_id, proposal.manifest_digest):
                return pending.deferral_id

        from ciris_engine.logic.persistence.models.graph import get_persist_engine
        from ciris_engine.logic.utils.task_thought_factory import create_task

        engine = get_persist_engine()
        if engine is None:
            return None
        now = self._now()
        task_id = f"{BASE_LINK_TASK_PREFIX}_{proposal.manifest_digest[:16]}_{now.strftime('%Y%m%d')}"
        if engine.task_get(task_id) is not None:
            return None  # opened (and answered) today already: wait for tomorrow or a restart
        description = (
            f"Approve the base link of this agent's identity profile: template {proposal.template_name}"
            f"{f' (manifest {proposal.template_version})' if proposal.template_version else ''}, "
            f"digest {proposal.manifest_digest}. Until a Wise Authority approves it, no identity amendment "
            "counts as authoritative (profile_unanchored)."
        )
        task = create_task(
            description=description,
            channel_id="system",
            agent_occurrence_id=BASE_LINK_OCCURRENCE,
            correlation_id=task_id,
            time_service=self._time_service,
            status=TaskStatus.DEFERRED,
            priority=5,
            task_id=task_id,
            origin=TaskOrigin.ENGINE_SYSTEM,
        )
        from ciris_engine.logic.persistence.models.tasks import _task_to_persist_payload

        engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
        return await self.send_deferral(
            DeferralRequest(
                task_id=task_id,
                thought_id=self._deferred_seed_thought(task),
                reason=description,
                defer_until=now,
                context={
                    PROPOSED_BASE_LINK_KEY: proposal.model_dump_json(),
                    **identity_change_context(
                        IdentityChangeProposal(
                            kind=IdentityChangeKind.BASE_LINK,
                            summary=description,
                            template=proposal,
                            m1_justification=BASE_LINK_M1_JUSTIFICATION,
                        )
                    ),
                },
            )
        )

    async def open_reapproval_deferral(self, proposal: IdentityChangeProposal) -> Optional[str]:
        """Open ONE deferral asking a Wise Authority to re-approve a held amendment by its exact text (#1366).

        The held amendment was approved before exact-text binding, so it does
        not count; it applies again only once a WA approves these exact bytes
        (``amendment_text``) and the agent's consciences pass the write.
        Idempotent like the base link: a pending re-approval of the same node
        is returned, and the task id is deterministic per node (shared across
        occurrences), so it is asked once, ever. Written DEFERRED: no processor
        takes it up as work until a WA answers.
        """
        import hashlib

        node_id = proposal.supersedes_node_id
        if proposal.kind is not IdentityChangeKind.REAPPROVAL or not node_id or not proposal.proposed_text:
            return None
        for pending in await self.get_pending_deferrals():
            raw = pending.context.get(IDENTITY_CHANGE_CONTEXT_KEY)
            if not raw:
                continue
            try:
                held = IdentityChangeProposal.model_validate_json(raw)
            except ValueError:
                continue
            if held.kind is IdentityChangeKind.REAPPROVAL and held.supersedes_node_id == node_id:
                return pending.deferral_id

        from ciris_engine.logic.persistence.models.graph import get_persist_engine
        from ciris_engine.logic.persistence.models.tasks import _task_to_persist_payload
        from ciris_engine.logic.utils.task_thought_factory import create_task

        engine = get_persist_engine()
        if engine is None:
            return None
        task_id = f"{REAPPROVAL_TASK_PREFIX}_{hashlib.sha256(node_id.encode('utf-8')).hexdigest()[:16]}"
        if engine.task_get(task_id) is not None:
            return None  # asked (and answered) before: one re-approval per amendment
        now = self._now()
        task = create_task(
            description=proposal.summary,
            channel_id="system",
            agent_occurrence_id=BASE_LINK_OCCURRENCE,
            correlation_id=task_id,
            time_service=self._time_service,
            status=TaskStatus.DEFERRED,
            priority=5,
            task_id=task_id,
            origin=TaskOrigin.ENGINE_SYSTEM,
        )
        engine.task_upsert(json.dumps(_task_to_persist_payload(task)))
        return await self.send_deferral(
            DeferralRequest(
                task_id=task_id,
                thought_id=self._deferred_seed_thought(task),
                reason=proposal.summary,
                defer_until=now,
                context=identity_change_context(proposal),
            )
        )

    async def _record_base_link(
        self, deferral_id: str, digest: str, response: DeferralResponse, deferral_info: object, granted_at: str
    ) -> Dict[str, str]:
        """Write the approved base link: the node's signed row (no ``prev``), then the local amendment node.

        Returns the notice the guidance task carries. Records NOTHING when the
        node cannot sign it (no rows, no ``prev`` support, refused): the profile
        then stays unanchored, and the notice says why.
        """
        from ciris_engine.logic.persistence.models.graph import add_graph_node
        from ciris_engine.logic.services.governance.wise_authority.deferral_rows import emit_base_link
        from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

        request_id = _request_row_id(deferral_info)
        response_id = response.response_attestation_id
        if not request_id or not response_id:
            reason = "deferral.base_link_no_signed_rows"
            logger.warning("Base link of deferral %s NOT recorded: no signed request/response row (%s)", deferral_id, reason)
            return {"status": "not_recorded", "reason_id": reason}
        try:
            row_id = await emit_base_link(digest, response_id, request_id)
        except DeferralRowsUnavailable:
            reason = "deferral.rows_unavailable"
            logger.warning("Base link of deferral %s NOT recorded: this node has no deferral rows", deferral_id)
            return {"status": "not_recorded", "reason_id": reason}
        except DeferralRowRefused as refused:
            logger.warning(
                "Base link of deferral %s NOT recorded (%s): %s. The identity profile stays unanchored.",
                deferral_id,
                refused.refusal.reason_id,
                refused.refusal.text,
            )
            return {"status": "not_recorded", "reason_id": refused.refusal.reason_id}
        node = GraphNode(
            id=f"agent/identity/base_link/{digest[:16]}/{deferral_id}",
            type=NodeType.IDENTITY_AMENDMENT,
            scope=GraphScope.IDENTITY,
            attributes={
                "content": "",
                "wa_amendment": {
                    "base": True,
                    "wa_id": response.wa_id,
                    "deferral_id": deferral_id,
                    "granted_at": granted_at,
                    "approved_sha256": digest,
                    "response_attestation_id": response_id,
                    "request_attestation_id": request_id,
                    "amendment_attestation_id": row_id,
                },
            },
            updated_by=response.wa_id,
        )
        time_service = self._time_service
        assert time_service is not None  # injected at construction (required argument)
        add_graph_node(node, time_service)
        logger.info("Base link of deferral %s recorded: signed row %s, digest %s", deferral_id, row_id, digest)
        from ciris_engine.logic.context.identity_profile import refresh_identity_profile

        await refresh_identity_profile()  # anchored now, not on the next identity load
        return {"status": "recorded", "amendment_attestation_id": row_id}

    @staticmethod
    def _occurrences() -> List[str]:
        """Whose deferrals are listed, counted and answered here: this occurrence's, and those all of them share.

        The store is asked for one occurrence at a time. "default" stays in, for what was deferred before an occurrence
        got a name of its own.
        """
        from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

        return list(dict.fromkeys(("default", get_current_occurrence_id(), BASE_LINK_OCCURRENCE)))

    def _deferral_records(self, status: Optional[TaskStatus] = None) -> Iterator[Tuple[str, Dict[str, object]]]:
        """Each deferral in the store, open and answered: its task's id and its record.

        Read page by page. The counts below are taken at every telemetry pass, and asked for each task by itself they
        cost one query per task the agent had ever had.
        """
        from ciris_engine.logic.persistence.models.tasks import _task_rows

        for occurrence in self._occurrences():
            wanted = {"agent_occurrence_id": occurrence}
            if status is not None:
                wanted["status"] = status.value
            for row in _task_rows(wanted):
                context = row.get("context")
                if isinstance(context, str):
                    if '"deferral"' not in context:
                        continue
                    try:
                        context = json.loads(context)
                    except json.JSONDecodeError:
                        continue
                record = context.get("deferral") if isinstance(context, dict) else None
                if isinstance(record, dict):
                    yield str(row.get("task_id", "")), record

    async def status_figures(self) -> WAStatusFigures:
        """How many Wise Authorities there are, what was deferred lately, and how long an answer takes."""
        may_answer = await self.auth_service.count_who_may_answer()
        day_ago, lately, took = self._now() - timedelta(hours=24), 0, []
        for _, record in self._deferral_records():
            made = parse_iso_timestamp(str(record.get("created_at") or "") or None)
            if made is None:
                continue
            lately += made >= day_ago
            resolution = record.get("resolution")
            answered = (
                parse_iso_timestamp(str(resolution.get("resolved_at") or "") or None)
                if isinstance(resolution, dict)
                else None
            )
            if answered is not None:
                took.append(max(0.0, (answered - made).total_seconds() / 60))
        return WAStatusFigures(
            active_was=may_answer,
            deferrals_24h=lately,
            average_resolution_time_minutes=round(sum(took) / len(took), 1) if took else None,
        )

    async def get_pending_deferrals(self, wa_id: Optional[str] = None) -> List[PendingDeferral]:
        """Get pending deferrals from the tasks table.

        Routed through persist substrate (CIRISAgent#763); paginates
        DEFERRED tasks across all occurrences via task_list, since
        deferrals can originate from any occurrence and WAs review
        them globally.
        """
        result: List[PendingDeferral] = []

        try:
            from ciris_engine.logic.persistence.models.graph import get_persist_engine
            from ciris_engine.logic.persistence.models.tasks import _list_with_filter

            engine = get_persist_engine()
            if engine is None:
                logger.error("persist engine not initialized — cannot get pending deferrals")
                return []

            seen_task_ids: set[str] = set()
            deferred_tasks = []
            for occurrence_id in self._occurrences():
                try:
                    deferred_tasks.extend(
                        _list_with_filter({"status": TaskStatus.DEFERRED.value, "agent_occurrence_id": occurrence_id})
                    )
                except Exception as inner_e:
                    logger.warning(f"Failed to list deferred tasks for occurrence {occurrence_id}: {inner_e}")

            # Sort by updated_at DESC to match legacy ordering.
            deferred_tasks.sort(key=lambda t: getattr(t, "updated_at", ""), reverse=True)

            for task in deferred_tasks:
                if task.task_id in seen_task_ids:
                    continue
                seen_task_ids.add(task.task_id)

                # Re-extract context_json shape that _parse_deferral_context expects.
                # _persist_row_to_task collapses context onto the TaskContext model
                # which drops the deferral metadata; reconstruct a dict from the
                # raw persist row for parsing.
                raw = engine.task_get(task.task_id)
                if raw is None:
                    continue
                row = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(row, dict):
                    continue
                context_json = row.get("context")

                _, deferral_info = self._parse_deferral_context(context_json)
                priority_str = self._priority_to_string(task.priority)
                ui_context = self._build_ui_context(task.description, deferral_info)

                deferral = self._create_pending_deferral(
                    task_id=task.task_id,
                    channel_id=task.channel_id,
                    updated_at=task.updated_at,
                    deferral_info=deferral_info,
                    priority_str=priority_str,
                    ui_context=ui_context,
                    description=task.description,
                )
                result.append(deferral)

        except Exception as e:
            logger.error(f"Failed to get pending deferrals from database: {e}")
            return []

        return result

    async def _verify_resolution(self, deferral_id: str, response: DeferralResponse) -> DeferralVerification:
        """Classify a resolution's signature before anything acts on it (#944).

        - ``VERIFIED``: the composite signature checks out against the signing key, and the owner binding agrees
          with the federation directory.
        - ``FAILED``: anything else, an absent signature included. The caller refuses.

        There is no unsigned resolution (Eric, 2026-12-04: "there are no older rows"). The mesh starts clean, so a
        resolution without a signature is not an earlier record: it is one nobody signed.
        """
        if not response.signature or not response.signature.strip():
            logger.error("Deferral %s carries no signature; refusing", deferral_id)
            return DeferralVerification.FAILED

        if not response.signed_at:
            # The canonical payload commits to signed_at; without it there is
            # nothing to rebuild the signature against.
            logger.error("Deferral %s has a signature but no signed_at — cannot verify", deferral_id)
            return DeferralVerification.FAILED

        try:
            ok = await self.auth_service.verify_deferral_resolution(deferral_id, response, response.signed_at)
        except Exception:
            logger.exception("Verification of deferral %s raised — refusing", deferral_id)
            return DeferralVerification.FAILED

        return DeferralVerification.VERIFIED if ok else DeferralVerification.FAILED

    async def resolve_deferral(self, deferral_id: str, response: DeferralResponse) -> bool:
        """Resolve a deferral by creating a new guidance task.

        When a deferral is resolved:
        1. Signature is verified — a signed-but-invalid resolution is refused
        2. Original deferred task is marked COMPLETED with outcome
        3. New guidance TASK is created (not just a thought) to ensure proper billing
        4. New task copies context from original and includes WA guidance
        5. New task is PENDING and ready for normal processing

        This ensures:
        - New billing cycle starts (new task = new credit charge)
        - Original task/thought history preserved
        - Proper task resumption flow
        """
        # Fail closed BEFORE any mutation (#944). A resolution that presents a
        # signature which does not verify must not complete the task, must not
        # create the guidance task, and must not spend the budget that #938
        # attaches to it.
        verification = await self._verify_resolution(deferral_id, response)
        if verification is DeferralVerification.FAILED:
            logger.error("Refusing deferral %s: its signature is absent or did not verify", deferral_id)
            return False
        # The approved amendment's bytes must be the bytes the signature's digest
        # commits to (#1366 F1): the payload signs the digest, not the text.
        if not _amendment_matches_digest(response):
            logger.error("Refusing deferral %s: amendment_text does not match the signed amendment_sha256", deferral_id)
            return False

        try:
            # Routed through persist substrate (CIRISAgent#763).
            from ciris_engine.logic.persistence.models.graph import get_persist_engine
            from ciris_engine.logic.persistence.models.tasks import (
                _persist_row_to_task,
                _task_to_persist_payload,
            )
            from ciris_engine.logic.utils.task_thought_factory import create_task

            engine = get_persist_engine()
            if engine is None:
                logger.error("persist engine not initialized — cannot resolve deferral")
                return False

            # Extract task_id from deferral_id
            # Format can be either defer_{task_id} or defer_{task_id}_{timestamp}
            task_id: Optional[str] = None
            if deferral_id.startswith("defer_"):
                parts = deferral_id.split("_", 2)
                if len(parts) == 2:
                    task_id = parts[1]
                elif len(parts) >= 3:
                    without_prefix = deferral_id[6:]
                    last_underscore = without_prefix.rfind("_")
                    if last_underscore > 0:
                        potential_timestamp = without_prefix[last_underscore + 1 :]
                        try:
                            float(potential_timestamp)
                            task_id = without_prefix[:last_underscore]
                        except ValueError:
                            task_id = without_prefix
                    else:
                        task_id = without_prefix
                else:
                    task_id = deferral_id[6:]
            else:
                # Fall back to the open deferrals' own records.
                matched = next(
                    (
                        found
                        for found, record in self._deferral_records(TaskStatus.DEFERRED)
                        if record.get("deferral_id") == deferral_id
                    ),
                    None,
                )
                if not matched:
                    logger.error(f"Deferral {deferral_id} not found")
                    return False
                task_id = matched

            # Load the deferred task via persist.
            raw = engine.task_get(task_id)
            if raw is None:
                logger.error(f"Task {task_id} not found or not deferred")
                return False
            row = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(row, dict) or row.get("status") != TaskStatus.DEFERRED.value:
                logger.error(f"Task {task_id} not found or not deferred")
                return False

            existing_task = _persist_row_to_task(row)
            original_task_id = existing_task.task_id
            channel_id = existing_task.channel_id
            original_description = existing_task.description
            priority = existing_task.priority
            agent_occurrence_id = existing_task.agent_occurrence_id

            context: Dict[str, object] = {}
            ctx_raw = row.get("context")
            if isinstance(ctx_raw, dict):
                context = dict(ctx_raw)
            elif isinstance(ctx_raw, str) and ctx_raw:
                try:
                    parsed = json.loads(ctx_raw)
                    if isinstance(parsed, dict):
                        context = parsed
                except json.JSONDecodeError:
                    pass

            # A digest without text approves the profile's BASE link (rc21 section 3):
            # only the digest this deferral proposed. Checked before any mutation.
            base_link_digest: Optional[str] = None
            if response.amendment_text is None and response.amendment_sha256 is not None:
                proposal = _proposed_base_link_of(context.get("deferral"))
                if not response.approved or proposal is None or proposal.manifest_digest != response.amendment_sha256:
                    logger.error(
                        "Refusing deferral %s: base_link_digest does not equal the base link it proposes", deferral_id
                    )
                    return False
                if not is_base_link_task(original_task_id, proposal.manifest_digest):
                    logger.error("Refusing deferral %s: a base link is approved only on the engine's base-link task", deferral_id)
                    return False
                if not base_link_digest_is_the_profiles(proposal.manifest_digest):
                    logger.error(
                        "Refusing deferral %s: digest %s is not the base of this agent's unanchored profile",
                        deferral_id,
                        proposal.manifest_digest,
                    )
                    return False
                base_link_digest = response.amendment_sha256

            # Add resolution to deferral info in the original task. This now
            # carries the signature and the `signed_at` it commits to (#944):
            # without them stored, verifying an approval after the fact was not
            # merely unwired but impossible, because the material to check
            # against was discarded at write time.
            deferral_info = context.get("deferral")
            if isinstance(deferral_info, dict):
                deferral_info["resolution"] = deferral_resolution_record(
                    response, self._now().isoformat(), verification
                )

            # The approved BASE LINK (rc21 section 3) is written here, from the
            # verified approval: the node's signed row first, then the local
            # amendment node. Its notice stays on the deferral's own record; a
            # base link asks nothing of the agent, so it opens no guidance task.
            if base_link_digest is not None:
                if verification is DeferralVerification.VERIFIED:
                    notice = await self._record_base_link(
                        deferral_id, base_link_digest, response, deferral_info, self._now().isoformat()
                    )
                else:
                    logger.warning(
                        "Base link of deferral %s NOT recorded: the approval is not verified (%s)",
                        deferral_id,
                        verification.value,
                    )
                    notice = {"status": "not_recorded", "reason_id": "deferral.base_link_unverified_approval"}
                if isinstance(deferral_info, dict):
                    deferral_info["base_link"] = notice

            # A PARTNERED-stream request deferred by the consent service
            # (CIRISAgent#1251): the steward's answer is applied HERE, before the
            # deferral is marked resolved, so a failure leaves the request
            # pending instead of recorded-but-unapplied.
            from ciris_engine.logic.services.governance.consent.partnership import (
                OVERTAKEN,
                is_partnership_deferral,
                partnership_decision_from_deferral,
            )

            stored_context = deferral_info.get("context") if isinstance(deferral_info, dict) else None
            is_consent_request = is_partnership_deferral(stored_context)
            still_counts = True
            if is_consent_request:
                decision = partnership_decision_from_deferral(stored_context, response, deferral_id)
                applied = await self._apply_partnership_decision(decision) if decision is not None else None
                if applied is None:
                    return False
                still_counts = applied

            # Mark original deferred task as COMPLETED with outcome
            # Use TaskOutcome schema: status, summary, actions_taken, memories_created, errors
            if response.approved and not still_counts:
                outcome_data = {
                    "status": OVERTAKEN,
                    "summary": f"Approved by WA {response.wa_id}, but the person had chosen otherwise since asking",
                    "actions_taken": ["Deferred to WA", f"Approved by {response.wa_id}"],
                    "memories_created": [],
                    "errors": [],
                }
            elif response.approved:
                outcome_data = {
                    "status": "success",
                    "summary": f"Deferral approved by WA {response.wa_id}: {response.reason}",
                    "actions_taken": ["Deferred to WA", f"Approved by {response.wa_id}"],
                    "memories_created": [],
                    "errors": [],
                }
            else:
                outcome_data = {
                    "status": "failure",
                    "summary": f"Deferral rejected by WA {response.wa_id}: {response.reason}",
                    "actions_taken": ["Deferred to WA", f"Rejected by {response.wa_id}"],
                    "memories_created": [],
                    "errors": [f"Rejection reason: {response.reason}"],
                }

            # Update the deferred task → completed, with outcome + updated context.
            now_iso = self._now().isoformat()
            update_payload = _task_to_persist_payload(existing_task)
            update_payload["status"] = TaskStatus.COMPLETED.value
            update_payload["context"] = context
            update_payload["outcome"] = outcome_data
            update_payload["updated_at"] = now_iso
            try:
                engine.task_upsert(json.dumps(update_payload))
            except Exception:
                logger.exception("Failed to update original task %s", task_id)
                return False

            logger.info(f"Marked original deferred task {task_id} as COMPLETED with outcome")

            # If approved, create a NEW guidance task. Not for a base link, and not for a PARTNERED request: their effect
            # was written above, and no thought waits for them.
            if response.approved and response.reason and base_link_digest is None and not is_consent_request:
                # Track guidance provided via deferral resolution
                self._guidance_provided_count += 1
                identity_change = identity_change_of(deferral_info)
                # An identity change deferred on the shared occurrence (a re-approval) is applied by THIS
                # occurrence: a guidance task left under __shared__ is never taken up as work.
                if identity_change is not None and agent_occurrence_id == BASE_LINK_OCCURRENCE:
                    from ciris_engine.logic.utils.occurrence_utils import get_current_occurrence_id

                    agent_occurrence_id = get_current_occurrence_id()

                # Create new context for guidance task - copy from original and add guidance
                guidance_context_dict = context.copy()
                # A grant belongs to the one task its resolution created (#1366 F5).
                # The deferred task may itself be a guidance task carrying an older
                # grant or WA-issued envelope; never let the copy pass it on. A grant
                # for THIS resolution is set below only when it verified, and a
                # tool-approval envelope only when this deferral names a tool.
                guidance_context_dict.pop("wa_authorization", None)
                # Nor its envelope: an envelope names the one task it was issued to.
                # Copied, the guidance task carried the deferred task's envelope, the
                # deployment envelope below was never attached ("envelope" was already
                # there), and every tool call the guidance task made, including the
                # wallet's context enrichment, failed the subject check (envelope
                # task_id != task_id) and was denied as no_subject (Market 4, RATCHET
                # 46474669073; #1394).
                guidance_context_dict.pop("envelope", None)
                # Nor its vetoes (Eric, 2026-11-27): the WA's resolution is the
                # overrule the deferral asked for. Carried over, a banned DEFER left
                # sh-un-07's guidance task with no exit (RATCHET 46040465835).
                from ciris_engine.logic.persistence.models.tasks import VETO_RECORD_CONTEXT_KEY

                guidance_context_dict.pop(VETO_RECORD_CONTEXT_KEY, None)
                # Nor its deferral record: the guidance task is no deferral. With the record it was counted as one
                # more, so the Wise Authority's page showed every approved deferral twice.
                guidance_context_dict.pop("deferral", None)
                _inherited_envelope = guidance_context_dict.get("envelope")
                if (
                    isinstance(_inherited_envelope, dict)
                    and _inherited_envelope.get("issuer_kind") == "wise_authority"
                ):
                    guidance_context_dict.pop("envelope", None)
                guidance_context_dict["wa_guidance"] = response.reason
                guidance_context_dict["original_task_id"] = original_task_id
                guidance_context_dict["resolved_deferral_id"] = deferral_id

                # Always generate a NEW correlation_id for the guidance task
                # Tasks have a unique index on (agent_occurrence_id, correlation_id)
                # so reusing the original would cause a constraint violation
                import uuid

                correlation_id = str(uuid.uuid4())

                # Store original correlation_id in context for linkage/tracing
                if "correlation_id" in context:
                    guidance_context_dict["original_correlation_id"] = context["correlation_id"]

                # Update context with new correlation_id to avoid UNIQUE constraint violation
                guidance_context_dict["correlation_id"] = correlation_id

                # Inherit preferred_language from the original deferred task so
                # the WA-guidance follow-up task continues the same locale as
                # the user's original interaction. Without this, a Spanish
                # user's WA-resolved task would create an English-locale
                # guidance task, breaking the locale-coherent reasoning chain
                # the localization helper depends on.
                original_preferred_language: Optional[str] = None
                try:
                    from ciris_engine.logic.persistence.models.tasks import get_task_by_id

                    original_task = get_task_by_id(original_task_id, agent_occurrence_id)
                    if original_task is not None:
                        # Prefer the top-level field (Task is record of truth);
                        # fall back to context for older records.
                        original_preferred_language = getattr(original_task, "preferred_language", None) or (
                            getattr(original_task.context, "preferred_language", None)
                            if original_task.context is not None
                            else None
                        )
                except Exception as exc:
                    logger.debug(
                        f"WA guidance task: could not load original task {original_task_id} "
                        f"for preferred_language inheritance: {exc}"
                    )

                # Resolve via the centralized chain (explicit > user > channel > env)
                # so the guidance task always lands with a known locale, even
                # when the original task lookup fails.
                from ciris_engine.logic.utils.localization import resolve_language_for_new_task

                resolved_language = resolve_language_for_new_task(
                    explicit_lang=original_preferred_language,
                )

                # Build TaskContext from the guidance context dict
                ctx_user_id = context.get("user_id")
                ctx_user_id_str: Optional[str] = str(ctx_user_id) if ctx_user_id else None
                # A VERIFIED approval authorizes the guidance task (and only it)
                # for actions that need WA authorization, such as MEMORIZE to
                # IDENTITY scope.
                wa_authorization: Optional[WAAuthorization] = None
                if verification is DeferralVerification.VERIFIED:
                    wa_authorization = WAAuthorization(
                        wa_id=response.wa_id,
                        deferral_id=deferral_id,
                        granted_at=now_iso,
                        guidance=response.reason or "",
                        response_attestation_id=response.response_attestation_id,
                        # The request the response answers, from this deferral's own record.
                        request_attestation_id=_request_row_id(deferral_info),
                        # The exact amendment the WA approved, and its signed digest (#1366 F1).
                        amendment_text=response.amendment_text,
                        amendment_sha256=response.amendment_sha256,
                        # The tool rule the WA set on approve, which that digest commits to with the text.
                        amendment_tool_rule=response.amendment_tool_rule,
                        # What the agent proposed and its M-1 justification (#1366): the guidance
                        # task's write is reviewed by the consciences with them attached.
                        proposed_amendment=_context_text(deferral_info, PROPOSED_AMENDMENT_CONTEXT_KEY),
                        m1_justification=_context_text(deferral_info, M1_JUSTIFICATION_CONTEXT_KEY),
                        identity_change_kind=identity_change.kind.value if identity_change is not None else None,
                        # The resolving WA's role, from its certificate: only then does a prompt name it as a
                        # verified sender (#1366). Unknown certificate: None, and the task's sender is SYSTEM.
                        wa_role=await self._wa_role(response.wa_id),
                    )
                    guidance_context_dict["wa_authorization"] = wa_authorization.model_dump(mode="json")
                else:
                    logger.warning(
                        "Deferral %s approved without a verified signature (%s): the guidance task "
                        "carries no WA authorization",
                        deferral_id,
                        verification.value,
                    )
                task_context = TaskContext(
                    channel_id=channel_id,
                    user_id=ctx_user_id_str,
                    correlation_id=correlation_id,
                    parent_task_id=original_task_id,
                    agent_occurrence_id=agent_occurrence_id,
                    preferred_language=resolved_language,
                    wa_authorization=wa_authorization,
                    origin=TaskOrigin.ENGINE_GUIDANCE,
                )
                # The copied context carries the deferred task's origin; this task is the engine's (#1366).
                guidance_context_dict["origin"] = TaskOrigin.ENGINE_GUIDANCE.value

                # Create new task description incorporating WA guidance
                new_description = f"[WA GUIDANCE] Original: {original_description}\n\nWA Response: {response.reason}"
                if identity_change is not None and response.amendment_text is not None:
                    new_description += _identity_change_guidance(identity_change, response.amendment_text)

                # Use factory to create new guidance task
                guidance_task = create_task(
                    description=new_description,
                    channel_id=channel_id,
                    agent_occurrence_id=agent_occurrence_id,
                    correlation_id=correlation_id,
                    time_service=self._time_service,
                    status=TaskStatus.PENDING,
                    priority=priority if priority is not None else 5,
                    user_id=ctx_user_id_str,
                    parent_task_id=original_task_id,
                    context=task_context,
                )

                # CIRISAgent#942: when this deferral was raised by the approval
                # gate, issue the guidance task a WISE_AUTHORITY envelope naming
                # the approved tool. This is issuance, not widening — TaskEnvelope
                # stays frozen and no existing envelope is touched; a new task
                # legitimately gets a newly issued envelope.
                self._attach_tool_approval_envelope(
                    guidance_context_dict=guidance_context_dict,
                    deferral_info=deferral_info,
                    guidance_task_id=guidance_task.task_id,
                    agent_occurrence_id=agent_occurrence_id,
                    wa_id=response.wa_id,
                    response=response,
                )
                # Every other guidance task gets the deployment envelope
                # (#1366 item 19): this path writes the row straight to the
                # substrate, bypassing every issuance site, and the tool gate
                # denies an envelope-less task.
                if "envelope" not in guidance_context_dict:
                    self._attach_deployment_envelope(
                        guidance_context_dict, guidance_task.task_id, agent_occurrence_id, ctx_user_id_str, channel_id
                    )

                # Persist the new guidance task via the substrate.
                guidance_payload = {
                    "task_id": guidance_task.task_id,
                    "channel_id": guidance_task.channel_id,
                    "agent_occurrence_id": guidance_task.agent_occurrence_id,
                    "description": guidance_task.description,
                    "status": guidance_task.status.value,
                    "priority": guidance_task.priority,
                    "created_at": guidance_task.created_at,
                    "updated_at": guidance_task.updated_at,
                    "parent_task_id": guidance_task.parent_task_id,
                    "context": guidance_context_dict,
                }
                engine.task_upsert(json.dumps(guidance_payload))

                logger.info(f"Created new guidance task {guidance_task.task_id} for resolved deferral {deferral_id}")

            # A "no" is an answer too (CIRISAgent#1549, #1206). The person was told that somebody would look at it.
            # Not for what the engine deferred by itself on the shared occurrence, where nobody waits, and not for a
            # PARTNERED request, whose answer the consent service has already applied.
            if (
                not response.approved
                and not is_consent_request
                and agent_occurrence_id != BASE_LINK_OCCURRENCE
                and _proposed_base_link_of(context.get("deferral")) is None
            ):
                try:
                    self._follow_up_on_a_no(
                        engine=engine,
                        context=context,
                        original_task_id=original_task_id,
                        original_description=original_description,
                        channel_id=channel_id,
                        priority=priority,
                        agent_occurrence_id=agent_occurrence_id,
                        deferral_id=deferral_id,
                        response=response,
                    )
                except Exception:
                    # The "no" is recorded; it must not read as unresolved because the follow-up failed.
                    logger.exception("Deferral %s was refused, and the task that says so could not be made", deferral_id)

            logger.info(
                f"Deferral {deferral_id} {'approved' if response.approved else 'rejected'} by {response.wa_id}, "
                f"original task {task_id} completed"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to resolve deferral: {e}")
            return False

    def _follow_up_on_a_no(
        self,
        *,
        engine: Any,
        context: Dict[str, object],
        original_task_id: str,
        original_description: str,
        channel_id: str,
        priority: Optional[int],
        agent_occurrence_id: str,
        deferral_id: str,
        response: DeferralResponse,
    ) -> None:
        """The task in which the agent tells the person that the Wise Authority's answer is no.

        A "no" and a "modify" are the same here: what was asked is not approved. So this task carries NO Wise
        Authority grant and NO approval envelope, only the deployment's envelope that every task has: absence is
        denial, and the gate refuses the deferred tool again. What the Wise Authority wrote is given to the agent as
        their answer, which is how a "modify" with guidance goes on without approving what was asked.
        """
        from ciris_engine.logic.persistence.models.tasks import VETO_RECORD_CONTEXT_KEY
        from ciris_engine.logic.utils.localization import resolve_language_for_new_task
        from ciris_engine.logic.utils.task_thought_factory import create_task

        follow_up_context = context.copy()
        # Nothing of the deferred task's standing passes on: no grant, no envelope, no vetoes (see the approved path).
        # Nor its deferral record: this task is no deferral, and with the record it was counted as one more.
        for inherited in ("wa_authorization", "envelope", VETO_RECORD_CONTEXT_KEY, "deferral"):
            follow_up_context.pop(inherited, None)
        correlation_id = str(uuid.uuid4())
        if "correlation_id" in context:
            follow_up_context["original_correlation_id"] = context["correlation_id"]
        follow_up_context["correlation_id"] = correlation_id
        follow_up_context["original_task_id"] = original_task_id
        follow_up_context["resolved_deferral_id"] = deferral_id
        follow_up_context["origin"] = TaskOrigin.ENGINE_GUIDANCE.value

        answer = "Not approved."
        if response.reason and response.reason != resolution_without_a_reason(response.wa_id):
            answer += f" {response.reason}"
        description = (
            f"[WA GUIDANCE] Original: {original_description}\n\nWA Response: {answer}\n\n"
            "What was asked for is not approved. Let the person who asked know the answer."
        )

        ctx_user_id = context.get("user_id")
        user_id: Optional[str] = str(ctx_user_id) if ctx_user_id else None
        language = resolve_language_for_new_task(
            explicit_lang=self._language_of_task(original_task_id, agent_occurrence_id)
        )
        task = create_task(
            description=description,
            channel_id=channel_id,
            agent_occurrence_id=agent_occurrence_id,
            correlation_id=correlation_id,
            time_service=self._time_service,
            status=TaskStatus.PENDING,
            priority=priority if priority is not None else 5,
            user_id=user_id,
            parent_task_id=original_task_id,
            context=TaskContext(
                channel_id=channel_id,
                user_id=user_id,
                correlation_id=correlation_id,
                parent_task_id=original_task_id,
                agent_occurrence_id=agent_occurrence_id,
                preferred_language=language,
                origin=TaskOrigin.ENGINE_GUIDANCE,
            ),
        )
        self._attach_deployment_envelope(follow_up_context, task.task_id, agent_occurrence_id, user_id, channel_id)
        engine.task_upsert(
            json.dumps(
                {
                    "task_id": task.task_id,
                    "channel_id": task.channel_id,
                    "agent_occurrence_id": task.agent_occurrence_id,
                    "description": task.description,
                    "status": task.status.value,
                    "priority": task.priority,
                    "created_at": task.created_at,
                    "updated_at": task.updated_at,
                    "parent_task_id": task.parent_task_id,
                    "context": follow_up_context,
                }
            )
        )
        logger.info("Created task %s to say that deferral %s was not approved", task.task_id, deferral_id)

    @staticmethod
    def _language_of_task(task_id: str, agent_occurrence_id: str) -> Optional[str]:
        """The language a task was asked in, so that what follows it stays in that language. None when not known."""
        try:
            from ciris_engine.logic.persistence.models.tasks import get_task_by_id

            task = get_task_by_id(task_id, agent_occurrence_id)
        except Exception as exc:
            logger.debug("could not load task %s for its language: %s", task_id, exc)
            return None
        if task is None:
            return None
        return getattr(task, "preferred_language", None) or (
            getattr(task.context, "preferred_language", None) if task.context is not None else None
        )

    async def _wa_role(self, wa_id: str) -> Optional[WARole]:
        """The role on a Wise Authority's certificate; None when it is not found or cannot be read."""
        try:
            wa = await self.auth_service.get_wa(wa_id)
        except Exception as exc:
            logger.warning("Could not read the certificate of WA %s: %s", wa_id, exc)
            return None
        return wa.role if wa is not None else None

    def _attach_deployment_envelope(
        self,
        guidance_context_dict: Dict[str, object],
        task_id: str,
        agent_occurrence_id: str,
        user_id: Optional[str],
        channel_id: Optional[str],
    ) -> None:
        """Bind the deployment-resolved envelope to a guidance task with no approval envelope.

        Best-effort: on failure the task has no envelope, which the gate denies.
        """
        try:
            from ciris_engine.logic.infrastructure.authorization.envelope_issuer import (
                issue_deployment_envelope_from_cache,
            )
            from ciris_engine.schemas.runtime.task_envelope import RequesterAuthorization

            envelope = issue_deployment_envelope_from_cache(
                task_id=task_id,
                agent_occurrence_id=agent_occurrence_id,
                requester=RequesterAuthorization(user_id=user_id, channel_id=channel_id),
                time_service=self._time_service,
            )
        except Exception as exc:
            logger.warning("Guidance task %s: no envelope issued (%s); the tool gate will deny it", task_id, exc)
            return
        guidance_context_dict["envelope"] = envelope.model_dump(mode="json")

    # ========== PARTNERED-request decisions (CIRISAgent#1251) ==========

    def attach_consent_service(self, consent_service: "ConsentService") -> None:
        """Wire the consent service that applies a steward's PARTNERED decision."""
        self._consent_service = consent_service

    async def _apply_partnership_decision(self, decision: "PartnershipStewardDecision") -> Optional[bool]:
        """Hand the steward's answer to the consent service: whether it still counts. None refuses the resolution."""
        if self._consent_service is None:
            logger.error(
                "Cannot resolve PARTNERED deferral %s: no consent service is attached, so the steward's "
                "decision could not be applied. The deferral stays pending.",
                decision.deferral_id,
            )
            return None
        try:
            return await self._consent_service.apply_steward_partnership_decision(decision)
        except Exception:
            logger.exception(
                "Applying the steward's PARTNERED decision for deferral %s failed; the deferral stays pending",
                decision.deferral_id,
            )
            return None

    # ========== Tool-Approval Envelope Issuance (CIRISAgent#942) ==========

    def _attach_tool_approval_envelope(
        self,
        *,
        guidance_context_dict: Dict[str, object],
        deferral_info: object,
        guidance_task_id: str,
        agent_occurrence_id: str,
        wa_id: str,
        response: object = None,
    ) -> None:
        """Mint the approval envelope for a ``[WA GUIDANCE]`` task and bind it.

        Completes the loop the approval gate opens. The gate
        (``ThoughtProcessor._enforce_tool_approval``) denies an approval-requiring
        tool and defers, carrying the tool name in the deferral context. A human
        approves through the WA panel that already ships. Here we issue the
        follow-up task a ``WISE_AUTHORITY`` envelope whose ``granted_tools`` names
        exactly that tool, so the re-run of the pipeline passes the gate.

        ``granted_tools`` is deliberately **narrow** — only the approved tool, not
        the deployment's enabled set. A union would silently approve every *other*
        ``requires_approval`` tool for this task, which is precisely the widening
        the design forbids. Ordinary tools are unaffected because the gate only
        consults the envelope for approval-requiring tools.

        ``capabilities`` is left empty on purpose: this envelope is an approval
        token for one named tool, not a resolved effect-class summary, and
        claiming effect classes it did not resolve would be a false declaration.

        Provenance is ``issuer_id=wa_id``. Note what that is and is not: it is the
        identifier of the resolving Wise Authority, and the cryptographic binding
        lives on ``DeferralResponse.signature`` (an Ed25519 signature produced
        server-side by ``AuthenticationService.sign_as_wa``, persisted by
        CIRISAgent#944). It is **not** the owner's post-quantum CEG federation
        identity: that identity is minted by the substrate's node self-claim and
        the Python side explicitly recognises and skips those rows
        (``persistence/stores/authentication_store.py``), so no owner key material
        is reachable in this process. Chaining approvals to the owner's PQC fedID
        requires that identity to be exposed by the substrate first; deliberately
        not faked here, because a second invented signer is exactly what the
        dry297 series removed.

        Best-effort and fully defensive: any failure leaves the guidance task with
        no approval envelope, so the gate denies again on the re-run. That is the
        fail-closed direction — a broken issuance can never turn into a grant.
        """
        from ciris_engine.logic.infrastructure.authorization.tool_approval import (
            approved_call_fingerprint,
            pending_tool_from_deferral_context,
        )

        if not isinstance(deferral_info, dict):
            return
        approved_tool = pending_tool_from_deferral_context(deferral_info.get("context"))
        if approved_tool is None:
            return
        # The call the human was shown (CIRISAgent#1366 item 10). Absent on a
        # deferral raised before calls were bound: the envelope is then minted
        # tool-only, which the gate treats as legacy and defers again for
        # re-approval of a specific call.
        # rc21 §4: the approval's own call_fingerprint, else the verified proposed call.
        approved_call = approved_call_fingerprint(deferral_info.get("context"), response)

        try:
            from ciris_engine.logic.infrastructure.authorization.envelope_issuer import issue_authority_envelope
            from ciris_engine.schemas.runtime.task_envelope import EnvelopeIssuerKind

            envelope = issue_authority_envelope(
                task_id=guidance_task_id,
                issuer_kind=EnvelopeIssuerKind.WISE_AUTHORITY,
                issuer_id=wa_id,
                granted_tools=frozenset({approved_tool}),
                capabilities=frozenset(),
                approved_calls=frozenset({approved_call}) if approved_call else frozenset(),
                agent_occurrence_id=agent_occurrence_id,
                time_service=self._time_service,
            )
        except Exception as exc:
            logger.error(
                "CIRISAgent#942: failed to issue tool-approval envelope for tool %r on guidance "
                "task %s (WA %s): %s. The guidance task proceeds WITHOUT the approval, so the "
                "approval gate will deny and defer again — never a bypass.",
                approved_tool,
                guidance_task_id,
                wa_id,
                exc,
            )
            return

        guidance_context_dict["envelope"] = envelope.model_dump(mode="json")
        logger.info(
            "CIRISAgent#942: WA %s approved tool %r; issued envelope %s to guidance task %s",
            wa_id,
            approved_tool,
            envelope.envelope_id,
            guidance_task_id,
        )

    # ========== Guidance Operations ==========

    async def fetch_guidance(self, context: GuidanceContext) -> Optional[str]:
        """Fetch guidance from a Wise Authority for a given context.

        This is the WiseBus-compatible method that adapters call.
        Guidance comes ONLY from authorized Wise Authorities - never
        generated by the system.
        """
        try:
            # Track wisdom query
            self._queries_handled_count += 1

            # Log the guidance request
            logger.info(f"Guidance requested for thought {context.thought_id}: {context.question}")

            # Check if we have any stored guidance for this context
            # In the full implementation, this would query the database
            # for guidance provided by WAs through the API or other channels

            # Guidance is provided by WAs through the API, not generated by this service
            # Returns None when no WA has provided guidance - this is the correct behavior

            logger.debug(f"No WA guidance available yet for thought {context.thought_id}")
            return None

        except Exception as e:
            logger.error(f"Failed to fetch guidance: {e}", exc_info=True)
            return None

    async def get_guidance(self, request: GuidanceRequest) -> GuidanceResponse:
        """Get guidance for a situation (Protocol method).

        This wraps fetch_guidance to comply with the protocol.
        """
        # Convert GuidanceRequest to GuidanceContext for internal use
        timestamp = self._time_service.timestamp() if self._time_service else datetime.now().timestamp()
        context = GuidanceContext(
            thought_id=f"guidance_{timestamp}",
            task_id=f"guidance_task_{timestamp}",
            question=request.context,
            ethical_considerations=[],  # Could extract from options
            domain_context={
                "urgency": request.urgency,
                "options": ", ".join(request.options) if request.options else "",
                "recommendation": request.recommendation or "",
            },
        )

        # Use the existing fetch_guidance method
        guidance = await self.fetch_guidance(context)

        if guidance:
            # Track guidance provided
            self._guidance_provided_count += 1

            # Audit log guidance observation
            if hasattr(self, "_audit_service") and self._audit_service:
                from ciris_engine.schemas.audit.core import EventPayload

                event_data = EventPayload(
                    action="observe",
                    service_name="wise_authority",
                    user_id="system",
                    result="guidance_provided",
                )
                await self._audit_service.log_event(event_type="guidance_observation", event_data=event_data)

            # Parse the guidance response (assuming it's structured)
            return GuidanceResponse(
                selected_option=None,  # Would be parsed from guidance
                custom_guidance=guidance,
                reasoning="Guidance provided by Wise Authority",
                wa_id="unknown",  # Would come from the actual WA
                signature="",  # Would be signed by the WA
            )
        else:
            # Audit log no guidance available
            if hasattr(self, "_audit_service") and self._audit_service:
                from ciris_engine.schemas.audit.core import EventPayload

                event_data = EventPayload(
                    action="observe",
                    service_name="wise_authority",
                    user_id="system",
                    result="no_guidance",
                )
                await self._audit_service.log_event(event_type="guidance_observation", event_data=event_data)

            # No guidance available
            return GuidanceResponse(
                selected_option=None,
                custom_guidance=None,
                reasoning="No Wise Authority guidance available yet",
                wa_id="system",
                signature="",
            )

    def get_status(self) -> ServiceStatus:
        """Get current service status."""
        pending_deferrals_count = 0
        resolved_deferrals_count = 0
        try:
            from ciris_engine.logic.persistence.models.tasks import _count_with_filter

            for occurrence in self._occurrences():
                pending_deferrals_count += _count_with_filter(
                    {"status": TaskStatus.DEFERRED.value, "agent_occurrence_id": occurrence}
                )
            resolved_deferrals_count = sum("resolution" in record for _, record in self._deferral_records())
        except Exception as e:
            logger.error(f"Error getting deferral counts: {e}")

        return ServiceStatus(
            service_name="WiseAuthorityService",
            service_type="governance_service",
            is_healthy=self._started,
            uptime_seconds=self._calculate_uptime(),
            last_error=self._last_error,
            metrics={
                "pending_deferrals": float(pending_deferrals_count),
                "resolved_deferrals": float(resolved_deferrals_count),
                "total_deferrals": float(pending_deferrals_count + resolved_deferrals_count),
            },
            last_health_check=self._last_health_check,
        )

    def get_service_type(self) -> ServiceType:
        """Get the service type enum value."""
        return ServiceType.WISE_AUTHORITY

    def _check_dependencies(self) -> bool:
        """Check if all required dependencies are available."""
        return self.auth_service is not None

    def _register_dependencies(self) -> None:
        """Register service dependencies."""
        super()._register_dependencies()
        self._dependencies.add("AuthenticationService")
        self._dependencies.add("GraphAuditService")
        self._dependencies.add("SecretsService")

    def _collect_custom_metrics(self) -> Dict[str, float]:
        """Collect service-specific metrics for v1.4.3 API."""
        total_deferrals_count = 0
        resolved_deferrals_count = 0
        try:
            for _, record in self._deferral_records():
                total_deferrals_count += 1
                resolved_deferrals_count += "resolution" in record
        except Exception as e:
            logger.error(f"Error getting deferral counts: {e}")

        return {
            # v1.4.3 specified metrics - exact names from telemetry taxonomy
            "wise_authority_deferrals_total": float(total_deferrals_count),
            "wise_authority_deferrals_resolved": float(resolved_deferrals_count),
            "wise_authority_guidance_requests": float(self._guidance_provided_count),
            "wise_authority_uptime_seconds": self._calculate_uptime(),
        }
