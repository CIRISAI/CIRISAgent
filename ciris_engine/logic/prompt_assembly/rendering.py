"""Localized rendering of the segments the assembler builds from carriers (FSD/PROMPT_CONTEXT_PROVENANCE.md §6).

``sender_identity`` carries no text: its bytes are built here from the ``authn`` carrier alone, through the same
formatter lines the VERIFIED SENDER block has always used, so a migrated prompt is byte-identical to its legacy
form. ``display_name`` renders as the block's labelled self-chosen line.
"""

from typing import Optional

from ciris_engine.schemas.context.prompt_provenance import AuthnCarrier

#: The role an authn carrier states when the adapter verified an id but no role.
#: One token, so the trace keeps it: the context_manifest role is an identifier field, and "not verified" (with
#: a space) was dropped at egress with a violation for every unverified sender (Eric, 2026-12-01).
ROLE_NOT_VERIFIED = "not_verified"
#: A sender carrier whose role the stage is not shown: the role line is left out, not rendered as a value. IRIS-F
#: was shown who sent the request but not their role from 2026-12-01 (RATCHET M4 9d6a94fdf) until context policy v3
#: (design_next fix 1), which shows it the role again: its overreach question needs it. No stage withholds the role
#: now; the carrier value stays so a withheld role still renders (and traces) as a left-out line, never as a value.
ROLE_WITHHELD = "withheld"


def render_sender_identity_lines(authn: Optional[AuthnCarrier], language: str) -> str:
    """The VERIFIED SENDER header, id, role and source lines, from the carrier alone."""
    from ciris_engine.logic.formatters.verified_sender import sender_identity_lines

    if authn is None:  # the guard strips a sender_identity without authn before rendering
        return ""
    # From the carrier's own values (``ROLE_NOT_VERIFIED`` renders the block's not-verified line).
    user_id = None if authn.subject_id == "unknown" else authn.subject_id
    if authn.role == ROLE_WITHHELD:
        header, id_line, _role_line, source = sender_identity_lines(user_id, None, authn.verifier, language)
        return "\n".join([header, id_line, source])
    role = None if authn.role == ROLE_NOT_VERIFIED else authn.role
    return "\n".join(sender_identity_lines(user_id, role, authn.verifier, language))


def render_display_name_line(display_name: str, language: str) -> str:
    """The display name, sanitised and labelled as self-chosen, not identity."""
    from ciris_engine.logic.formatters.verified_sender import verified_sender_display_name_line

    return verified_sender_display_name_line(display_name, language)


__all__ = ["ROLE_NOT_VERIFIED", "ROLE_WITHHELD", "render_display_name_line", "render_sender_identity_lines"]
