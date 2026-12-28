"""Somebody whose agreement has ended is forgotten, and nobody else loses anything. On a real store."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, Collection, Dict, List, Optional, Set
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from ciris_engine.logic.persistence import (
    add_correlation,
    add_graph_node,
    add_task,
    add_thought,
    get_correlations_by_channel,
    get_graph_node,
    get_task_by_id,
    get_thoughts_by_task_id,
)
from ciris_engine.logic.persistence.models import correlations as rows
from ciris_engine.logic.persistence.models import graph as graph_module
from ciris_engine.logic.persistence.models.agreements import agreement_of, all_agreements
from ciris_engine.logic.persistence.models.graph import delete_graph_node, get_nodes_by_type, get_persist_engine
from ciris_engine.logic.persistence.models.tasks import update_task_status
from ciris_engine.logic.services.governance.consent import ConsentService
from ciris_engine.logic.services.governance.consent import forgetting as forgetting_module
from ciris_engine.logic.services.governance.consent import service as service_module
from ciris_engine.logic.services.governance.consent.forgetting import _Theirs
from ciris_engine.logic.services.lifecycle.time import TimeService
from ciris_engine.schemas.consent.core import ConsentCategory, ConsentRequest, ConsentStream
from ciris_engine.schemas.runtime.enums import TaskOrigin, TaskStatus, ThoughtStatus, ThoughtType
from ciris_engine.schemas.runtime.models import Task, TaskContext, Thought
from ciris_engine.schemas.secrets.core import SecretReference
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.telemetry.core import (
    ServiceCorrelation,
    ServiceCorrelationStatus,
    ServiceRequestData,
    ServiceResponseData,
)

ANA = "wa-2026-12-27-AAAAAA"
GONE = "wa-2026-12-01-DDDDDD"
BEN = "wa-2026-12-27-BBBBBB"
OWNER = "wa-root-urn:ietf:params:oauth:ckt:sha-256:the-owners-key"
WORDS = "LIKES-HORSES"


class Clock(TimeService):
    def __init__(self) -> None:
        super().__init__()
        self.at = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.at

    def forward(self, days: float) -> None:
        self.at += timedelta(days=days)


class Filter:
    def __init__(self) -> None:
        self.profiles: Set[str] = {ANA, BEN, OWNER}

    def knows(self, person: str) -> bool:
        return person in self.profiles

    async def forget_people(self, people: Collection[str]) -> int:
        gone = self.profiles & set(people)
        self.profiles -= gone
        return len(gone)


class Secrets:
    def __init__(self) -> None:
        self.asked: Set[str] = set()
        self.stored: Dict[str, datetime] = {}

    async def forget_secrets_of(self, people: Collection[str], uuids: Collection[str]) -> int:
        self.asked |= set(uuids)
        return len(uuids)

    async def list_all_secrets(self) -> List[SecretReference]:
        return [
            SecretReference(
                uuid=name,
                description="a key",
                context_hint="",
                sensitivity="HIGH",
                detected_pattern="api_key",
                auto_decapsulate_actions=[],
                created_at=made,
            )
            for name, made in self.stored.items()
        ]

    async def forget_secret(self, secret_uuid: str, accessor: str = "agent") -> bool:
        return self.stored.pop(secret_uuid, None) is not None


class Home:
    """What an agent has after somebody talked with it."""

    def __init__(self, clock: Clock, archive: Path) -> None:
        self.clock, self.archive = clock, archive
        self.filter, self.secrets = Filter(), Secrets()
        self.consent = self.service()
        self._n = 0

    def service(self) -> ConsentService:
        return ConsentService(
            time_service=self.clock,
            filter_service=self.filter,  # type: ignore[arg-type]
            secrets_service=self.secrets,  # type: ignore[arg-type]
            archive_dir=self.archive,
        )

    def note(
        self, node_id: str, kind: NodeType = NodeType.CONCEPT, scope: GraphScope = GraphScope.LOCAL, **says
    ) -> None:
        now = self.clock.now()
        node = GraphNode(id=node_id, type=kind, scope=scope, attributes=says, updated_by="test", updated_at=now)
        add_graph_node(node, self.clock)

    def message(
        self,
        person: str,
        text: str,
        channel: Optional[str] = None,
        status: TaskStatus = TaskStatus.COMPLETED,
        origin: TaskOrigin = TaskOrigin.USER,
        parent: Optional[str] = None,
    ) -> str:
        """A message with what the agent makes of it: chat rows, a task, a thought, a row about the thought."""
        self._n += 1
        task_id, now = f"task-{self._n}", self.clock.now()
        channel = channel or f"api_{person}"
        context = TaskContext(
            channel_id=channel, user_id=person, correlation_id=f"c-{self._n}", parent_task_id=parent, origin=origin
        )
        add_task(
            Task(
                task_id=task_id,
                channel_id=channel,
                description=f"Respond to message from @x (ID: {person}): '{text}'",
                status=status,
                priority=0,
                created_at=now.isoformat(),
                updated_at=now.isoformat(),
                parent_task_id=parent,
                context=context,
            )
        )
        add_thought(
            Thought(
                thought_id=f"th-{self._n}",
                source_task_id=task_id,
                thought_type=ThoughtType.STANDARD,
                status=ThoughtStatus.COMPLETED,
                created_at=now.isoformat(),
                updated_at=now.isoformat(),
                content=f"they say: {text}",
                channel_id=channel,
            )
        )
        self.row("observe", channel, {"content": text, "author_id": person, "author_name": "x"})
        self.row("speak", channel, {"content": f"about {text}"})
        self.row("check", None, {"what": "a row about the thought"}, task_id=task_id)
        return task_id

    def row(
        self, action: str, channel: Optional[str], parameters: Dict[str, str], task_id: Optional[str] = None
    ) -> None:
        self._n += 1
        now = self.clock.now() + timedelta(milliseconds=self._n)
        add_correlation(
            ServiceCorrelation(
                correlation_id=f"row-{self._n}",
                service_type="api",
                handler_name="APIAdapter",
                action_type=action,
                request_data=ServiceRequestData(
                    service_type="api",
                    method_name=action,
                    channel_id=channel,
                    task_id=task_id,
                    parameters=parameters,
                    request_timestamp=now,
                ),
                response_data=ServiceResponseData(
                    success=True, result_summary="", execution_time_ms=0, response_timestamp=now
                ),
                status=ServiceCorrelationStatus.COMPLETED,
                created_at=now,
                updated_at=now,
                timestamp=now,
            ),
            self.clock,
        )

    def archived(self, name: str, *people: str) -> Path:
        path = self.archive / f"archive_thoughts_{name}.jsonl"
        lines = [
            json.dumps(
                {
                    "thought_id": f"old-{person}",
                    "source_task_id": "gone",
                    "channel_id": f"api_{person}",
                    "created_at": self.clock.now().isoformat(),
                    "content": f"{WORDS} of {person}",
                    "context": {"verified_sender": {"user_id": person}},
                }
            )
            for person in people
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    async def talk(self, person: str) -> str:
        await self.consent.they_wrote(person)
        task = self.message(person, f"{WORDS} {person}")
        self.note(f"user/{person}", NodeType.USER, learned=WORDS)
        self.note(f"preferences/{person}", city="Paris")
        self.note(f"note-from-{person[-6:]}", content=WORDS, tags=[f"room:api_{person}", f"from:{person}"])
        return task

    def notes_of(self, person: str) -> List[str]:
        names = (f"user/{person}", f"preferences/{person}", f"note-from-{person[-6:]}")
        return [name for name in names if get_graph_node(name, GraphScope.LOCAL) is not None]

    def chat(self, person: str) -> List[str]:
        return [c.request_data.parameters["content"] for c in get_correlations_by_channel(f"api_{person}")]


def _written_down() -> List[str]:
    return [n.id for n in get_nodes_by_type("consent", GraphScope.LOCAL) if n.id.startswith("consent_owed/")]


@pytest.fixture
def owner_is(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Optional[bool]]:
    """Who the node says is its owner; None: it cannot be read."""
    answers: Dict[str, Optional[bool]] = {OWNER: True}

    async def is_node_owner(person: str) -> Optional[bool]:
        return answers.get(person, False)

    monkeypatch.setattr(service_module, "is_node_owner", is_node_owner)
    return answers


@pytest_asyncio.fixture
async def home(test_db: str, tmp_path: Path, owner_is: Dict[str, Optional[bool]]) -> AsyncIterator[Home]:
    made = Home(Clock(), tmp_path)
    await made.consent.start()
    yield made
    await made.consent.stop()


# ---------------------------------------------------------------------------
# 14 days
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_14_days_without_a_word_nothing_of_theirs_is_left(home: Home, store_that_cannot: None) -> None:
    task = await home.talk(ANA)
    only_hers, of_both = home.archived("a", ANA), home.archived("b", ANA, BEN)
    home.clock.forward(8)
    bens = await home.talk(BEN)
    home.clock.forward(7)

    assert await home.consent.cleanup_expired() == 1

    assert home.notes_of(ANA) == [] and home.chat(ANA) == []
    assert get_task_by_id(task) is None and get_thoughts_by_task_id(task) == []
    assert not only_hers.exists() and [ANA in line for line in of_both.read_text().splitlines()] == [False]
    assert ANA not in home.filter.profiles
    record = agreement_of(ANA)
    assert record is not None and record.forgotten() and record.chat_rows_owed, "the record itself stays"
    channels = [channel.channel_id for channel in rows.get_active_channels_by_adapter("api", 30, home.clock)]
    assert channels == [f"api_{BEN}"], "nobody sees any more that there was a chat with her"

    assert len(home.notes_of(BEN)) == 3 and len(home.chat(BEN)) == 2 and get_task_by_id(bens) is not None
    assert BEN in home.filter.profiles and len(get_thoughts_by_task_id(bens)) == 1
    assert await home.consent.cleanup_expired() == 0, "once is enough"


@pytest.mark.asyncio
async def test_what_this_home_has_done_stands_beside_the_agreement(home: Home) -> None:
    """An agent that runs in several places has the agreement in all of them, and tasks and chats in each."""
    await home.talk(ANA)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    agreement = get_graph_node(f"consent/{ANA}", GraphScope.LOCAL)
    assert agreement is not None and isinstance(agreement.attributes, dict)
    assert not {"forgotten_at", "waiting_tasks", "chat_rows_owed"} & set(agreement.attributes)
    assert agreement.attributes["forget_before"], "from when on nothing is shown holds everywhere"


@pytest.mark.asyncio
async def test_a_message_begins_the_14_days_anew(home: Home) -> None:
    await home.talk(ANA)
    home.clock.forward(13)
    await home.consent.they_wrote(ANA)
    home.clock.forward(13)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(ANA)) == 3 and len(home.chat(ANA)) == 2
    home.clock.forward(1.1)
    assert await home.consent.cleanup_expired() == 1 and home.notes_of(ANA) == []


@pytest.mark.asyncio
async def test_who_wrote_within_the_term_is_kept_although_their_record_ran_out(home: Home) -> None:
    """The renewal failed, whatever the reason. The task of their last message still says that they were here."""
    await home.talk(ANA)
    home.clock.forward(10)
    home.message(ANA, "I am here")
    home.clock.forward(5)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(ANA)) == 3
    record = agreement_of(ANA)
    assert record is not None and record.expires_at == home.clock.now() + timedelta(days=9)
    home.clock.forward(9.1)
    assert await home.consent.cleanup_expired() == 1


@pytest.mark.asyncio
async def test_a_guidance_task_is_not_a_message_of_theirs(home: Home) -> None:
    await home.talk(ANA)
    home.clock.forward(12)
    home.message(ANA, "guidance", origin=TaskOrigin.ENGINE_GUIDANCE)
    home.clock.forward(3)
    assert await home.consent.cleanup_expired() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [ConsentStream.PARTNERED, ConsentStream.ANONYMOUS])
async def test_nobody_else_is_forgotten(home: Home, stream: ConsentStream) -> None:
    await home.talk(ANA)
    chosen = ConsentRequest(user_id=ANA, stream=stream, categories=[ConsentCategory.INTERACTION], reason="mine")
    await home.consent.grant_consent(chosen, requester_is_steward=True)
    home.clock.forward(100)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(ANA)) == 3


# ---------------------------------------------------------------------------
# The owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_owner_who_was_never_asked_is_not_forgotten(home: Home) -> None:
    await home.talk(OWNER)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(OWNER)) == 3
    record = agreement_of(OWNER)
    assert record is not None and record.stream == ConsentStream.PARTNERED


@pytest.mark.asyncio
async def test_an_owner_who_was_never_asked_loses_nothing_by_coming_back_late(home: Home) -> None:
    await home.talk(OWNER)
    home.clock.forward(15)
    await home.consent.they_wrote(OWNER)
    await home.consent.forgetting.finished()
    record = agreement_of(OWNER)
    assert len(home.notes_of(OWNER)) == 3 and len(home.chat(OWNER)) == 2
    assert record is not None and record.stream == ConsentStream.PARTNERED


@pytest.mark.asyncio
async def test_an_owner_who_chose_it_is_forgotten(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    await home.talk(OWNER)

    async def chose(manager: object, person: str) -> bool:
        return True

    monkeypatch.setattr(service_module, "owner_chose_consent", chose)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1 and home.notes_of(OWNER) == []


@pytest.mark.asyncio
async def test_nobody_is_forgotten_while_the_owner_cannot_be_told_apart(home: Home, owner_is) -> None:
    await home.talk(ANA)
    owner_is[ANA] = None
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(ANA)) == 3
    owner_is[ANA] = False
    assert await home.consent.cleanup_expired() == 1


# ---------------------------------------------------------------------------
# A home from before
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["system", "local_user"])
async def test_a_name_that_is_no_one_persons_does_not_run_out(home: Home, name: str) -> None:
    """The engine's own tasks carry "system", and a wakeup makes a user node for it. The command line has one name for
    whoever sits at the agent's own keyboard."""
    wakeup = home.message(name, "are you awake", channel="home", origin=TaskOrigin.ENGINE_WAKEUP)
    home.note(f"user/{name}", NodeType.USER, created_by="UserEnrichment")
    archive = home.archived("a", name)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0
    assert get_task_by_id(wakeup) is not None and archive.exists()
    assert get_graph_node(f"user/{name}", GraphScope.LOCAL) is not None
    record = agreement_of(name)
    assert record is not None and record.expires_at is None, "not looked at again every hour"
    await home.consent.forgetting.let_go(name)
    await home.consent.forgetting.finished()
    assert get_task_by_id(wakeup) is not None and archive.exists()


