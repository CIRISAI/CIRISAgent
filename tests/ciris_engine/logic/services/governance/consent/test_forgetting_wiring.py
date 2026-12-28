"""What has to happen elsewhere so that people are forgotten: their messages count, their notes say whose they are,
housekeeping asks, and nothing writes them again. On a real store where one is needed."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import AsyncIterator, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import pytest_asyncio

from ciris_engine.logic.adapters.api.routes import agent as agent_routes
from ciris_engine.logic.adapters.api.routes import consent as consent_routes
from ciris_engine.logic.adapters.api.routes.users import UpdateUserSettingsRequest, update_my_settings
from ciris_engine.logic.adapters.base_observer import BaseObserver
from ciris_engine.logic.adapters.discord.adapter import DiscordPlatform
from ciris_engine.logic.context.room_audience import node_people
from ciris_engine.logic.context.system_snapshot_helpers import _enrich_single_user_profile
from ciris_engine.logic.handlers.memory import memorize_handler
from ciris_engine.logic.handlers.memory.memorize_handler import MemorizeHandler
from ciris_engine.logic.infrastructure.handlers.shared_helpers import handle_user_consent
from ciris_engine.logic.persistence import add_graph_node, get_graph_node
from ciris_engine.logic.persistence.models.agreements import agreement_of, all_agreements, this_place
from ciris_engine.logic.persistence.models.graph import get_nodes_by_type
from ciris_engine.logic.secrets.service import SecretsService
from ciris_engine.logic.services.governance.adaptive_filter import AdaptiveFilterService
from ciris_engine.logic.services.governance.consent import ConsentService
from ciris_engine.logic.services.governance.consent import service as service_module
from ciris_engine.logic.services.infrastructure.database_maintenance import service as maintenance_module
from ciris_engine.logic.services.infrastructure.database_maintenance.service import DatabaseMaintenanceService
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.logic.utils import logging_config
from ciris_engine.schemas.api.auth import AuthContext, UserRole
from ciris_engine.schemas.consent.core import ConsentStream
from ciris_engine.schemas.runtime.messages import IncomingMessage
from ciris_engine.schemas.services.filters_core import AdaptiveFilterConfig, UserTrustProfile
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.services.operations import MemoryOpResult, MemoryOpStatus

ANA = "wa-2026-12-27-AAAAAA"
BEN = "wa-2026-12-27-BBBBBB"
TERM = timedelta(days=14)


class Clock(TimeService):
    def __init__(self) -> None:
        super().__init__()
        self.at = datetime.now(timezone.utc)

    def now(self) -> datetime:
        return self.at


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest_asyncio.fixture
async def consent(
    test_db: str, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ConsentService]:
    async def is_node_owner(person: str) -> bool:
        return False

    monkeypatch.setattr(service_module, "is_node_owner", is_node_owner)
    service = ConsentService(
        time_service=clock,
        filter_service=SimpleNamespace(knows=lambda person: False, forget_people=AsyncMock(return_value=0)),  # type: ignore[arg-type]
        secrets_service=SimpleNamespace(forget_secrets_of=AsyncMock(return_value=0)),  # type: ignore[arg-type]
        archive_dir=tmp_path,
    )
    await service.start()
    yield service
    await service.stop()


def _ends(person: str) -> Optional[datetime]:
    agreement = agreement_of(person)
    return agreement.expires_at if agreement is not None else None


# ---------------------------------------------------------------------------
# A message counts, whichever way it came
# ---------------------------------------------------------------------------


class AnyAdapter(BaseObserver[IncomingMessage]):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


def _observer(consent: Optional[object]) -> AnyAdapter:
    observer = AnyAdapter(
        on_observe=AsyncMock(),
        bus_manager=SimpleNamespace(consent_service=consent),  # type: ignore[arg-type]
        agent_id="the-agent",
        secrets_service=AsyncMock(process_incoming_text=AsyncMock(side_effect=lambda text, *_, **__: (text, []))),
        origin_service="any",
    )
    observer._apply_message_filtering = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(should_process=False, reasoning="", triggered_filters=[])
    )
    return observer


def _message(author: str, is_bot: bool = False) -> IncomingMessage:
    return IncomingMessage(
        message_id="m",
        author_id=author,
        author_name="x",
        content="hello",
        destination_id="room",
        timestamp=datetime.now(timezone.utc).isoformat(),
        is_bot=is_bot,
    )


@pytest.mark.asyncio
async def test_a_message_on_any_adapter_begins_the_14_days_anew(consent: ConsentService, clock: Clock) -> None:
    observer = _observer(consent)
    await observer.handle_incoming_message(_message(ANA))
    assert _ends(ANA) == clock.now() + TERM, "somebody new has an agreement"
    clock.at += timedelta(days=10)
    await observer.handle_incoming_message(_message(ANA))
    assert _ends(ANA) == clock.now() + TERM


@pytest.mark.asyncio
async def test_the_agents_own_words_and_those_of_bots_do_not_count(consent: ConsentService) -> None:
    observer = _observer(consent)
    await observer.handle_incoming_message(_message("the-agent"))
    await observer.handle_incoming_message(_message("a-bot", is_bot=True))
    assert get_nodes_by_type("audit_entry", GraphScope.IDENTITY) == [] and agreement_of("a-bot") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("service", [None, AsyncMock(they_wrote=AsyncMock(side_effect=RuntimeError("the store")))])
async def test_a_message_is_answered_although_the_agreement_cannot_be_renewed(service: Optional[object]) -> None:
    result = await _observer(service).handle_incoming_message(_message(ANA))
    assert result.filtered  # it went the whole way to the filter


# ---------------------------------------------------------------------------
# The first word to a new person
# ---------------------------------------------------------------------------


def _request(consent: ConsentService) -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(consent_manager=consent)))


def _auth(person: str) -> AuthContext:
    now = datetime.now(timezone.utc)
    return AuthContext(user_id=person, role=UserRole.OBSERVER, permissions=set(), authenticated_at=now)


def _person_node(person: str, clock: Clock) -> None:
    add_graph_node(
        GraphNode(
            id=f"user/{person}",
            type=NodeType.USER,
            scope=GraphScope.LOCAL,
            attributes={"preferred_language": "de", "created_by": "UserSettings"},
        ),
        clock,
    )


@pytest.mark.asyncio
async def test_a_new_person_hears_it_once_also_when_the_app_knew_them_first(
    consent: ConsentService, clock: Clock
) -> None:
    _person_node(ANA, clock)  # the app stored their language before they wrote anything
    assert _ends(ANA) == clock.now() + TERM
    heard = [await agent_routes._handle_consent_for_user(_auth(ANA), "c", _request(consent)) for _ in range(3)]
    assert ["14 days" in notice for notice in heard] == [True, False, False]
    heard = [await agent_routes._handle_consent_for_user(_auth(BEN), "c", _request(consent)) for _ in range(2)]
    assert ["14 days" in notice for notice in heard] == [True, False]


@pytest.mark.asyncio
async def test_who_comes_back_late_hears_it_again_and_starts_from_nothing(
    consent: ConsentService, clock: Clock
) -> None:
    await agent_routes._handle_consent_for_user(_auth(ANA), "c", _request(consent))
    add_graph_node(
        GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"tags": [f"from:{ANA}"]}), clock
    )
    clock.at += timedelta(days=15)
    notice = await agent_routes._handle_consent_for_user(_auth(ANA), "c", _request(consent))
    await consent.forgetting.finished()
    assert "14 days" in notice and _ends(ANA) == clock.now() + TERM
    assert get_graph_node("n", GraphScope.LOCAL) is None


# ---------------------------------------------------------------------------
# What an app is told
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_app_can_tell_what_a_withdrawal_does_and_when_it_is_done(
    consent: ConsentService, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It offers "forget me now" only where the first answer says so, and says "deleted" only when that is true."""

    async def told() -> Tuple[bool, bool, Optional[str]]:
        says = await consent_routes.get_consent_status(_auth(ANA), consent)
        return says.has_consent, says.being_forgotten, says.forgotten_at

    assert (await consent_routes.get_consent_streams()).withdrawal_forgets
    assert await told() == (False, False, None), "somebody new"
    await consent.they_wrote(ANA)
    add_graph_node(
        GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"tags": [f"from:{ANA}"]}), clock
    )
    assert await told() == (True, False, None)
    clock.at += timedelta(hours=1)

    begun, may_go_on = asyncio.Event(), asyncio.Event()

    async def fails_in_the_end(people: object) -> int:
        begun.set()
        await may_go_on.wait()
        raise RuntimeError("the filter")

    with monkeypatch.context() as broken:
        broken.setattr(consent.forgetting._filter, "forget_people", fails_in_the_end)
        await consent_routes.revoke_consent(_auth(ANA), consent)
        await begun.wait()
        clock.at += timedelta(seconds=1)
        assert await told() == (False, True, None)
        may_go_on.set()
        await consent.forgetting.finished()
        assert await told() == (False, True, None), "it failed, and is tried again"
    assert await consent.cleanup_expired() == 1
    assert await told() == (False, False, clock.now().isoformat())
    assert get_graph_node("n", GraphScope.LOCAL) is None


