"""Who is the node's owner: one answer for the three places that ask (0.6 end-to-end run, wheel 25e82372).

An owner session on a 0.6 node carries "wa-root-" + the owner's key reference as its user id, and
``ciris_server.node_owner()`` answers the bare reference. Comparing the session id with the owner record's ``wa_id``
alone left the owner as "other" on every trace and hid who stopped the agent from the owner.
"""

from datetime import datetime, timezone
from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest

from ciris_engine.logic.utils import node_ownership
from ciris_engine.logic.utils.node_ownership import is_node_owner, names_owner
from ciris_engine.schemas.runtime.node_ownership import NodeOwnerRecord

REF = "urn:ietf:params:oauth:ckt:sha-256:GszJLdbZCgOqooQCo5mJzs2wdN-di2xfwpeVfgGjA4M"
SESSION = "wa-root-" + REF


def _record(wa_id: str, owner_key_id: Optional[str] = None) -> NodeOwnerRecord:
    return NodeOwnerRecord(
        wa_id=wa_id,
        name="owner",
        role="root",
        created_at=datetime(2026, 12, 4, tzinfo=timezone.utc),
        owner_key_id=owner_key_id,
        auth_type="session",
        has_password=False,
    )


def test_the_owner_is_named_three_ways() -> None:
    assert names_owner(SESSION, REF, None)
    assert names_owner(REF, REF, None)
    assert names_owner("wa-root-eric", None, _record("wa-root-eric"))
    assert names_owner(SESSION, None, _record("wa-root-eric", REF))


def test_nobody_else_is_the_owner() -> None:
    assert not names_owner("", REF, None)
    assert not names_owner("wa-root-", REF, None)
    assert not names_owner("wa-root-" + REF[:-1], REF, None)
    assert not names_owner("x" + SESSION, REF, None)
    assert not names_owner("wa-2026-12-05-386514", REF, _record("wa-root-eric"))
    assert not names_owner(SESSION, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner_ref, record, user_id, expected",
    [
        (REF, None, SESSION, True),
        (REF, None, "wa-2026-12-05-386514", False),
        (None, None, SESSION, None),  # nothing names an owner: unknown, never "another"
        (RuntimeError("unread"), None, SESSION, None),
        (RuntimeError("unread"), "wa-root-eric", "wa-root-eric", True),
    ],
)
async def test_an_unread_owner_is_unknown(owner_ref: object, record: object, user_id: str, expected: object) -> None:
    def _ref() -> Optional[str]:
        if isinstance(owner_ref, Exception):
            raise owner_ref
        return owner_ref  # type: ignore[return-value]

    read = AsyncMock(return_value=_record(record) if isinstance(record, str) else None)
    with patch.object(node_ownership, "node_owner_identity", _ref), patch.object(node_ownership, "read_owner_record", read):
        assert await is_node_owner(user_id) is expected