@pytest.mark.asyncio
async def test_what_the_agent_was_told_about_somebody_is_of_who_told_it(home: Home) -> None:
    """The owner speaks of Alexander, and the agent writes that down under the name. He never writes to it himself."""
    home.note("user/Alexander", NodeType.USER, likes="horses", tags=[f"room:api_{OWNER}", f"from:{OWNER}"])
    home.note("user/Maximilian", NodeType.USER, likes="boats")  # from before notes said whose words they were
    home.note("a-note", friend="Alexander")
    await home.talk(ANA)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1, "Ana"
    for left in ("user/Alexander", "user/Maximilian", "a-note"):
        assert get_graph_node(left, GraphScope.LOCAL) is not None
    home.clock.forward(30)
    assert await home.consent.cleanup_expired() == 0
    assert (await home.consent.get_consent("Alexander", extend_expiry=False)).expires_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("known_by", ["the filter", "a task", "a node made for an id"])
async def test_somebody_elses_own_node_stays_whatever_was_said_about_them(home: Home, known_by: str) -> None:
    """Ana speaks of Ben and of Maria, and the agent writes it down under their names. Ben is here as well."""
    by_id = {"created_by": "UserEnrichment"} if known_by == "a node made for an id" else {}
    home.filter.profiles = {ANA, BEN} if known_by == "the filter" else {ANA}
    await home.talk(ANA)
    home.note(f"user/{BEN}", NodeType.USER, likes="tea", tags=[f"room:api_{ANA}", f"from:{ANA}"], **by_id)
    home.note("user/Maria", NodeType.USER, likes="tea", tags=[f"room:api_{ANA}", f"from:{ANA}"])
    home.clock.forward(14)
    await home.consent.they_wrote(BEN)
    if known_by == "a task":
        home.message(BEN, "hello")
    home.clock.forward(0.1)
    assert await home.consent.cleanup_expired() == 1 and home.notes_of(ANA) == []
    assert get_graph_node(f"user/{BEN}", GraphScope.LOCAL) is not None
    assert get_graph_node("user/Maria", GraphScope.LOCAL) is None, "that was Ana's to tell"


