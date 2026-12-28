"""The agent's owner and their agreement.

Claiming a node founds the partnership with its agent. An owner's record can say TEMPORARY all the same, because a
first message found no record and one was made without asking. Such a record is made the partnership it should have
been; one the owner chose themselves stays theirs, and so does their withdrawal.
"""

import asyncio
import logging
from typing import Any

from ciris_engine.logic.persistence.models.agreements import agreement_of
from ciris_engine.logic.persistence.models.graph import get_persist_engine
from ciris_engine.logic.utils.node_ownership import is_node_owner

logger = logging.getLogger(__name__)

#: The reason an agreement carries that was made without asking its person.
DEFAULT_TEMPORARY_REASON = "Default TEMPORARY consent on first interaction"


def _withdrew(user_id: str) -> bool:
    agreement = agreement_of(user_id) if get_persist_engine() is not None else None
    return agreement is not None and agreement.revoked


async def owner_chose_consent(consent_manager: Any, user_id: str) -> bool:
    """Whether ``user_id`` ever chose their consent, or withdrew it. What was made without asking them does not count."""
    if await asyncio.to_thread(_withdrew, user_id):
        return True
    trail = getattr(consent_manager, "get_audit_trail", None)
    if not callable(trail):
        return False
    try:
        entries = await trail(user_id)
    except Exception as e:  # noqa: BLE001 - unreadable history: assume the owner chose, change nothing
        logger.debug("Could not read the consent history: %s", type(e).__name__)
        return True
    return any(e.reason != DEFAULT_TEMPORARY_REASON for e in entries)


async def found_owner_partnership(consent_manager: Any, user_id: str, why: str) -> None:
    """The owner's founding PARTNERED record, written as setup writes it.

    Claiming a node establishes the partnership with its agent, so an owner never keeps the default TEMPORARY consent
    or hears "we forget about you in 14 days". Setup writes this record, and the boot migration backfills the owners it
    can see; an owner neither of them reached (a node claimed from the owner's other device, for one) lands here.
    """
    from ciris_engine.logic.adapters.api.routes.setup.complete import _create_founding_partnership

    await asyncio.to_thread(_create_founding_partnership, user_id)
    invalidate = getattr(consent_manager, "invalidate_cached", None)
    if callable(invalidate):
        invalidate(user_id)
    logger.info("Consent: the node owner %s %s; wrote the founding PARTNERED record", user_id, why)


__all__ = ["DEFAULT_TEMPORARY_REASON", "found_owner_partnership", "is_node_owner", "owner_chose_consent"]
