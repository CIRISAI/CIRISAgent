"""THE handle for trace-sharing consent. Every opt-in path goes through here.

The agent authors no grant. On ciris-server 0.6 consent to share traces is the
owner's act: the owner signs the ``analyze:capacity`` grant (and its revocation)
with their own key on the node, in an owner session, and the node's share trigger
follows that grant. Nothing in this process signs it, proxies it or asks for it.

What the agent does:

* ``record_trace_opt_in`` writes the LOCAL opt-in record (``consent:community_trust:v1``,
  local tier, never crossed). It is what turns capture on in this process and what a
  later boot reads after the wizard's env var is gone.
* ``capacity_analysis_stance`` reads the owner's stance from the node.
* ``trace_sharing_status`` reports both. Captured and not granted is a correct
  state: traces seal locally and stay there until the owner grants on the node.
"""

from __future__ import annotations

import logging
from typing import Optional

from ciris_engine.schemas.consent.trace_sharing import (
    CapacityAnalysisStance,
    TraceConsentSource,
    TraceOptInResult,
    TraceSharingConsent,
)

logger = logging.getLogger(__name__)

#: Said wherever an opt-in path reports a stance that is not ``granted``.
OWNER_GRANTS_ON_NODE = (
    "sharing traces is the owner's grant: the owner grants or revokes it on the node, signed with "
    "their own key. The agent records the opt-in and reads the stance; it authors no grant."
)

#: The last outcome logged, so a repeated call logs once at INFO.
_last_outcome: "dict[str, object]" = {}


def capacity_analysis_stance() -> Optional[CapacityAnalysisStance]:
    """The owner's ``analyze:capacity`` stance for this agent, read from the node.

    None when it cannot be read (no node in this process, the read raised, or the
    answer is not one of the four words). Unreadable is never ``granted``.
    """
    try:
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        word = ciris_server.capacity_analysis_consent()
    except Exception as exc:  # noqa: BLE001 - a status read must never raise
        logger.debug("trace-consent: capacity_analysis_consent unreadable: %s: %s", type(exc).__name__, exc)
        return None
    try:
        return CapacityAnalysisStance(str(word))
    except ValueError:
        logger.warning("trace-consent: capacity_analysis_consent answered %r, not a known stance", word)
        return None


def trace_sharing_status() -> TraceSharingConsent:
    """The local opt-in record and the owner's stance. Never raises."""
    capture: Optional[bool] = None
    try:
        from ciris_engine.logic.services.governance.consent.attestation import community_grant_in_force

        # In force, not merely present: a withdrawn record is not an opt-in (#1356).
        capture = community_grant_in_force() is not None
    except Exception as exc:  # noqa: BLE001
        logger.debug("trace-consent: local opt-in record unreadable: %s", exc)
    return TraceSharingConsent(capture=capture, stance=capacity_analysis_stance())


def record_trace_opt_in(source: TraceConsentSource, *, granted_at: Optional[str] = None) -> TraceOptInResult:
    """Record the opt-in locally and report what stands. Authors no grant.

    Args:
        source: which opt-in path is recording, kept on the result.
        granted_at: ISO timestamp for the record; the build defaults it.

    Never raises: a failed write must not break setup completion or boot.
    """
    from ciris_engine.logic.services.governance.consent.attestation import emit_community_consent_grant

    result = TraceOptInResult(source=source)
    try:
        attestation_id = emit_community_consent_grant(granted_at=granted_at)
        if attestation_id:
            result.capture_grant_id = str(attestation_id)
        else:
            result.errors.append("local opt-in record not written (see the consent-CEG decision line)")
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"local opt-in record failed: {exc}")

    result.status = trace_sharing_status()
    stance = result.status.stance
    state = (result.capture_grant_id, stance, tuple(result.errors))
    repeat = _last_outcome.get("state") == state
    _last_outcome["state"] = state
    log = logger.debug if repeat else logger.info
    if result.status.ships:
        log(
            "trace-consent: opt-in recorded via %s (%s); the owner's grant stands, traces share.",
            source.value,
            result.capture_grant_id,
        )
    else:
        log(
            "trace-consent: opt-in recorded via %s (record=%s, owner stance=%s, errors=%s). Traces seal locally "
            "and are not shared: %s",
            source.value,
            result.capture_grant_id or "MISSING",
            stance.value if stance else "unreadable",
            result.errors,
            OWNER_GRANTS_ON_NODE,
        )
    return result


def revoke_trace_sharing(
    source: TraceConsentSource,
    *,
    recant: bool = False,
) -> bool:
    """Withdraw (or recant) the LOCAL opt-in record, which stops capture here.

    It does not revoke the owner's grant on the node: that is the owner's act too.
    ``recant=True`` disowns past traces as well as stopping future ones; the
    default withdraws going forward. Returns True when a revocation was emitted.

    CAUTION: this writes the CEG structural row ONLY. ``RECANT`` additionally
    obliges the caller to run the DSAR deletion cascade
    (``INTENT_TRIGGERS_DELETION``). The data-deletion route owns that cascade and
    must keep calling ``emit_community_consent_revocation`` directly; do not
    route it through here and lose the second half.
    """
    try:
        from ciris_engine.logic.services.governance.consent.attestation import (
            RevocationIntent,
            current_community_grant_id,
            emit_community_consent_revocation,
        )

        target = current_community_grant_id()
        if not target:
            logger.info("trace-consent: nothing to revoke (no live opt-in record), source=%s", source.value)
            return False
        intent = RevocationIntent.RECANT if recant else RevocationIntent.WITHDRAW
        emit_community_consent_revocation(intent, target, reason=f"revoked via {source.value}")
        logger.info("trace-consent: REVOKED (%s) via %s, target=%s", intent, source.value, target)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("trace-consent: revocation failed (non-fatal, source=%s): %s", source.value, exc)
        return False