@pytest.mark.asyncio
async def test_to_look_at_ones_consent_is_no_message(consent: ConsentService, clock: Clock) -> None:
    await consent.they_wrote(ANA)
    ends = _ends(ANA)
    clock.at += timedelta(days=3)
    assert (await consent_routes.get_consent_status(_auth(ANA), consent)).expires_at == ends.isoformat()  # type: ignore[union-attr]
    assert (await consent_routes.query_consents(_auth(ANA), consent)).total == 1
    await consent_routes.check_partnership_status(_auth(ANA), consent)
    assert not await consent.check_expiry(ANA) and _ends(ANA) == ends
    await consent.they_wrote(ANA)
    assert _ends(ANA) == clock.now() + TERM


# ---------------------------------------------------------------------------
# One record for a person, and no second one that nobody reads
# ---------------------------------------------------------------------------


def test_a_new_person_gets_the_record_the_service_reads(test_db: str, clock: Clock) -> None:
    _person_node(ANA, clock)
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.stream == ConsentStream.TEMPORARY and not agreement.told
    written = {n.id for n in get_nodes_by_type("consent", GraphScope.LOCAL)}
    assert written == {f"consent/{ANA}", "consent_forgetting/this place"}, "and what this place is called"
    assert [a.person for a in all_agreements()] == [ANA] and agreement.renewed_in == this_place(clock)