@pytest.mark.asyncio
@pytest.mark.parametrize("known_by", ["a message that named them", "the app's settings", "the filter"])
async def test_somebody_who_never_got_an_answer_is_forgotten_as_well(home: Home, known_by: str) -> None:
    somebody = "815162342108151623"
    if known_by == "the filter":
        await home.consent.they_wrote(somebody)
        home.filter.profiles.add(somebody)
    else:
        made_by = {"a message that named them": "UserEnrichment", "the app's settings": "UserSettings"}[known_by]
        home.note(f"user/{somebody}", NodeType.USER, created_by=made_by)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    assert get_graph_node(f"user/{somebody}", GraphScope.LOCAL) is None and somebody not in home.filter.profiles


@pytest.mark.asyncio
async def test_the_agents_own_id_has_no_end(home: Home) -> None:
    """Every message to it on Discord names it, so it has a user node like everybody who is named."""
    itself = "115162342108151623"
    home.note(f"user/{itself}", NodeType.USER, created_by="UserEnrichment")
    await home.consent.this_is_the_agent(itself)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0
    assert get_graph_node(f"user/{itself}", GraphScope.LOCAL) is not None
    another = "225162342108151623"  # said before anybody named it
    await home.consent.this_is_the_agent(another)
    home.note(f"user/{another}", NodeType.USER, created_by="UserEnrichment")
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_is_not_written_over(test_db: str, tmp_path: Path, owner_is) -> None:
    home = Home(Clock(), tmp_path)
    home.note(f"consent/{ANA}", NodeType.CONSENT, stream="something else")
    home.note(f"consent_user/{ANA}", NodeType.CONSENT, stream="temporary")
    await home.consent.start()
    record = get_graph_node(f"consent/{ANA}", GraphScope.LOCAL)
    assert record is not None and record.attributes["stream"] == "something else"  # type: ignore[index]
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 0


@pytest.mark.asyncio
async def test_the_first_start_gives_everybody_14_days(test_db: str, tmp_path: Path, owner_is) -> None:
    clock = Clock()
    old = Home(clock, tmp_path)
    long_ago = (clock.now() - timedelta(days=60)).isoformat()
    for person, more in ((ANA, {}), (BEN, {"revoked": True, "decay_initiated": long_ago})):
        old.note(f"consent/{person}", NodeType.CONSENT, stream="temporary", expires_at=long_ago, **more)
        old.note(f"user/{person}", NodeType.USER, learned=WORDS)
    # Somebody whom a message on Discord named had a user node and the second record only.
    old.note("user/discord-4815162342", NodeType.USER, created_by="UserEnrichment")
    delete_graph_node("consent/discord-4815162342", GraphScope.LOCAL)
    old.note(
        "consent_user/discord-4815162342", NodeType.CONSENT, user_id="user/discord-4815162342", expires_at=long_ago
    )
    old.note(f"consent_user/{ANA}", NodeType.CONSENT, user_id=f"user/{ANA}", expires_at=long_ago)
    old.message(ANA, "hello")

    clock.forward(1)
    await old.consent.start()
    assert await old.consent.cleanup_expired() == 1, "who had withdrawn gets no more time"
    assert get_graph_node(f"user/{BEN}", GraphScope.LOCAL) is None
    assert get_graph_node(f"user/{ANA}", GraphScope.LOCAL) is not None
    until = clock.now() + timedelta(days=14)
    assert {a.person: a.expires_at for a in all_agreements() if a.person != BEN} == {
        ANA: until,
        "discord-4815162342": until,
    }
    assert not [n.id for n in get_nodes_by_type("consent", GraphScope.LOCAL) if n.id.startswith("consent_user/")]
    await old.consent.stop()

    clock.forward(5)
    again = old.service()
    await again.start()
    record = agreement_of(ANA)
    assert record is not None and record.expires_at == until, "only the first start gives more time"
    clock.forward(9.1)
    assert await again.cleanup_expired() == 2
    await again.stop()


