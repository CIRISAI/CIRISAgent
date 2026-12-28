"""Ending the sign-ins of an account when what they rest on has changed: its password, its role, the account itself.

The node issued them, so the node ends them (ciris-server 0.7.10 and later).
"""

import asyncio
import logging
from typing import Dict, Optional

import httpx

from ciris_engine.logic.utils.tls_context import shared_ssl_context

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10.0


async def end_sign_ins(account: str, keep: Optional[Dict[str, str]] = None) -> bool:
    """Every session and every kept sign-in of `account` on this device ends; True when they have.

    `keep` is for somebody who changes their own account, the headers they asked with: that one session goes on.
    """
    try:
        if keep:
            return await _end_all_but(keep)
        import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]

        # It writes to the store and waits for it.
        await asyncio.get_running_loop().run_in_executor(None, ciris_server.end_sessions, account)
        return True
    except (ImportError, AttributeError):
        logger.warning("The sign-ins of %s were not ended: that takes ciris-server 0.7.10", account)
    except Exception as e:  # noqa: BLE001 - the change itself stands; the answer says that the sign-ins do, too
        logger.error("The sign-ins of %s could not be ended: %s: %s", account, type(e).__name__, e)
    return False


async def _end_all_but(asked_with: Dict[str, str]) -> bool:
    """Only the node can tell which session this is, so it is asked as the person."""
    from ciris_engine.logic.runtime.node_fold import NODE_FOLD_PORT

    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, verify=shared_ssl_context(), trust_env=False) as client:
        answer = await client.post(
            f"http://127.0.0.1:{NODE_FOLD_PORT}/v1/auth/sessions/end",
            json={"keep_this": True},
            headers=asked_with,
        )
    if answer.status_code == 200:
        return True
    if answer.status_code == 404:
        raise AttributeError("no such call")
    logger.error("The node did not end the other sign-ins: status %d", answer.status_code)
    return False
