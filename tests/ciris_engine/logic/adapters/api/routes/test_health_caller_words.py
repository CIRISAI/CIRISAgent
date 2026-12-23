"""Who is told to add a provider, and who is told to ask an administrator (CIRISServer#1087)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ciris_engine.logic.adapters.api.routes.system import health
from ciris_engine.schemas.api.auth import UserRole


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,managed,first_run,can_manage",
    [
        # Setup has no session, and the provider routes allow it: told to ask an administrator, it would be stuck.
        (None, True, True, True),
        (None, False, False, True),  # the node, asking for the owner of a desktop without a session
        (None, True, False, False),  # a hosted agent: anyone may be asking
        (UserRole.OBSERVER, False, False, False),
        (UserRole.SYSTEM_ADMIN, True, False, True),
    ],
)
async def test_the_words_follow_the_caller(role, managed, first_run, can_manage):
    class Asked(Exception):
        pass

    warnings = AsyncMock(side_effect=Asked)
    auth = None if role is None else SimpleNamespace(role=role)
    with patch.multiple(
        health,
        get_system_uptime=MagicMock(),
        get_current_time=MagicMock(),
        get_cognitive_state_safe=MagicMock(),
        check_initialization_status=MagicMock(),
        collect_service_health=AsyncMock(),
        check_processor_health=AsyncMock(),
        _is_first_run_setup=MagicMock(return_value=first_run),
        collect_system_warnings=warnings,
    ), patch("ciris_engine.logic.utils.path_resolution.is_managed", return_value=managed):
        with pytest.raises(Asked):
            await health.get_system_health(MagicMock(), auth)
    assert warnings.await_args.args[1] is can_manage