# ---------------------------------------------------------------------------
# Withdrawing, coming back, being stopped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_withdrawal_forgets_at_once(home: Home) -> None:
    await home.talk(ANA)
    home.clock.forward(1)
    await home.consent.revoke_consent(ANA, "please")
    assert home.chat(ANA) == [], "the old chat is not shown from this moment on"
    await home.consent.forgetting.finished()
    assert home.notes_of(ANA) == []
    record, decay = agreement_of(ANA), home.consent._decay_manager.check_decay_status(ANA)
    assert record is not None and record.revoked and record.forgotten()
    assert decay is not None and decay.patterns_anonymized and decay.decay_complete_at == home.clock.now()


@pytest.mark.asyncio
async def test_a_service_that_does_not_know_every_place_leaves_it_to_the_one_that_does(home: Home) -> None:
    """A route makes one for itself when it is asked before the agent's services are up."""
    await home.talk(ANA)
    archive = home.archived("a", ANA)
    home.clock.forward(0.1)
    stand_in = ConsentService(time_service=home.clock)
    await stand_in.revoke_consent(ANA, "forget me")
    await stand_in.forgetting.finished()
    assert home.chat(ANA) == [], "their old chat is shown to nobody any more"
    assert await stand_in.cleanup_expired() == 0
    record = agreement_of(ANA)
    assert record is not None and record.broken_off(), "it does not say that everything is gone"
    assert await home.consent.cleanup_expired() == 1
    assert home.notes_of(ANA) == [] and not archive.exists() and ANA not in home.filter.profiles


@pytest.mark.asyncio
async def test_a_withdrawal_stands_in_their_history(home: Home) -> None:
    await home.talk(ANA)
    await home.consent.revoke_consent(ANA, "please")
    entries = get_nodes_by_type("audit_entry", GraphScope.IDENTITY, attributes={"user_id": ANA, "service": "consent"})
    assert "please" in [e.attributes.get("reason") for e in entries]  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_who_comes_back_starts_from_nothing(home: Home) -> None:
    """Also when nothing had run in between: the agent was switched off, and their message is the first thing it hears."""
    await home.talk(ANA)
    home.clock.forward(20)
    await home.consent.they_wrote(ANA)
    new = home.message(ANA, "hello again")
    home.note(f"note-new-{ANA[-6:]}", content="new", tags=[f"room:api_{ANA}", f"from:{ANA}"])
    assert home.chat(ANA) == ["hello again", "about hello again"]
    await home.consent.forgetting.finished()

    assert home.notes_of(ANA) == [] and get_task_by_id("task-1") is None
    assert get_task_by_id(new) is not None and get_graph_node(f"note-new-{ANA[-6:]}", GraphScope.LOCAL) is not None
    record = agreement_of(ANA)
    assert record is not None and record.expires_at == home.clock.now() + timedelta(days=14)
    assert await home.consent.cleanup_expired() == 0


@pytest.mark.asyncio
async def test_who_wrote_within_the_term_loses_nothing_by_coming_back(home: Home) -> None:
    """Their agreement ran out all the same, as after a renewal that the store refused."""
    await home.talk(ANA)
    home.clock.forward(8)
    home.message(ANA, "I am still here")
    home.clock.forward(7)
    assert await home.consent.start_over(ANA) is False
    await home.consent.forgetting.finished()
    assert len(home.notes_of(ANA)) == 3 and "I am still here" in home.chat(ANA)
    record = agreement_of(ANA)
    assert record is not None and record.expires_at == home.clock.now() + timedelta(days=14)


@pytest.mark.asyncio
async def test_the_message_that_brings_them_back_does_not_count_as_having_been_here(home: Home) -> None:
    await home.talk(ANA)
    home.clock.forward(15)
    home.message(ANA, "I am back")
    assert await home.consent.start_over(ANA) is True
    await home.consent.forgetting.finished()
    assert home.notes_of(ANA) == [] and home.chat(ANA) == ["I am back", "about I am back"]


@pytest.mark.asyncio
async def test_the_keyboard_loses_nothing_by_coming_back(home: Home) -> None:
    await home.talk("local_user")
    home.clock.forward(20)
    await home.consent.they_wrote("local_user")
    await home.consent.forgetting.finished()
    assert len(home.notes_of("local_user")) == 3


@pytest.mark.asyncio
async def test_who_may_be_the_owner_loses_nothing_by_coming_back(home: Home, owner_is) -> None:
    await home.talk(ANA)
    owner_is[ANA] = None
    home.clock.forward(20)
    await home.consent.they_wrote(ANA)
    await home.consent.forgetting.finished()
    record = agreement_of(ANA)
    assert len(home.notes_of(ANA)) == 3 and len(home.chat(ANA)) == 2
    assert record is not None and record.expires_at == home.clock.now() + timedelta(days=14)


@pytest.mark.asyncio
async def test_a_partner_stays_one_although_memory_says_their_time_is_over(home: Home) -> None:
    """Another writer made the record a partnership; what this service holds in memory is old."""
    await home.talk(ANA)
    home.note(f"consent/{ANA}", NodeType.CONSENT, stream="partnered", expires_at=None)
    home.clock.forward(20)
    await home.consent.they_wrote(ANA)
    await home.consent.forgetting.finished()
    record = agreement_of(ANA)
    assert record is not None and record.stream == ConsentStream.PARTNERED and len(home.notes_of(ANA)) == 3


