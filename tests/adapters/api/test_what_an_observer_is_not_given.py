"""What somebody merely signed in got from routes that looked harmless, and doesn't any more.

On a hosted agent that is any Google or Discord account: a Discord bot's token, the database's password, what others are
asking right now, where the owner lives.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Response

from ciris_engine.logic.adapters.api.models import TokenData
from ciris_engine.logic.adapters.api.routes import agent, my_data, system_extensions, telemetry, tools, users, wa
from ciris_engine.logic.adapters.api.routes.system import adapters
from ciris_engine.logic.runtime.adapter_manager import MASKED_VALUE, masked_adapter_config
from ciris_engine.logic.services.runtime.control_service import RuntimeControlService
from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.runtime.adapter_management import AdapterConfig

TOKEN = "MTIzNDU2.Gabcde.the-part-that-is-the-secret"


def _session(role: UserRole, user_id: str = "ana") -> AuthContext:
    return AuthContext(user_id=user_id, role=role, permissions=set(), authenticated_at=datetime.now(timezone.utc))


OBSERVER, ADMIN = _session(UserRole.OBSERVER), _session(UserRole.ADMIN, "root")


def _request(**state: Any) -> Any:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state)), headers={})


class DiscordPlatform:
    """As one that started with the agent: its settings are an object with the token in it."""

    config = SimpleNamespace(
        model_dump=lambda: {"bot_token": TOKEN, "home_channel_id": "42", "monitored_channel_ids": ["42"]}
    )


@pytest.fixture
def control() -> RuntimeControlService:
    runtime = SimpleNamespace(adapters=[DiscordPlatform()], adapter_configs={})
    service = RuntimeControlService(runtime=runtime, adapter_manager=None, config_manager=None)
    service.adapter_manager = Mock(
        list_adapters=AsyncMock(return_value=[]), get_adapter_info=AsyncMock(return_value=None), loaded_adapters={}
    )
    return service


@pytest.mark.asyncio
async def test_a_bots_token_is_given_to_nobody_and_its_settings_to_an_admin(
    control: RuntimeControlService, caplog: pytest.LogCaptureFixture
) -> None:
    request = _request(main_runtime_control_service=control, service_registry=None)
    with caplog.at_level("DEBUG"):
        for session in (OBSERVER, ADMIN):
            listed = (await adapters.list_adapters(request, Response(), session)).data.adapters
            single = (await adapters.get_adapter_status("discord_bootstrap", request, session)).data
            assert [a.adapter_id for a in listed] == ["discord_bootstrap"] and single.is_running
            for shown in (listed[0], single):
                assert TOKEN not in shown.model_dump_json()
                assert shown.config_params is not None
                assert bool(shown.config_params.settings) is (session is ADMIN)
                if session is ADMIN:
                    assert shown.config_params.settings["bot_token"] == MASKED_VALUE
                    assert shown.config_params.settings["home_channel_id"] == "42"
    assert TOKEN not in caplog.text and TOKEN[-10:] not in caplog.text


def test_a_secret_is_masked_by_its_name_or_by_where_it_stands_in_an_address() -> None:
    config = AdapterConfig(
        adapter_type="external_data_sql",
        settings={
            "connection_string": "postgresql://ana:s3:cr@t@db/x",
            "smtp_passwd": "p",
            "host": "db",
            "max_rows": 5,
            "refresh_token": "r",
        },
        adapter_config={"auth_value": "v", "nested": {"dropped": 1}},
    )
    assert masked_adapter_config("external_data_sql", config).settings == {
        "connection_string": "postgresql://ana:***@db/x",
        "smtp_passwd": MASKED_VALUE,
        "host": "db",
        "max_rows": 5,
        "refresh_token": MASKED_VALUE,
        "auth_value": MASKED_VALUE,
    }


@pytest.mark.asyncio
async def test_what_others_are_asking_is_not_in_the_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def overview(_request: Any) -> Any:
        found = telemetry._create_empty_system_overview()
        found.current_task = "Respond to message from @Ben: 'something private'"
        return found

    monkeypatch.setattr(telemetry, "_get_system_overview", overview)
    assert (await telemetry.get_telemetry_overview(_request(), OBSERVER)).data.current_task is None
    assert "Ben" in (await telemetry.get_telemetry_overview(_request(), ADMIN)).data.current_task

    status = Mock(current_task="Respond to message from @Ben")
    monkeypatch.setattr(agent, "SuccessResponse", lambda data: data)
    monkeypatch.setattr(agent, "_build_agent_status", AsyncMock(return_value=status))
    monkeypatch.setattr(agent, "_get_cognitive_state", lambda _runtime: "WORK")
    monkeypatch.setattr(agent, "_count_wakeup_tasks", lambda _uptime: 0)
    assert (await agent.get_status(_request(runtime=object()), ADMIN)).current_task
    assert (await agent.get_status(_request(runtime=object()), OBSERVER)).current_task is None


@pytest.mark.asyncio
async def test_everybodys_settings_are_not_one_persons(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.utils import path_resolution

    spoken: list = []
    monkeypatch.setattr(path_resolution, "sync_language_preference", spoken.append)
    memory = SimpleNamespace(recall=AsyncMock(return_value=[]), memorize=AsyncMock())
    wish = users.UpdateUserSettingsRequest(preferred_language="am")
    stored = await users.update_my_settings(_request(memory_service=memory), wish, OBSERVER)
    assert stored.preferred_language == "am" and memory.memorize.await_count == 1 and spoken == []
    await users.update_my_settings(_request(memory_service=memory), wish, ADMIN)
    assert spoken == ["am"]

    level = my_data.AccordSettingsUpdate(trace_level="detailed")
    with pytest.raises(HTTPException) as refused:
        await my_data.update_accord_settings(level, TokenData(username="Ana", role="OBSERVER"), _request())
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_a_language_there_is_not_is_the_askers_mistake(monkeypatch: pytest.MonkeyPatch) -> None:
    memory = SimpleNamespace(recall=AsyncMock(return_value=[]), memorize=AsyncMock())
    wish = users.UpdateUserSettingsRequest(preferred_language="xx")
    with pytest.raises(HTTPException) as refused:
        await users.update_my_settings(_request(memory_service=memory), wish, ADMIN)
    assert refused.value.status_code == 400


@pytest.mark.asyncio
async def test_another_persons_standing_takes_an_admin() -> None:
    service = SimpleNamespace(list_permissions=AsyncMock(return_value=[]))
    request = _request(wise_authority_service=service)
    with pytest.raises(HTTPException) as refused:
        await wa.get_permissions(request, OBSERVER, "ben")
    assert refused.value.status_code == 403
    service.list_permissions.assert_not_awaited()
    for session, whose in ((OBSERVER, None), (OBSERVER, "ana"), (ADMIN, "ben")):
        await wa.get_permissions(request, session, whose)
    assert [c.args[0] for c in service.list_permissions.await_args_list] == ["ana", "ana", "ben"]


def test_the_owners_sign_in_pays_for_nobody_else(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.utils import token_handshake

    monkeypatch.setattr(token_handshake, "read_proxy_token", lambda: ("the-owners", "CIRIS_BILLING_GOOGLE_ID_TOKEN"))
    assert tools._get_google_id_token(_request(), ADMIN) == "the-owners"
    assert tools._get_google_id_token(_request(), OBSERVER) is None
    own = SimpleNamespace(headers={"X-Google-ID-Token": "anas-own"})
    assert tools._get_google_id_token(own, OBSERVER) == "anas-own"  # type: ignore[arg-type]


def test_the_stream_of_ones_own_thoughts_says_nothing_of_the_owners_home() -> None:
    snapshot: Dict[str, Any] = {
        "context_enrichment_results": {"weather:current": {"lat": 1.0}, "home_assistant:list": ["front door"]},
        "user_profiles": [{"user_id": "ana"}, {"user_id": "ben"}],
    }
    event = {"event_type": "snapshot_and_context", "system_snapshot": snapshot}
    (shown,) = system_extensions._redact_observer_sensitive_data([event], {"ana"})
    assert shown["system_snapshot"]["context_enrichment_results"] == {}
    assert shown["system_snapshot"]["user_profiles"] == [{"user_id": "ana"}]
    assert "front door" in json.dumps(event), "the event itself, which an admin sees too, stays as it is"


@pytest.mark.asyncio
async def test_the_names_of_others_rooms_are_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """A room is named after its person's id."""
    rooms = ["api_ana", "api_ana_benchmark", "support-1@ana", "api_ben", "support-1@ben", "api_anabel", "discord_1_2"]

    async def adapters_rooms(*_: Any) -> list:
        return [
            agent.ChannelInfo(
                channel_id=room, channel_type="api", display_name=room, is_active=True, created_at=None,
                last_activity=None, message_count=0,
            )
            for room in rooms
        ]  # fmt: skip

    monkeypatch.setattr(agent, "_get_channels_from_bootstrap_adapters", adapters_rooms)
    monkeypatch.setattr(agent, "_get_channels_from_dynamic_adapters", AsyncMock(return_value=[]))
    home = "api_127.0.0.1_8080"
    for session, sees in ((OBSERVER, {*rooms[:3], home}), (ADMIN, {*rooms, home, "api_root"})):
        listed = (await agent.get_channels(_request(runtime=object()), session)).data
        assert {c.channel_id for c in listed.channels} == sees and listed.total_count == len(sees)