@pytest.mark.asyncio
async def test_an_agreement_somebody_has_is_left_alone(consent: ConsentService, clock: Clock) -> None:
    await consent.they_wrote(ANA)
    ends = _ends(ANA)
    clock.at += timedelta(days=20)
    _person_node(ANA, clock)
    assert _ends(ANA) == ends, "an ended one is not begun anew by what the agent stores"


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------


def _handler(clock: Clock) -> MemorizeHandler:
    handler = MemorizeHandler.__new__(MemorizeHandler)
    handler.time_service = clock  # type: ignore[misc]
    memory = SimpleNamespace(memorize=AsyncMock(return_value=MemoryOpResult(status=MemoryOpStatus.OK)))
    handler.bus_manager = SimpleNamespace(memory=memory)  # type: ignore[assignment]
    handler.complete_thought_and_create_followup = Mock(side_effect=lambda **said: said["follow_up_content"])  # type: ignore[method-assign]
    return handler


def _act(person: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(channel_context=SimpleNamespace(channel_id="discord_1"), author_id=person)


@pytest.mark.asyncio
async def test_a_note_of_two_people_goes_on_being_of_both(consent: ConsentService, clock: Clock) -> None:
    """Ben's words are merged into what is stored from Ana. It goes when neither of them has an agreement any more."""
    handler = _handler(clock)
    draft = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "horses"})
    for person in (ANA, BEN, ANA):
        _person_node(person, clock)
        await consent.they_wrote(person)
        await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(person))  # type: ignore[arg-type]
        add_graph_node(handler.bus_manager.memory.memorize.await_args.kwargs["node"], clock)
    stored = get_graph_node("n", GraphScope.LOCAL)
    assert stored is not None and sorted(node_people(stored)) == [ANA, BEN]
    # In a dream it goes over the note by itself.
    await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act("unknown"))  # type: ignore[arg-type]
    add_graph_node(handler.bus_manager.memory.memorize.await_args.kwargs["node"], clock)
    clock.at += timedelta(days=10)
    await consent.they_wrote(BEN)
    clock.at += timedelta(days=5)
    assert await consent.cleanup_expired() == 1 and get_graph_node("n", GraphScope.LOCAL) is not None
    clock.at += timedelta(days=10)
    assert await consent.cleanup_expired() == 1 and get_graph_node("n", GraphScope.LOCAL) is None


@pytest.mark.asyncio
async def test_nothing_is_noted_from_somebody_whose_agreement_has_ended(consent: ConsentService, clock: Clock) -> None:
    """The answer to an old question of theirs can still come after they are forgotten."""
    await consent.they_wrote(ANA)
    clock.at += timedelta(days=15)
    handler = _handler(clock)
    draft = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "x"})
    said = await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
    assert "MEMORIZE BLOCKED" in str(said)
    handler.bus_manager.memory.memorize.assert_not_awaited()
    await consent.they_wrote(ANA)
    await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
    handler.bus_manager.memory.memorize.assert_awaited_once()