@pytest.mark.asyncio
async def test_an_old_withdrawal_does_not_count_against_a_new_agreement(home: Home) -> None:
    """Somebody withdrew, came back and wrote within the term: the look at their last messages is for them as well."""
    await home.talk(ANA)
    await home.consent.revoke_consent(ANA)
    await home.consent.forgetting.finished()
    home.clock.forward(1)
    await home.talk(ANA)
    home.clock.forward(10)
    home.message(ANA, "I am here")
    home.clock.forward(5)
    assert await home.consent.cleanup_expired() == 0 and len(home.notes_of(ANA)) == 3
    home.clock.forward(9.1)
    assert await home.consent.cleanup_expired() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["_delete_tasks", "_delete_notes", "_delete_archived_thoughts", "_finish"])
@pytest.mark.parametrize("store, owed", [("store_that_cannot", 1), ("store_that_deletes", 0)])
async def test_a_stop_in_the_middle_is_finished_at_the_next_start(
    home: Home, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, before: str, store: str, owed: int
) -> None:
    request.getfixturevalue(store)
    await home.talk(ANA)
    archived = home.archived("a", ANA)
    home.clock.forward(15)

    def stopped(*_: object) -> None:
        raise forgetting_module._Stopped

    with monkeypatch.context() as patched:
        patched.setattr(home.consent.forgetting, before, stopped)
        assert await home.consent.cleanup_expired() == 0
    record = agreement_of(ANA)
    assert record is not None and record.broken_off()
    await home.consent.stop()

    home.clock.forward(1)
    again = home.service()
    await again.start()
    assert await again.cleanup_expired() == 1 and home.notes_of(ANA) == [] and not archived.exists()
    record = agreement_of(ANA)
    assert record is not None and record.forgotten()
    assert len(_written_down()) == owed, "doing it twice writes down once which rows are owed"
    await again.stop()


@pytest.mark.asyncio
async def test_everybody_has_a_moment_of_their_own(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ana came back while the agent was stopped in the middle; what she wrote since is not older than Ben's end."""
    await home.talk(ANA)
    await home.talk(BEN)
    home.clock.forward(15)
    with monkeypatch.context() as patched:
        patched.setattr(home.consent.forgetting, "_forget_one", AsyncMock())  # stopped before anything was deleted
        await home.consent.they_wrote(ANA)
    new = home.message(ANA, "hello again")
    home.note(f"note-new-{ANA[-6:]}", content="new", tags=[f"from:{ANA}"])
    home.clock.forward(0.1)
    assert await home.consent.cleanup_expired() == 2
    assert get_task_by_id(new) is not None and get_graph_node(f"note-new-{ANA[-6:]}", GraphScope.LOCAL) is not None
    assert get_task_by_id("task-1") is None and home.notes_of(ANA) == [] and home.notes_of(BEN) == []
    assert home.chat(ANA) == ["hello again", "about hello again"]


@pytest.mark.asyncio
async def test_a_broken_letter_in_the_archive_stops_nothing(home: Home) -> None:
    """A line that a power failure cut off in the middle of a letter. What is not Ana's stays as it is, byte by byte."""
    await home.talk(ANA)
    cut_off = b'{"thought_id": "x", "content": "caf\xc3'
    alone, among = home.archive / "archive_thoughts_a.jsonl", home.archived("b", ANA, BEN)
    alone.write_bytes(cut_off)
    bens = among.read_bytes().splitlines(keepends=True)[1].replace(b"\n", b"\r\n")
    among.write_bytes(among.read_bytes().splitlines(keepends=True)[0] + bens + cut_off)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    assert alone.read_bytes() == cut_off and among.read_bytes() == bens + cut_off


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["reading", "replacing"])
@pytest.mark.parametrize("store_can_delete_rows", [False, True])
async def test_an_archive_file_in_use_does_not_stop_the_rest(
    home: Home, monkeypatch, request, fails: str, store_can_delete_rows: bool
) -> None:
    """On Windows somebody else can hold it open. Everything else goes, and the file is tried again an hour later."""
    request.getfixturevalue("store_that_deletes" if store_can_delete_rows else "store_that_cannot")
    await home.talk(ANA)
    in_use, other, foreign = home.archived("a", ANA, BEN), home.archived("b", ANA), home.archived("c", BEN)
    with open(in_use, "a", encoding="utf-8") as file:  # an old thought says whose it is only by its task
        thought = {"thought_id": "t", "source_task_id": "task-1", "channel_id": "discord_1", "content": "no sender"}
        file.write(json.dumps({**thought, "created_at": home.clock.now().isoformat()}) + "\n")
    emptied: List[int] = []
    monkeypatch.setattr(forgetting_module, "empty_the_side_log", lambda *_: emptied.append(1))
    home.clock.forward(15)
    with monkeypatch.context() as broken:
        real_open, real_replace = open, os.replace

        def is_open_elsewhere(path: object, *more: object, **named: object) -> object:
            if fails == "reading" and str(path) == str(in_use):
                raise PermissionError("in use")
            return real_open(path, *more, **named)  # type: ignore[call-overload]

        def is_replaced(beside: object, path: object) -> None:
            if fails == "replacing" and str(path) == str(in_use):
                raise PermissionError("in use")
            real_replace(beside, path)  # type: ignore[arg-type]

        broken.setattr(forgetting_module, "open", is_open_elsewhere, raising=False)
        broken.setattr(forgetting_module.os, "replace", is_replaced)
        assert await home.consent.cleanup_expired() == 0
        record = agreement_of(ANA)
        assert record is not None and record.broken_off() and ANA.encode() in in_use.read_bytes()
        assert home.notes_of(ANA) == [] and get_task_by_id("task-1") is None and not other.exists()
        assert foreign.exists() and [path.name for path in home.archive.glob("*.tmp")] == []
        assert await home.consent.cleanup_expired() == 0 and emptied == [1], "nothing more was deleted"
    assert await home.consent.cleanup_expired() == 1
    assert ANA.encode() not in in_use.read_bytes() and BEN.encode() in in_use.read_bytes()
    assert b"no sender" not in in_use.read_bytes(), "its task was gone, but written down"
    assert bool(_written_down()) is not store_can_delete_rows


