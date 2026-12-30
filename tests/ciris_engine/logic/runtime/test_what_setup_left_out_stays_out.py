"""An adapter that somebody took out in the setup is not loaded by itself.

Setup offers web search (``ciris_hosted_tools``) with the tick set, on every platform. On Android with a sign-in it was
loaded after the setup in any case, so whoever had taken the tick off had it on until the next start.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ciris_engine.logic.adapters.api.routes.setup.helpers import _get_available_adapters
from ciris_engine.logic.runtime.resume_helpers import auto_enable_environment_adapters_for_resume


@pytest.fixture
def an_android_phone_with_a_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("ANDROID_DATA", "/data")
    monkeypatch.setenv("CIRIS_BILLING_GOOGLE_ID_TOKEN", "test-id-token")


@pytest.mark.asyncio
async def test_web_search_is_the_persons_choice(an_android_phone_with_a_sign_in: None) -> None:
    from ciris_engine.logic.adapters.api.adapter import ApiPlatform

    control = SimpleNamespace(load_adapter=AsyncMock(), adapter_manager=SimpleNamespace(loaded_adapters={}))
    api = ApiPlatform.__new__(ApiPlatform)
    api.runtime = SimpleNamespace(runtime_control_service=control)
    api.runtime_control = control
    await auto_enable_environment_adapters_for_resume(SimpleNamespace(adapters=[api], runtime_control_service=control))
    control.load_adapter.assert_not_awaited()


def test_setup_offers_web_search_with_the_tick_set() -> None:
    """So nobody goes without it who did not take it out."""
    offered = {adapter.id: adapter for adapter in _get_available_adapters()}
    assert offered["ciris_hosted_tools"].enabled_by_default is True