@pytest.mark.asyncio
async def test_nothing_is_noted_when_the_agreement_cannot_be_read(
    consent: ConsentService, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memorize_handler, "is_over", Mock(side_effect=RuntimeError("the store")))
    handler = _handler(clock)
    draft = GraphNode(id="n", type=NodeType.CONCEPT, scope=GraphScope.LOCAL, attributes={"content": "horses"})
    said = await handler._execute_memorize(draft, SimpleNamespace(thought_id="t"), None, _act(ANA))  # type: ignore[arg-type]
    assert said == "Failed to memorize node 'n': RuntimeError: the store"
    handler.bus_manager.memory.memorize.assert_not_awaited()


@pytest.mark.asyncio
async def test_what_the_agent_notes_does_not_begin_their_14_days_anew(consent: ConsentService, clock: Clock) -> None:
    await consent.they_wrote(ANA)
    ends = _ends(ANA)
    clock.at += timedelta(days=5)
    node = GraphNode(id=f"user/{ANA}", type=NodeType.USER, scope=GraphScope.LOCAL, attributes={})
    assert await handle_user_consent(ANA, node, ConsentService(time_service=clock), clock) == (None, True)
    assert _ends(ANA) == ends


@pytest.mark.asyncio
async def test_an_old_message_in_a_room_does_not_bring_somebody_back(consent: ConsentService, clock: Clock) -> None:
    memory = SimpleNamespace(recall=AsyncMock(return_value=[]), memorize=AsyncMock())
    await consent.they_wrote(ANA)
    agreement = agreement_of(ANA)
    assert agreement is not None
    consent.forgetting.note(ANA, {"expires_at": (datetime.now(timezone.utc) - TERM).isoformat()})
    assert await _enrich_single_user_profile(ANA, memory, "room") is None  # type: ignore[arg-type]
    memory.memorize.assert_not_awaited()
    assert await _enrich_single_user_profile(BEN, memory, "room") is not None  # type: ignore[arg-type]
    memory.memorize.assert_awaited_once()


# ---------------------------------------------------------------------------
# Who can run out of time: whoever came with an id, not whoever a note is about
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_who_came_with_an_id_can_run_out_of_time(consent: ConsentService, clock: Clock) -> None:
    """The two places that make a user node for an id say so on it."""

    async def store(node: GraphNode) -> None:
        add_graph_node(node, clock)

    memory = SimpleNamespace(recall=AsyncMock(return_value=[]), memorize=AsyncMock(side_effect=store))
    await _enrich_single_user_profile(ANA, memory, "room")  # type: ignore[arg-type]
    app = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(memory_service=memory)))
    asked = UpdateUserSettingsRequest(preferred_language="de")
    await update_my_settings(app, asked, _auth(BEN))  # type: ignore[arg-type]
    clock.at += timedelta(days=15)
    assert await consent.cleanup_expired() == 2
    assert get_graph_node(f"user/{ANA}", GraphScope.LOCAL) is None
    assert get_graph_node(f"user/{BEN}", GraphScope.LOCAL) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("store_says", [None, RuntimeError("the store")])
async def test_discord_says_which_id_is_the_agent(monkeypatch: pytest.MonkeyPatch, store_says: object) -> None:
    consent = SimpleNamespace(this_is_the_agent=AsyncMock(side_effect=store_says))
    platform = DiscordPlatform.__new__(DiscordPlatform)
    platform.runtime = SimpleNamespace(bus_manager=SimpleNamespace(consent_service=consent))  # type: ignore[assignment]
    platform.client = SimpleNamespace(user=SimpleNamespace(id=115162342108151623), start=AsyncMock())  # type: ignore[assignment]
    platform.discord_adapter = SimpleNamespace(wait_until_ready=AsyncMock(return_value=True))  # type: ignore[assignment]
    platform.token = "t"
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert await platform._connect_to_discord() is True, "it works all the same when the store refuses"
    consent.this_is_the_agent.assert_awaited_once_with("115162342108151623")


# ---------------------------------------------------------------------------
# The filter and the keys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_filter_forgets_them_under_every_name(clock: Clock) -> None:
    config = SimpleNamespace(set_config=AsyncMock())
    service = AdaptiveFilterService(memory_service=object(), time_service=clock, config_service=config)  # type: ignore[arg-type]
    hashed = service._hash_user_id

    def profile(name: str, person: str) -> UserTrustProfile:
        now = clock.now()
        return UserTrustProfile(user_id=name, user_hash=hashed(person), first_seen=now, last_seen=now)

    names = {ANA: ANA, f"anon_{hashed(ANA)}": ANA, BEN: BEN, f"anon_{hashed(BEN)}": BEN}
    service._config = AdaptiveFilterConfig(user_profiles={name: profile(name, who) for name, who in names.items()})
    assert service.knows(ANA) and service.knows(BEN) and not service.knows("somebody else")
    del service._config.user_profiles[ANA]
    assert service.knows(ANA), "by the other name"
    service._config.user_profiles[ANA] = profile(ANA, ANA)
    assert await service.forget_people([ANA]) == 2 and not service.knows(ANA)
    assert set(service._config.user_profiles) == {BEN, f"anon_{hashed(BEN)}"}
    saved = config.set_config.await_args_list
    assert [call.kwargs["key"] for call in saved] == ["adaptive_filter.config", "adaptive_filter.profiles"]
    assert ANA not in str(saved) and hashed(ANA) not in str(saved)
    assert await service.forget_people([ANA]) == 0
    assert config.set_config.await_count == 2, "nothing to save"


