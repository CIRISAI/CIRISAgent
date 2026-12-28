"""What the agent changed in another place it runs in is in force here (CIRISAgent#840).

The node brings the change into this store's graph. Whoever holds a copy of what it read there reads it again.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, AsyncIterator, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from ciris_engine.logic.persistence.models.graph import add_graph_node, delete_graph_node, get_graph_node
from ciris_engine.logic.services.governance.adaptive_filter import AdaptiveFilterService
from ciris_engine.logic.services.governance.consent.service import ConsentService
from ciris_engine.logic.services.graph.agent_graph_watch import AgentGraphWatch
from ciris_engine.logic.services.graph.config_service import GraphConfigService
from ciris_engine.logic.services.graph.memory_service import LocalGraphMemoryService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.consent.core import ConsentCategory, ConsentStream
from ciris_engine.schemas.persistence.agent_records import AgentGraphChanges, GraphNodeAt
from ciris_engine.schemas.services.filters_core import FilterPriority, FilterTrigger, TriggerType, UserTrustProfile
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.services.nodes import ConfigValue
from tests.ciris_engine.logic.services.graph.test_config_service import (  # noqa: F401 - fixtures
    config_service,
    memory_service,
    temp_db,
    time_service,
)


def _changed(*node_ids: str, everything: bool = False) -> AgentGraphChanges:
    nodes = [GraphNodeAt(scope="LOCAL", node_id=node_id) for node_id in node_ids]
    return AgentGraphChanges(next=1, all=everything, nodes=nodes, agent="agent-1", places=2)


def _elsewhere(node_id: str, node_type: NodeType, **attributes: Any) -> None:
    """The node brings what another place wrote."""
    node = GraphNode(id=node_id, type=node_type, scope=GraphScope.LOCAL, attributes=attributes, updated_by="elsewhere")
    add_graph_node(node, TimeService())


def _setting_elsewhere(key: str, value: ConfigValue) -> None:
    _elsewhere(f"config:{key}", NodeType.CONFIG, key=key, value=value.model_dump())


Told = List[Tuple[str, Any, Any]]


class TestSettings:
    @pytest.fixture
    def told(self, config_service: GraphConfigService) -> Told:  # noqa: F811
        told: Told = []

        async def listener(key: str, old: Optional[ConfigValue], new: ConfigValue) -> None:
            told.append((key, old.value if old else None, new.value))

        config_service.register_config_listener("*", listener)
        return told

    @pytest.mark.asyncio
    async def test_a_setting_changed_there_is_in_force_here(
        self, config_service: GraphConfigService, told: Told  # noqa: F811
    ) -> None:
        await config_service.set_config("greeting", "hello", updated_by="owner")
        told.clear()
        _setting_elsewhere("greeting", ConfigValue(string_value="good day"))
        held = await config_service.get_config("greeting")
        assert held is not None and held.value.value == "hello", "it is still read from memory"

        await config_service.on_agent_graph_changes(_changed("config:greeting", "consent/42"))

        held = await config_service.get_config("greeting")
        assert held is not None and held.value.value == "good day"
        assert told == [("greeting", "hello", "good day")]

    @pytest.mark.asyncio
    async def test_a_setting_first_made_there_is_told_as_new(
        self, config_service: GraphConfigService, told: Told  # noqa: F811
    ) -> None:
        _setting_elsewhere("greeting", ConfigValue(string_value="good day"))
        await config_service.on_agent_graph_changes(_changed("config:greeting"))
        assert told == [("greeting", None, "good day")]

    @pytest.mark.asyncio
    async def test_what_reads_the_same_is_not_told(
        self, config_service: GraphConfigService, told: Told  # noqa: F811
    ) -> None:
        await config_service.set_config("greeting", "hello", updated_by="owner")
        told.clear()
        await config_service.on_agent_graph_changes(_changed("config:greeting"))
        assert told == []

    @pytest.mark.asyncio
    async def test_when_anything_may_have_changed_every_setting_the_agent_keeps_is_read_again(
        self, config_service: GraphConfigService, told: Told  # noqa: F811
    ) -> None:
        await config_service.set_config("greeting", "hello", updated_by="owner")
        await config_service.set_config("database.main_db", "x.db", updated_by="system")
        told.clear()
        _setting_elsewhere("greeting", ConfigValue(string_value="good day"))
        _setting_elsewhere("farewell", ConfigValue(string_value="bye"))

        await config_service.on_agent_graph_changes(_changed(everything=True))

        assert sorted(told, key=str) == [("farewell", None, "bye"), ("greeting", "hello", "good day")]

    @pytest.mark.asyncio
    async def test_a_setting_forgotten_there_is_gone_here(
        self, config_service: GraphConfigService, told: Told  # noqa: F811
    ) -> None:
        await config_service.set_config("greeting", "hello", updated_by="owner")
        told.clear()
        delete_graph_node("config:greeting", GraphScope.LOCAL)
        await config_service.on_agent_graph_changes(_changed("config:greeting"))
        assert await config_service.get_config("greeting") is None
        assert told == [("greeting", "hello", None)], "whoever holds a copy lets go of it"

    @pytest.mark.asyncio
    async def test_other_nodes_cost_no_reading(
        self, config_service: GraphConfigService, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        read = AsyncMock(return_value={})
        monkeypatch.setattr(config_service, "_newest_by_key", read)
        await config_service.on_agent_graph_changes(_changed("consent/42", "birds"))
        read.assert_not_awaited()


def _trigger(trigger_id: str) -> FilterTrigger:
    return FilterTrigger(
        trigger_id=trigger_id,
        name=trigger_id,
        pattern_type=TriggerType.REGEX,
        pattern="x",
        priority=FilterPriority.HIGH,
        description="a test",
    )


def _profile(user_id: str, seen: datetime, trust: float) -> UserTrustProfile:
    return UserTrustProfile(
        user_id=user_id, user_hash=f"hash{user_id}", first_seen=seen, last_seen=seen, trust_score=trust
    )


NOON = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


class TestTheFilter:
    @pytest_asyncio.fixture
    async def filters(
        self, config_service: GraphConfigService, memory_service: LocalGraphMemoryService  # noqa: F811
    ) -> AsyncIterator[AdaptiveFilterService]:
        service = AdaptiveFilterService(memory_service, TimeService(), config_service=config_service)
        await service.start()
        assert service._init_task is not None
        await service._init_task
        yield service
        await service.stop()

    async def _elsewhere(self, config_service: GraphConfigService, key: str, value: Any) -> None:  # noqa: F811
        _setting_elsewhere(key, ConfigValue(dict_value=value))
        await config_service.on_agent_graph_changes(_changed(f"config:{key}"))

    @pytest.mark.asyncio
    async def test_what_it_learned_of_people_is_a_setting_of_its_own(
        self, filters: AdaptiveFilterService, config_service: GraphConfigService  # noqa: F811
    ) -> None:
        """Together they outgrow what one record of the agent's can hold, and neither would reach its other places."""
        assert filters._config is not None
        filters._config.user_profiles["42"] = _profile("42", NOON, 0.9)
        await filters._save_config("a test")

        settings = await config_service.get_config("adaptive_filter.config")
        profiles = await config_service.get_config("adaptive_filter.profiles")
        assert settings is not None and "user_profiles" not in (settings.value.dict_value or {})
        assert profiles is not None and list(profiles.value.dict_value or {}) == ["42"]

    @pytest.mark.asyncio
    async def test_it_goes_on_with_both_after_a_restart_and_after_an_older_agent(
        self,
        filters: AdaptiveFilterService,
        config_service: GraphConfigService,  # noqa: F811
        memory_service: LocalGraphMemoryService,  # noqa: F811
    ) -> None:
        assert filters._config is not None
        filters._config.user_profiles["42"] = _profile("42", NOON, 0.9)
        await filters._save_config("a test")

        async def started() -> AdaptiveFilterService:
            service = AdaptiveFilterService(memory_service, TimeService(), config_service=config_service)
            await service._initialize()
            return service

        again = (await started())._config
        assert again is not None and again.user_profiles["42"].trust_score == 0.9

        # As 3.1.3 left it: one setting with everything in it, and no other.
        old = filters._config.model_dump(mode="json")
        delete_graph_node("config:adaptive_filter.profiles", GraphScope.LOCAL)
        await config_service.set_config("adaptive_filter.config", old, updated_by="3.1.3")
        config_service._config_cache.clear()
        again = (await started())._config
        assert again is not None and again.user_profiles["42"].trust_score == 0.9

    @pytest.mark.asyncio
    async def test_a_trigger_added_there_filters_here(
        self, filters: AdaptiveFilterService, config_service: GraphConfigService  # noqa: F811
    ) -> None:
        assert filters._config is not None
        filters._config.user_profiles["42"] = _profile("42", NOON, 0.9)
        theirs = filters._config.model_copy(deep=True)
        theirs.review_triggers.append(_trigger("theirs"))
        value = theirs.model_dump(mode="json")
        del value["user_profiles"]

        await self._elsewhere(config_service, "adaptive_filter.config", value)

        assert "theirs" in [t.trigger_id for t in filters._config.review_triggers]
        assert "42" in filters._config.user_profiles, "whom this place knows it goes on knowing"

    @pytest.mark.asyncio
    async def test_of_a_person_what_was_learned_last_stands(
        self, filters: AdaptiveFilterService, config_service: GraphConfigService  # noqa: F811
    ) -> None:
        assert filters._config is not None
        later = NOON + timedelta(hours=1)
        filters._config.user_profiles = {
            "seen here last": _profile("1", later, 0.1),
            "seen there last": _profile("2", NOON, 0.1),
            "only here": _profile("3", NOON, 0.1),
        }
        theirs = {
            "seen here last": _profile("1", NOON, 0.8),
            "seen there last": _profile("2", later, 0.8),
            "only there": _profile("4", NOON, 0.8),
        }
        await self._elsewhere(
            config_service, "adaptive_filter.profiles", {u: p.model_dump(mode="json") for u, p in theirs.items()}
        )
        trust = {user_id: profile.trust_score for user_id, profile in filters._config.user_profiles.items()}
        assert trust == {"seen here last": 0.1, "seen there last": 0.8, "only here": 0.1, "only there": 0.8}

    @pytest.mark.asyncio
    async def test_a_person_made_nameless_there_is_nameless_here(
        self, filters: AdaptiveFilterService, config_service: GraphConfigService  # noqa: F811
    ) -> None:
        assert filters._config is not None
        filters._config.user_profiles = {"42": _profile("42", NOON, 0.9), "43": _profile("43", NOON, 0.9)}
        await filters._save_config("a test")
        both = {u: p.model_dump(mode="json") for u, p in filters._config.user_profiles.items()}
        both["anon_hash42"] = {**both.pop("42"), "user_id": "anon_hash42", "is_anonymous": True}

        await self._elsewhere(config_service, "adaptive_filter.profiles", both)

        assert sorted(filters._config.user_profiles) == ["43", "anon_hash42"]

    @pytest.mark.asyncio
    async def test_what_changes_while_it_saves_is_not_undone_by_its_own_save(
        self, filters: AdaptiveFilterService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert filters._config is not None and filters.config_service is not None
        set_config = filters.config_service.set_config

        async def slowly(**kw: Any) -> None:
            await asyncio.sleep(0.01)
            await set_config(**kw)

        monkeypatch.setattr(filters.config_service, "set_config", slowly)
        await asyncio.gather(*(filters.add_filter_trigger(_trigger(f"t{i}"), "review") for i in range(3)))

        assert {"t0", "t1", "t2"} <= {t.trigger_id for t in filters._config.review_triggers}
        saved = await filters.config_service.get_config("adaptive_filter.config")
        assert saved is not None and saved.value.dict_value is not None
        kept: Any = saved.value.dict_value["review_triggers"]
        assert {"t0", "t1", "t2"} <= {t["trigger_id"] for t in kept}


class TestConsent:
    @pytest_asyncio.fixture
    async def consents(self, temp_db: str) -> AsyncIterator[ConsentService]:  # noqa: F811
        service = ConsentService(time_service=TimeService())
        await service.start()
        yield service
        await service.stop()

    def _consent(self, user_id: str, stream: ConsentStream) -> None:
        now = datetime.now(timezone.utc)
        _elsewhere(
            f"consent/{user_id}",
            NodeType.CONSENT,
            stream=stream.value,
            categories=[ConsentCategory.INTERACTION.value],
            granted_at=now.isoformat(),
            expires_at=(now + timedelta(days=14)).isoformat() if stream is ConsentStream.TEMPORARY else None,
            last_modified=now.isoformat(),
            impact_score=0.0,
            attribution_count=0,
        )

    @pytest.mark.asyncio
    async def test_what_a_person_chose_there_counts_here(self, consents: ConsentService) -> None:
        self._consent("42", ConsentStream.TEMPORARY)
        assert (await consents.get_consent("42")).stream == ConsentStream.TEMPORARY
        self._consent("42", ConsentStream.ANONYMOUS)

        await consents.on_agent_graph_changes(_changed("consent/42"))

        assert (await consents.get_consent("42")).stream == ConsentStream.ANONYMOUS

    @pytest.mark.asyncio
    @pytest.mark.parametrize("everything", [False, True])
    async def test_who_told_it_to_stop_there_has_told_it_here(self, consents: ConsentService, everything: bool) -> None:
        """The other place wrote the decay and the ended consent; here they are only read."""
        self._consent("42", ConsentStream.PARTNERED)
        there = ConsentService(time_service=TimeService())
        await there.revoke_consent("42", "enough")
        assert consents._decay_manager.check_decay_status("42") is None
        anonymized = AsyncMock()
        consents._filter_service = anonymized  # type: ignore[attr-defined]

        named = () if everything else ("consent/42", "consent_decay/42")
        await consents.on_agent_graph_changes(_changed(*named, everything=everything))

        assert consents._decay_manager.check_decay_status("42") is not None
        assert "42" not in consents._consent_cache
        if not everything:
            anonymized.anonymize_user_profile.assert_awaited_with("42")

    @pytest.mark.asyncio
    async def test_a_decay_goes_on_after_a_restart_until_it_is_complete(
        self, consents: ConsentService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._consent("42", ConsentStream.PARTNERED)
        # A withdrawal forgets at once. Here the agent was stopped before it could, and starts without the means to.
        monkeypatch.setattr(consents.forgetting, "let_go", AsyncMock())
        await consents.revoke_consent("42", "enough")
        decay = get_graph_node("consent_decay/42", GraphScope.LOCAL)
        assert decay is not None and isinstance(decay.attributes, dict)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        _elsewhere(
            "consent_decay/41", NodeType.DECAY, **{**decay.attributes, "user_id": "41", "decay_complete_at": long_ago}
        )
        _elsewhere("consent_decay/40", NodeType.DECAY, user_id="40")  # not a decay anybody can read

        again = ConsentService(time_service=TimeService())
        await again.start()
        assert list(again._decay_manager.get_active_decays()) == ["42"]

    @pytest.mark.asyncio
    async def test_a_decay_begun_while_the_graph_is_read_is_kept(self, consents: ConsentService) -> None:
        manager = consents._decay_manager
        self._consent("42", ConsentStream.PARTNERED)
        reading = manager._recorded

        async def begin() -> None:
            await consents.revoke_consent("42", "enough")

        loop = asyncio.get_running_loop()

        def slowly() -> Any:
            found = reading()
            asyncio.run_coroutine_threadsafe(begin(), loop).result(5)
            return found

        manager._recorded = slowly  # type: ignore[method-assign]
        await manager.load()
        assert manager.check_decay_status("42") is not None


@pytest.mark.asyncio
async def test_what_the_agent_says_of_itself_follows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The profile the approvals and the client read is checked again, not at the next thought."""
    from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr("ciris_engine.logic.context.identity_profile.refresh_identity_profile", refresh)
    follow = CIRISRuntime._follow_identity

    await follow(None, _changed("consent/42", "agent_identity"))  # type: ignore[arg-type]
    refresh.assert_not_awaited()
    await follow(None, _changed("agent/identity"))  # type: ignore[arg-type]
    await follow(None, _changed("agent/identity/amendment/defer_1/0a1b2c3d"))  # type: ignore[arg-type]
    await follow(None, _changed(everything=True))  # type: ignore[arg-type]
    assert refresh.await_count == 3


@pytest.mark.asyncio
async def test_the_runtime_listens_from_the_moment_there_is_a_memory() -> None:
    from ciris_engine.logic.runtime.ciris_runtime import CIRISRuntime

    memory = SimpleNamespace(agent_graph=AgentGraphWatch())
    runtime = SimpleNamespace(
        _ensure_config=lambda: None,
        _follow_identity=AsyncMock(),
        service_initializer=SimpleNamespace(initialize_memory_service=AsyncMock(), memory_service=memory),
    )
    await CIRISRuntime._initialize_memory_service(runtime)  # type: ignore[arg-type]
    assert memory.agent_graph._listeners == [runtime._follow_identity]