@pytest.mark.asyncio
async def test_a_note_that_cannot_be_deleted_is_tried_again(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    await home.talk(ANA)
    home.clock.forward(15)
    real = forgetting_module.delete_graph_node
    with monkeypatch.context() as patched:
        patched.setattr(
            forgetting_module, "delete_graph_node", lambda i, s: 0 if i.startswith("note-from") else real(i, s)
        )
        assert await home.consent.cleanup_expired() == 0
    record = agreement_of(ANA)
    assert record is not None and record.broken_off()
    assert await home.consent.cleanup_expired() == 1 and home.notes_of(ANA) == []


# ---------------------------------------------------------------------------
# A question that waits for a Wise Authority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_question_that_waits_stays_until_it_is_answered(home: Home) -> None:
    await home.talk(ANA)
    question = home.message(ANA, "is this allowed", status=TaskStatus.DEFERRED)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1 and home.notes_of(ANA) == []
    assert get_task_by_id(question) is not None and len(get_thoughts_by_task_id(question)) == 1

    home.clock.forward(3)
    assert await home.consent.cleanup_expired() == 0 and get_task_by_id(question) is not None

    update_task_status(question, TaskStatus.COMPLETED, "default")
    answer = home.message(ANA, "guidance", origin=TaskOrigin.ENGINE_GUIDANCE, parent=question)
    home.clock.forward(0.1)
    await home.consent.cleanup_expired()
    assert get_task_by_id(question) is None and get_task_by_id(answer) is None
    assert home.chat(ANA) == ["guidance", "about guidance"], "the answer is there to be read"

    home.clock.forward(14.1)
    assert await home.consent.cleanup_expired() == 1 and home.chat(ANA) == []


@pytest.mark.asyncio
async def test_who_came_back_keeps_the_answer_and_no_hour_adds_a_record(home: Home) -> None:
    await home.talk(ANA)
    question = home.message(ANA, "is this allowed", status=TaskStatus.DEFERRED)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    await home.talk(ANA)
    update_task_status(question, TaskStatus.COMPLETED, "default")
    answer = home.message(ANA, "guidance", origin=TaskOrigin.ENGINE_GUIDANCE, parent=question)
    home.clock.forward(0.1)
    await home.consent.cleanup_expired()
    written, record = _written_down(), agreement_of(ANA)
    assert get_task_by_id(answer) is not None and "guidance" in home.chat(ANA)
    assert record is not None and record.waiting_tasks == []
    for _ in range(3):
        await home.consent.cleanup_expired()
    assert _written_down() == written

    home.clock.forward(14.1)
    assert await home.consent.cleanup_expired() == 1
    assert get_task_by_id(answer) is None and get_task_by_id(question) is None and home.chat(ANA) == []


# ---------------------------------------------------------------------------
# Two processes of one agent, with one store between them
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["runs out", "withdraws"])
async def test_each_process_forgets_what_it_has_itself(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """The notes and the tasks are in the store. The archive, the keys and the filter are each process's own."""
    await home.talk(ANA)
    (tmp_path / "second").mkdir()
    second = Home(home.clock, tmp_path / "second")
    first_archive, second_archive = home.archived("a", ANA), second.archived("a", ANA)
    home.clock.forward(15 if ends == "runs out" else 1)
    if ends == "runs out":
        assert await home.consent.cleanup_expired() == 1
    else:
        await home.consent.revoke_consent(ANA, "forget me")
        await home.consent.forgetting.finished()
    assert not first_archive.exists() and second_archive.exists()

    home.clock.forward(0.01)
    await home.talk(ANA)  # back again before the second process has looked
    monkeypatch.setenv("AGENT_OCCURRENCE_ID", "second")
    assert len(home.chat(ANA)) == 2, "the old chat is shown by neither of them"
    assert await second.consent.cleanup_expired() == 1
    assert not second_archive.exists() and ANA not in second.filter.profiles
    assert len(home.notes_of(ANA)) == 3 and len(home.chat(ANA)) == 2, "what is new stays"
    assert await second.consent.cleanup_expired() == 0
    monkeypatch.delenv("AGENT_OCCURRENCE_ID")
    assert await home.consent.cleanup_expired() == 0


# ---------------------------------------------------------------------------
# What is theirs
# ---------------------------------------------------------------------------


def _node(node_id: str, kind: NodeType = NodeType.CONCEPT, **says: object) -> GraphNode:
    return GraphNode(id=node_id, type=kind, scope=GraphScope.LOCAL, attributes=says)


@pytest.mark.parametrize(
    "node, theirs, unsure",
    [
        (_node(f"user/{ANA}", NodeType.USER), ANA, False),
        (_node(f"channel/api_{ANA}", NodeType.CHANNEL), ANA, False),
        (_node(f"memory/{ANA}/horses"), ANA, False),
        (_node("n", tags=[f"from:{ANA}"]), ANA, False),
        (_node("n", tags=[f"room:api_{ANA}"]), ANA, False),
        (_node("n", tags=[f"room:api_{ANA}", f"from:{BEN}"]), None, False),  # Ben wrote in Ana's channel
        (_node("n", tags=[f"room:api_{ANA}", f"from:{ANA}", f"from:{BEN}"]), None, True),
        (_node("n", tags=[f"from:{ANA}", f"from:{GONE}"]), ANA, False),  # nobody else's any more
        (_node(f"memory/{ANA}/horses", tags=[f"from:{BEN}"]), None, True),
        (_node(f"user/{ANA}", NodeType.USER, tags=[f"from:{BEN}"]), ANA, False),
        # Ben's own nodes stay his, whatever Ana said about him, and whoever is named in them.
        (_node(f"user/{BEN}", NodeType.USER, likes="tea", tags=[f"from:{ANA}"]), None, True),
        (_node(f"user/{BEN}", NodeType.USER, likes="tea", tags=[f"room:api_{ANA}"]), None, True),
        (_node(f"preferences/{BEN}", friend=ANA), None, True),
        (_node(f"user_{BEN}", friend=ANA), None, True),
        (_node(f"channel/api_{BEN}", friend=ANA), None, True),
        (_node("user/bob", NodeType.USER, friend=ANA), None, True),
        (_node("user/Maria", NodeType.USER, likes="tea", tags=[f"from:{ANA}"]), ANA, False),  # only told about
        (_node("channel/discord_1", NodeType.CHANNEL, rules="no links", tags=[f"from:{ANA}"]), None, True),
        (_node("n", tags=[f"from:{ANA}", "from:unknown"]), None, True),  # something was there before
        (_node(f"memory/{ANA}/{BEN}"), None, True),
        (_node("n", about=ANA, met_at={"the_house_of": f"user/{BEN}"}), None, True),
        (_node("n", about=ANA), ANA, False),
        (_node("n", about=f"user/{ANA}", said={"by": "somebody", "where": f"api_{ANA}"}), ANA, False),
        (_node("n", about=ANA, tags=[f"from:{BEN}"]), None, True),  # Ben told it something about Ana
        (_node("n", people=[ANA, BEN]), None, True),
        (_node("n", people=[ANA, "somebody the agent has no agreement with"]), None, True),
        (_node("n", people=[ANA]), ANA, False),
        (_node("n", about=ANA, seen_with=[ANA, BEN]), None, True),
        (_node("channel/discord_1", NodeType.CHANNEL, opened=ANA), None, True),
        (_node("n", approved_by=ANA, wa_id=ANA, created_by=ANA), None, False),
        (_node("n", content=f"a text that names {ANA}"), None, False),
        (_node("n", about=BEN), None, False),
    ],
)
def test_what_belongs_to_somebody(node: GraphNode, theirs: Optional[str], unsure: bool) -> None:
    assert _Theirs([ANA], others=[BEN, "bob"], gone=[GONE]).of_note(node) == (theirs, unsure)


def test_what_a_wise_authority_approved_as_the_agents_own_stays() -> None:
    """Whoever asked for it or signed it. Only a node with their name would go."""
    theirs = _Theirs([ANA])
    amendment = _node("agent/identity/amendment/1", signer=ANA, tags=[f"from:{ANA}"])
    amendment.scope = GraphScope.IDENTITY
    assert theirs.of_note(amendment) == (None, True)


def test_a_short_id_does_not_reach_into_the_notes_of_others() -> None:
    theirs = _Theirs(["admin", "7"])
    for node in (_node("n", role="admin"), _node("pattern/7", count="7"), _node("n", people=["admin"])):
        assert theirs.of_note(node) == (None, False)
    assert theirs.of_note(_node("user/admin", NodeType.USER)) == ("admin", False)
    assert theirs.of_note(_node("n", tags=["from:7"])) == ("7", False)


# ---------------------------------------------------------------------------
# The rows of the old chat
# ---------------------------------------------------------------------------


def _stored_rows() -> Dict[str, str]:
    """Every row in the store by id, with what it is about."""
    found = {}
    for page in rows._correlation_pages({}):
        for row in page:
            found[row["correlation_id"]] = json.dumps(row.get("request_data"))
    return found


class _StoreThatDeletes:
    """The calls of ciris-persist 63.7.0 as it describes them, over a list of what is gone."""

    def __init__(self) -> None:
        self.gone: List[str] = []
        self.calls = 0

    def correlation_delete_many(self, ids: List[str]) -> int:
        if any(not i for i in ids):
            raise ValueError("an id is empty")
        self.calls += 1
        new = [i for i in ids if i in _stored_rows() and i not in self.gone]
        self.gone += new
        return len(new)


@pytest.fixture
def store_that_cannot(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store before ciris-persist 63.7.0: it has no way to delete a chat row, so these stay owed."""

    class Engine:
        def __getattr__(self, name: str) -> object:
            if name == "correlation_delete_many":
                raise AttributeError(name)
            return getattr(real, name)

    real = get_persist_engine()
    monkeypatch.setattr(rows, "_get_engine", lambda: Engine())


@pytest.fixture
def store_that_deletes(monkeypatch: pytest.MonkeyPatch) -> _StoreThatDeletes:
    store = _StoreThatDeletes()

    class Engine:
        def __getattr__(self, name: str) -> object:
            return store.correlation_delete_many if name == "correlation_delete_many" else getattr(real, name)

    real = get_persist_engine()
    monkeypatch.setattr(rows, "_get_engine", lambda: Engine())
    return store


@pytest.mark.asyncio
async def test_a_store_that_can_deletes_their_rows_and_no_others(home: Home, store_that_deletes) -> None:
    await home.talk(ANA)
    home.message(ANA, "in a room", channel="discord_1")
    bens = home.message(BEN, "in a room", channel="discord_1")
    home.clock.forward(15)
    home.message(BEN, "later")
    assert await home.consent.cleanup_expired() == 1
    left = {i: about for i, about in _stored_rows().items() if i not in store_that_deletes.gone}
    assert not [about for about in left.values() if ANA in about or '"task-1"' in about or '"task-2"' in about]
    assert len([about for about in left.values() if BEN in about or f'"{bens}"' in about]) >= 3
    record = agreement_of(ANA)
    assert record is not None and not record.chat_rows_owed


@pytest.mark.asyncio
async def test_their_own_channel_goes_whoever_wrote_there(home: Home, store_that_deletes) -> None:
    await home.talk(ANA)
    home.row("observe", f"api_{ANA}", {"content": "an answer", "author_id": BEN, "author_name": "x"})
    assert "an answer" in home.chat(ANA)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1 and home.chat(ANA) == []
    listed = [channel.channel_id for channel in rows.get_active_channels_by_adapter("api", 30, home.clock)]
    assert f"api_{ANA}" not in listed
    left = [about for i, about in _stored_rows().items() if i not in store_that_deletes.gone]
    assert not [about for about in left if "an answer" in about]


@pytest.mark.asyncio
async def test_the_installed_store_deletes_their_rows(home: Home) -> None:
    """Not a double: the library itself, from ciris-persist 63.7.0 on."""
    if not rows.can_delete_correlations():
        pytest.skip("the installed ciris-server cannot delete chat rows")
    await home.talk(ANA)
    await home.talk(BEN)
    bens = [about for about in _stored_rows().values() if BEN in about]
    home.clock.forward(8)
    home.message(BEN, "still here")
    home.clock.forward(7)
    assert await home.consent.cleanup_expired() == 1
    left = list(_stored_rows().values())
    assert bens and [about for about in bens if about not in left] == [], "Ben's rows are all there"
    assert [about for about in left if ANA in about] == [] and _written_down() == []
    record = agreement_of(ANA)
    assert record is not None and record.forgotten() and not record.chat_rows_owed


@pytest.mark.asyncio
async def test_what_is_owed_is_paid_when_the_store_can(
    home: Home, store_that_cannot: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await home.talk(ANA)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    record = agreement_of(ANA)
    assert record is not None and record.chat_rows_owed
    await home.talk(BEN)
    before = _stored_rows()

    store = _StoreThatDeletes()
    real = get_persist_engine()

    class Engine:
        def __getattr__(self, name: str) -> object:
            return store.correlation_delete_many if name == "correlation_delete_many" else getattr(real, name)

    monkeypatch.setattr(rows, "_get_engine", lambda: Engine())
    await home.consent.cleanup_expired()
    assert {before[i] for i in store.gone} == {
        about for about in before.values() if ANA in about or '"task-1"' in about
    }
    record = agreement_of(ANA)
    assert record is not None and not record.chat_rows_owed
    assert not [n.id for n in get_nodes_by_type("consent", GraphScope.LOCAL) if n.id.startswith("consent_owed/")]
    calls = store.calls
    await home.consent.cleanup_expired()
    assert store.calls == calls


# ---------------------------------------------------------------------------
# On the disk
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_their_words_are_in_no_file_of_the_store(home: Home, test_db: str) -> None:
    """The side log is read as bytes: a deleted text stands there until the log is emptied. (Chat rows are owed.)"""
    await home.consent.they_wrote(ANA)
    home.note(f"user/{ANA}", NodeType.USER, learned=WORDS)
    home.note("n", content=WORDS, tags=[f"from:{ANA}"])
    files = [Path(test_db), Path(f"{test_db}-wal")]
    assert sum(f.read_bytes().count(WORDS.encode()) for f in files if f.exists()) > 0
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    assert sum(f.read_bytes().count(WORDS.encode()) for f in files if f.exists()) == 0


@pytest.mark.asyncio
async def test_the_side_log_is_emptied_only_after_something_was_deleted(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    emptied: List[int] = []
    monkeypatch.setattr(forgetting_module, "empty_the_side_log", lambda *_: emptied.append(1))
    await home.talk(ANA)
    question = home.message(ANA, "is this allowed", status=TaskStatus.DEFERRED)
    await home.consent.cleanup_expired()
    assert emptied == []
    home.clock.forward(1)
    await home.talk(BEN)
    home.clock.forward(13.5)
    await home.consent.cleanup_expired()
    await home.consent.cleanup_expired()
    assert emptied == [1]
    update_task_status(question, TaskStatus.COMPLETED, "default")
    home.clock.forward(1)
    await home.consent.cleanup_expired()
    assert emptied == [1, 1] and get_task_by_id(question) is None and home.notes_of(BEN) == [], "once for one sweep"


@pytest.mark.asyncio
async def test_the_side_log_is_left_when_there_was_nothing_of_theirs(
    home: Home, store_that_cannot, monkeypatch
) -> None:
    """Emptying it writes the whole database anew. A question that has to wait is no reason for that."""
    emptied: List[int] = []
    monkeypatch.setattr(forgetting_module, "empty_the_side_log", lambda *_: emptied.append(1))
    await home.consent.they_wrote("wa-2026-12-27-CCCCCC")
    home.message("wa-2026-12-27-CCCCCC", "is this allowed", status=TaskStatus.DEFERRED)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1 and emptied == []


@pytest.mark.asyncio
async def test_a_stop_before_the_side_log_was_emptied_is_made_good(home: Home, monkeypatch) -> None:
    """Nothing is left to delete then, but the texts still stand in the log."""
    await home.talk(ANA)
    home.clock.forward(15)
    emptied: List[int] = []

    def stopped(asked_for: bool) -> None:
        raise forgetting_module._Stopped

    monkeypatch.setattr(forgetting_module, "empty_the_side_log", stopped)
    assert await home.consent.cleanup_expired() == 0 and home.notes_of(ANA) == []
    monkeypatch.setattr(forgetting_module, "empty_the_side_log", lambda *_: emptied.append(1))
    assert await home.consent.cleanup_expired() == 1 and emptied == [1]


@pytest.mark.asyncio
async def test_an_error_before_the_side_log_was_emptied_is_made_good(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    emptied: List[int] = []
    monkeypatch.setattr(forgetting_module, "empty_the_side_log", lambda *_: emptied.append(1))
    await home.talk(BEN)
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1 and emptied == [1]
    await home.talk(ANA)
    home.message(ANA, "my key is {SECRET:11111111-2222-3333-4444-555555555555:a key}")
    home.clock.forward(15)
    with monkeypatch.context() as broken:
        broken.setattr(home.secrets, "forget_secrets_of", AsyncMock(side_effect=RuntimeError("the keys")))
        assert await home.consent.cleanup_expired() == 0 and home.notes_of(ANA) == [] and emptied == [1]
    assert await home.consent.cleanup_expired() == 1 and emptied == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["runs out", "withdraws"])
async def test_a_large_store_is_written_anew_only_for_somebody_who_asked(
    home: Home, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ends: str
) -> None:
    """Somebody runs out nearly every hour where many people come and go, and 5 GB take up to a minute."""
    emptied: List[bool] = []
    real = get_persist_engine()

    class Engine:
        def maintain(self, truncate: bool = False) -> str:
            emptied.append(truncate)
            return '{"vacuum": {"wal_truncation": "truncated"}}'

        def __getattr__(self, name: str) -> object:
            return getattr(real, name)

    monkeypatch.setattr(graph_module, "_engine", Engine())
    for size, is_emptied in (
        (forgetting_module._SMALL_STORE - 1, True),
        (forgetting_module._SMALL_STORE, ends == "withdraws"),
    ):
        monkeypatch.setattr(forgetting_module, "_store_size", lambda size=size: size)
        emptied.clear()
        await home.talk(ANA)
        home.clock.forward(15 if ends == "runs out" else 0.1)
        if ends == "withdraws":
            await home.consent.revoke_consent(ANA, "forget me")
            await home.consent.forgetting.finished()
        else:
            assert await home.consent.cleanup_expired() == 1
        assert emptied == ([True] if is_emptied else []) and home.notes_of(ANA) == []
        home.clock.forward(0.1)


def test_the_size_is_that_of_the_database_file(test_db: str) -> None:
    assert forgetting_module._store_size() == Path(test_db).stat().st_size > 0


def test_postgres_is_left_to_its_own_vacuum(test_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.persistence.models import graph

    asked: List[object] = []
    monkeypatch.setattr(graph, "_engine", type("E", (), {"maintain": lambda self, force: asked.append(force)})())
    monkeypatch.setattr(graph, "_engine_dsn", "postgresql://u:p@h/db")
    forgetting_module.empty_the_side_log(True)
    assert asked == []
    monkeypatch.setattr(graph, "_engine_dsn", "sqlite:///x.db")
    forgetting_module.empty_the_side_log(True)
    assert asked == [True]


@pytest.mark.asyncio
async def test_a_key_they_wrote_goes_with_them(home: Home) -> None:
    await home.consent.they_wrote(ANA)
    key = "874fcecd-a715-4401-9a16-59afc7f77bac"
    home.message(ANA, "my key is {SECRET:%s:API key}" % key)
    home.message(BEN, "mine is {SECRET:11111111-a715-4401-9a16-59afc7f77bac:API key}")
    home.clock.forward(15)
    await home.consent.cleanup_expired()
    assert home.secrets.asked == {key}


@pytest.mark.asyncio
async def test_many_people_at_once(home: Home) -> None:
    people = [f"wa-2026-12-27-{n:06d}" for n in range(12)]
    for person in people:
        await home.talk(person)
    home.clock.forward(15)
    await home.talk(BEN)
    assert await home.consent.cleanup_expired() == 12
    assert not [p for p in people if home.notes_of(p) or home.chat(p)] and len(home.notes_of(BEN)) == 3
    await asyncio.sleep(0)