@pytest.mark.asyncio
async def test_a_key_somebody_else_wrote_as_well_stays() -> None:
    service = SecretsService.__new__(SecretsService)
    service._writers = {"of-ana": {ANA}, "of-both": {ANA, BEN}}
    service.forget_secret = AsyncMock(return_value=True)  # type: ignore[method-assign]
    assert await service.forget_secrets_of([ANA], ["of-ana", "of-both", "from-before-a-restart"]) == 2
    assert [call.args[0] for call in service.forget_secret.await_args_list] == ["of-ana", "from-before-a-restart"]
    assert service._writers == {"of-both": {BEN}}


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


@pytest.fixture
def housekeeping(clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DatabaseMaintenanceService:
    consent = SimpleNamespace(cleanup_expired=AsyncMock(return_value=0))
    service = DatabaseMaintenanceService(
        time_service=clock, archive_dir_path=str(tmp_path), bus_manager=SimpleNamespace(consent_service=consent)
    )
    for other in ("_invoke_persist_maintenance", "_cleanup_stale_wakeup_tasks", "_cleanup_old_active_tasks"):
        monkeypatch.setattr(service, other, AsyncMock())
    return service


def _halt(monkeypatch: pytest.MonkeyPatch, halted: bool) -> None:
    latch = MagicMock(halted=halted)
    monkeypatch.setattr(maintenance_module, "read_halt_latch", AsyncMock(return_value=latch))


@pytest.mark.asyncio
async def test_housekeeping_asks_every_time_but_not_during_a_halt(housekeeping, monkeypatch) -> None:
    _halt(monkeypatch, False)
    await housekeeping._run_scheduled_task()
    housekeeping.bus_manager.consent_service.cleanup_expired.assert_awaited_once()
    _halt(monkeypatch, True)
    await housekeeping._run_scheduled_task()
    housekeeping.bus_manager.consent_service.cleanup_expired.assert_awaited_once()


@pytest.mark.asyncio
async def test_housekeeping_goes_on_when_forgetting_fails(housekeeping, monkeypatch) -> None:
    _halt(monkeypatch, False)
    housekeeping.bus_manager.consent_service.cleanup_expired.side_effect = RuntimeError("the store")
    logs: List[datetime] = []
    monkeypatch.setattr(logging_config, "let_old_logs_go", logs.append)
    await housekeeping._run_scheduled_task()
    assert len(logs) == 1


@pytest.mark.asyncio
async def test_the_archive_is_not_read_while_a_start_fills_it(housekeeping, monkeypatch) -> None:
    order: List[str] = []

    async def fills(now: datetime) -> int:
        order.append("begins")
        await asyncio.sleep(0.05)
        order.append("ends")
        return 0

    async def forgets() -> int:
        order.append("forgets")
        return 0

    _halt(monkeypatch, False)
    monkeypatch.setattr(housekeeping, "_archive_old_thoughts", fills)
    housekeeping.bus_manager.consent_service.cleanup_expired = forgets
    for step in (
        "_reclaim_orphaned_processing_thoughts",
        "_cleanup_invalid_thoughts",
        "_cleanup_runtime_config",
        "_dedupe_adapter_configs",
        "_cleanup_non_persistent_adapters",
        "_check_legacy_covenant_config",
        "_sweep_old_active_tasks_at_startup",
        "_cleanup_duplicate_temporal_edges",
    ):
        monkeypatch.setattr(housekeeping, step, AsyncMock())
    for read in ("get_tasks_by_status", "get_thoughts_by_status"):
        monkeypatch.setattr(maintenance_module, read, lambda *_: [])
    start = asyncio.create_task(housekeeping.perform_startup_cleanup())
    while "begins" not in order:
        await asyncio.sleep(0.005)
    await housekeeping._run_scheduled_task()
    await start
    assert order == ["begins", "ends", "forgets"]
