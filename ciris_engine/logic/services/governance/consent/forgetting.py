"""Somebody whose agreement has ended is forgotten.

The one place that knows what the agent keeps of a person, and the only one that deletes it. Two ways lead here: a
temporary agreement that ran out, 14 days after the last message of its person, and a withdrawal.

Everything of theirs from before one fixed moment goes. That moment, ``forget_before``, is written into their agreement
before anything is deleted, and ``forgotten_at`` when all of it is gone, so an agent that is stopped in between goes on
with it at its next start. The end stands beside the agreement and not in it (``persistence/models/agreements.py``): an
agent can run in several processes, each with an archive, keys and a filter of its own, and each forgets what it has.
What they write after that moment is not touched: somebody who comes back starts from nothing.

WHAT GOES: the node with their name, their settings, the notes made from what they said, their tasks with the thoughts
about them, archived thoughts, their entry in the filter, keys they wrote into a message.

WHAT STAYS: the agreements and their history, the audit trail, moderation, tickets, traces, the account they sign in
with, what they planned for later, and their own messages in rooms. A question of theirs that waits for a Wise Authority
stays with its task until it is answered (DEFER is never blocked) and goes afterwards. Where it is not certain that
something is theirs, it stays: a note that names several people, one made from what somebody else said, and the node of a
room or of somebody else who is here, whatever they said about it.

WHO CANNOT RUN OUT OF TIME: a name that is no one person's (``NO_ONE_PERSON``), the agent itself, and somebody the agent
was only told about. It can write ``user/Maria`` in its notes. She never wrote to it, and the note is of whoever told it.

IN SEVERAL PLACES (CIRISAgent#840): what the agent forgets of somebody in one place it forgets in all of them. So only
the place where they wrote last decides that their 14 days are over. One that was off for a month has not heard that
they went on writing elsewhere, and would delete them everywhere at its first sweep. The others hear its word and then
forget what is their own: tasks, thoughts, archive, keys, chat. A withdrawal counts at once wherever it is heard.

THE OLD CHAT is shown to nobody from ``forget_before`` on, neither to them nor to the model. Its rows are deleted with a
store that has a call for it; until then the record says that they are owed, and which tasks they belong to.
"""

import asyncio
import json
import logging
import os
import shutil
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from ciris_engine.logic.context.room_audience import node_people, node_room
from ciris_engine.logic.persistence.models import correlations
from ciris_engine.logic.persistence.models.agreements import (
    agreement_of,
    all_agreements,
    begin_agreement,
    note_on_agreement,
    note_on_forgetting,
    renewed,
    this_place,
)
from ciris_engine.logic.persistence.models.graph import (
    add_graph_node,
    delete_graph_node,
    get_graph_node,
    get_nodes_by_type,
    get_persist_engine,
    on_postgres,
    store_file,
    walk_nodes_with_age,
)
from ciris_engine.logic.persistence.models.tasks import delete_task, get_task_by_id_any_occurrence, walk_tasks
from ciris_engine.logic.secrets.in_chat import REFERENCE
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.consent.agreement import NO_ONE_PERSON, TEMPORARY_TERM, Agreement
from ciris_engine.schemas.consent.core import ConsentStream
from ciris_engine.schemas.runtime.enums import TaskOrigin, TaskStatus
from ciris_engine.schemas.runtime.models import Task
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.types import JSONDict, JSONValue

if TYPE_CHECKING:
    from ciris_engine.logic.secrets.service import SecretsService
    from ciris_engine.logic.services.governance.adaptive_filter import AdaptiveFilterService

logger = logging.getLogger(__name__)

#: Types whose nodes can hold something about a person. The others are measurements, settings, the agent's own identity,
#: and what stays: agreements, the audit trail, moderation.
KINDS_OF_NOTES: Tuple[NodeType, ...] = (
    NodeType.USER,
    NodeType.CHANNEL,
    NodeType.CONCEPT,
    NodeType.OBSERVATION,
    NodeType.SOCIAL,
    NodeType.BEHAVIORAL,
)

#: Who wrote, approved or granted something says nothing about whom it is about: ``..._by`` and these.
_ACTORS: FrozenSet[str] = frozenset({"wa_id", "linked_wa_id"})

#: The kinds of node the engine names after a person, as in ``user/<id>`` and ``preferences/<id>``.
_NAMED_AFTER: FrozenSet[str] = frozenset({"user", "preferences", "channel"})

#: An id shorter than this could be a word somewhere else, so on its own it proves nothing.
_TELLING_LENGTH = 8

#: Who makes a user node for the id of a message or an account. The other user nodes are the agent's own notes.
_MADE_FOR_AN_ID = frozenset({"UserEnrichment", "UserSettings"})

#: What the agreement of a name says that cannot run out of time.
_WITHOUT_AN_END = "Nobody who writes to the agent goes by this name"

#: Tasks that still run or wait. They stay, with what they need, until they are through.
_NOT_THROUGH = frozenset({TaskStatus.PENDING, TaskStatus.ACTIVE, TaskStatus.DEFERRED})

#: Tasks that a message made. The others are the engine's own, the answer to an old question among them.
_FROM_A_PERSON = (None, TaskOrigin.USER, TaskOrigin.WISE_AUTHORITY)

#: Which tasks somebody's owed chat rows and archived thoughts belong to, a few hundred to a node: it has a largest size.
_OWED_PREFIX = "consent_owed/"
_OWED_PER_NODE = 300

#: The second record that every new person used to get beside their agreement. Nothing read it.
_TWIN_PREFIX = "consent_user/"

#: Written at the first start with a version that forgets.
_BEGAN = "consent_forgetting_began"

#: Written once every agreement from before 3.1.5 says where its person wrote last.
_TOOK_OVER = "consent_forgetting_took_over"

#: The rows of an old chat are asked for again this often at most.
_ROWS_AGAIN = timedelta(days=1)

#: Emptying the side log writes the whole database anew, and every write waits meanwhile: under a second for 200 MB, up to
#: a minute for 5 GB. From this size on it is only done for somebody who asked to be forgotten.
_SMALL_STORE = 256 * 1024 * 1024


class _Stopped(Exception):
    """The agent is being stopped; the rest is done at its next start."""


class Forgotten(BaseModel):
    """What one run deleted. Counts, never names: this is what the log says."""

    people: int = Field(0, description="People of whom nothing is left that had to go")
    notes: int = Field(0, description="Nodes of the memory")
    tasks: int = Field(0, description="Tasks, each with its thoughts")
    archived: int = Field(0, description="Archived thoughts")
    profiles: int = Field(0, description="Entries in the filter")
    keys: int = Field(0, description="Keys they had written into a message")
    chat_rows: int = Field(0, description="Rows of the old chat")
    unsure: int = Field(0, description="Nodes that name them beside others, or come from somebody else: left")

    def anything(self) -> bool:
        return bool(self.notes or self.tasks or self.archived or self.profiles or self.keys or self.chat_rows)


class _Work(BaseModel):
    """One run over what the store and the archive hold of the people who are due."""

    done: Forgotten = Field(default_factory=Forgotten)
    keys: Set[str] = Field(default_factory=set, description="References of keys in their texts")
    waiting: Dict[str, List[str]] = Field(default_factory=dict, description="Tasks that had to stay, by person")
    failed: Set[str] = Field(default_factory=set, description="People of whom something could not be deleted")
    asked_for: bool = Field(False, description="One of them withdrew, and did not only run out of time")


class _BeenHere:
    """Tells somebody who came to the agent from a mere name in its notes: an id is somebody's when the filter knows it,
    when a node was made for it (a message or an account came with it), or when a task is theirs.

    Reads the tasks once, and only when asked about somebody whom neither of the others knows.
    """

    def __init__(self, filter_service: Optional["AdaptiveFilterService"]) -> None:
        self._filter = filter_service
        self._have_tasks: Optional[Set[str]] = None

    def __call__(self, person: str) -> bool:
        if self._filter is not None and self._filter.knows(person):
            return True
        node = get_graph_node(f"user/{person}", GraphScope.LOCAL)
        if node is not None and _plain(node).get("created_by") in _MADE_FOR_AN_ID:
            return True
        if self._have_tasks is None:
            contexts = (task.context for task in walk_tasks())
            self._have_tasks = {context.user_id for context in contexts if context is not None and context.user_id}
        return person in self._have_tasks


class _Theirs:
    """Tells what belongs to one of these people, and to whom."""

    def __init__(
        self,
        people: Iterable[str],
        others: Iterable[str] = (),
        gone: Iterable[str] = (),
        been_here: Optional[Callable[[str], bool]] = None,
    ) -> None:
        """
        Args:
            people: Who is being forgotten
            others: Everybody else the agent has an agreement with; what names them as well stays
            gone: Who has been forgotten already, so that a note of one of them and of these people is nobody else's
            been_here: Whether somebody else is more than a name in a note; without it that is so for all of ``others``
        """
        self.people = frozenset(people) - NO_ONE_PERSON
        self._gone = frozenset(gone)
        self._been_here = been_here or frozenset(others).__contains__
        self._names = {name: person for person in self.people for name in _names_of(person)}
        self._other_names = frozenset(name for person in others for name in _names_of(person))

    def in_channel(self, channel_id: Optional[str]) -> Optional[str]:
        """Whose own channel this is. The chat with the agent is named after its person."""
        person = channel_id[len("api_") :] if channel_id and channel_id.startswith("api_") else None
        return person if person in self.people else None

    def of_task(self, task: Task) -> Optional[str]:
        asked_by = task.context.user_id if task.context is not None else None
        if asked_by:
            return asked_by if asked_by in self.people else None
        return self.in_channel(task.channel_id)

    def of_note(self, node: GraphNode) -> Tuple[Optional[str], bool]:
        """Whose note this is, and whether it has to do with one of them without being theirs for certain."""
        after = _named_after(node.id)
        own = next((name for name in after if name in self.people), None)
        if own is not None:
            return own, False
        named, beside_others = self._named_in(node)
        said_by = node_people(node)
        theirs = [person for person in said_by if person in self.people]
        room = None if said_by else self.in_channel(node_room(node))
        if not (theirs or named or room):
            return None, False
        if node.scope == GraphScope.IDENTITY:  # a Wise Authority approved it as the agent's own
            return None, True
        if node.type == NodeType.CHANNEL or any(self._been_here(name) for name in after):
            return None, True  # what is known of a room or of somebody else, whatever was said about it
        if said_by:
            only_theirs = all(person in self.people or person in self._gone for person in said_by)
            return (theirs[0], False) if theirs and only_theirs else (None, True)
        if room is not None:
            return room, False
        return (next(iter(named)), False) if len(named) == 1 and not beside_others else (None, True)

    def _named_in(self, node: GraphNode) -> Tuple[Set[str], bool]:
        """Which of them the node names, by a part of its id or by a value that is their id and nothing else, and
        whether it names somebody beside them."""
        attributes = node.attributes
        plain = attributes.model_dump(mode="json") if isinstance(attributes, BaseModel) else attributes
        parts = node.id.split("/")
        named = {self._names[part] for part in parts if part in self._names}
        beside_others = any(part in self._other_names for part in parts)
        stack: List[Tuple[object, bool]] = [(plain, False)]
        while stack:
            value, shared = stack.pop()
            if isinstance(value, dict):
                stack.extend(
                    (v, shared)
                    for k, v in value.items()
                    if k != "tags" and k not in _ACTORS and not str(k).endswith("_by")
                )
            elif isinstance(value, list):
                stack.extend((v, shared or len(value) > 1) for v in value)
            elif isinstance(value, str) and value in self._names:
                named.add(self._names[value])
                beside_others = beside_others or shared
            elif isinstance(value, str) and value in self._other_names:
                beside_others = True
        return named, beside_others

    def of_archived_thought(self, thought: JSONDict, person_of_task: Dict[str, str]) -> Optional[str]:
        context = thought.get("context")
        sender = context.get("verified_sender") if isinstance(context, dict) else None
        sent_by = sender.get("user_id") if isinstance(sender, dict) else None
        if isinstance(sent_by, str) and sent_by:
            return sent_by if sent_by in self.people else None
        by_task = person_of_task.get(str(thought.get("source_task_id") or ""))
        return by_task or self.in_channel(str(thought.get("channel_id") or ""))


class Forgetting:
    """Deletes what the agent keeps of people whose agreement has ended. Part of the consent service."""

    def __init__(
        self,
        time_service: TimeServiceProtocol,
        *,
        is_kept: Callable[[str], Awaitable[bool]],
        drop_from_memory: Callable[[str], None],
        on_forgotten: Callable[[str, datetime], None],
        filter_service: Optional["AdaptiveFilterService"] = None,
        secrets_service: Optional["SecretsService"] = None,
        archive_dir: Optional[Path] = None,
    ) -> None:
        """
        Args:
            is_kept: Whether somebody whose agreement ran out is not to be forgotten all the same (the agent's owner,
                who was never asked)
            drop_from_memory: Forgets what the consent service itself holds of a person in memory
            on_forgotten: Hears whose forgetting has come to its end, and when
        """
        self._time_service = time_service
        self._is_kept = is_kept
        self._drop_from_memory = drop_from_memory
        #: In how many places the agent runs, as far as the node knows; 0: it has not said so yet.
        self.places: Callable[[], int] = lambda: 1
        self._on_forgotten = on_forgotten
        self._filter = filter_service
        self._secrets = secrets_service
        self._archive_dir = archive_dir
        self._begun = False
        self._took_over = False
        self._begin_lock = asyncio.Lock()
        self._one_at_a_time = asyncio.Lock()
        #: Something may have been deleted since the side log was last emptied. After a start nobody knows.
        self._in_side_log = True
        self._stop = threading.Event()
        self._running: Set["asyncio.Task[None]"] = set()

    # ------------------------------------------------------------------
    # From outside
    # ------------------------------------------------------------------

    async def begin(self) -> bool:
        """Once in the life of a home, at its first start with a version that forgets. False when the store refuses.

        Until then an agreement could run out while its person went on writing, because not every adapter renewed it,
        and deleting cannot be undone. So everybody's 14 days begin with this start. Who had withdrawn gets no more time.
        """
        if self._begun:
            return True
        async with self._begin_lock:
            if not self._begun:
                try:
                    await asyncio.to_thread(self._first_start)
                    self._begun = True
                except Exception as e:  # noqa: BLE001 - the next sweep asks again
                    logger.warning("Forgetting has not begun, nobody is forgotten yet: %s: %s", type(e).__name__, e)
        return self._begun

    async def sweep(self) -> Forgotten:
        """Forget everybody who is due, and go on with whatever was left over."""
        if not await self.begin():
            return Forgotten()
        async with self._one_at_a_time:
            await asyncio.to_thread(self._take_over)
            agreements = await asyncio.to_thread(all_agreements)
            due = await self._who_is_due(agreements)
            # Who was broken off may have been stopped after the last deletion and before the side log was emptied.
            broken_off = any(agreement.broken_off() for agreement in agreements)
            others = [agreement for agreement in agreements if agreement.person not in due]
            tasks = await asyncio.to_thread(self._after_their_questions, others)
            rows = await asyncio.to_thread(self._pay_what_is_owed, others)
            done = await self._forget(due, deleted_before=bool(tasks or rows or (broken_off and self._in_side_log)))
            if (tasks or rows) and not due:
                await self._clear_side_log(asked_for=False)
        done.tasks += tasks
        done.chat_rows += rows
        return done

    async def let_go(self, person: str, before: Optional[datetime] = None) -> None:
        """Forget one person now: at once for everybody who asks, in the background for the store.

        When this returns the moment is written, so their old chat is shown to nobody any more, and a stop from here on
        only delays the rest.
        """
        moment = before or self._time_service.now()
        await asyncio.to_thread(self._begun_with, person, moment)
        self._drop_from_memory(person)
        task = asyncio.create_task(self._forget_one(person, moment))
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def finished(self) -> None:
        """Wait for what ``let_go`` has begun."""
        while self._running:
            await asyncio.wait(set(self._running))

    def start(self) -> None:
        self._stop.clear()

    async def stop(self) -> None:
        """Stop between two deletions. What is left is done at the next start."""
        self._stop.set()
        if self._running:
            await asyncio.wait(set(self._running), timeout=10)

    # ------------------------------------------------------------------
    # Who
    # ------------------------------------------------------------------

    def _take_over(self) -> None:
        """Once: who has written until now wrote here last. Until 3.1.5 nobody wrote down where that was. An agent that
        runs in several places by then has it from the place where it ran alone."""
        if self._took_over or not self.places():
            return  # done, or it cannot be said yet: the next sweep asks again
        if self.places() == 1 and get_graph_node(_TOOK_OVER, GraphScope.LOCAL) is None:
            place = this_place(self._time_service)
            for agreement in all_agreements():
                if agreement.renewed_in is None:
                    self.note(agreement.person, {"renewed_in": place})
            self._mark(_TOOK_OVER)
        self._took_over = True

    def is_anothers(self, agreement: Agreement) -> bool:
        """Whether their time runs in another place the agent runs in: they wrote last there."""
        if self.places() == 1:
            return False  # there is none, or it was ended
        return agreement.renewed_in != this_place(self._time_service)

    def _mark(self, node_id: str) -> None:
        """Write down that something was done that is done once in the life of a home."""
        now = self._time_service.now()
        add_graph_node(
            GraphNode(
                id=node_id,
                type=NodeType.CONSENT,
                scope=GraphScope.LOCAL,
                attributes={"at": now.isoformat()},
                updated_by="consent_manager",
                updated_at=now,
            ),
            self._time_service,
        )

    def _first_start(self) -> None:
        if get_graph_node(_BEGAN, GraphScope.LOCAL) is not None:
            return
        now = self._time_service.now()
        until = now + TEMPORARY_TERM
        for agreement in all_agreements():
            if agreement.stream != ConsentStream.TEMPORARY or agreement.withdrawn():
                continue
            if agreement.expires_at is None or agreement.expires_at < until:
                self.note(agreement.person, renewed(until, self._time_service))
        for node in get_nodes_by_type(NodeType.CONSENT.value, GraphScope.LOCAL, limit=1_000_000):
            if node.id.startswith(_TWIN_PREFIX):
                person = node.id[len(_TWIN_PREFIX) :]
                begin_agreement(person, until, "Default TEMPORARY consent on user creation", self._time_service)
                delete_graph_node(node.id, GraphScope.LOCAL)
        self._mark(_BEGAN)
        logger.info("From now on people are forgotten %d days after their last message", TEMPORARY_TERM.days)

    async def _who_is_due(self, agreements: List[Agreement]) -> Dict[str, datetime]:
        """Everybody to be forgotten, each with the moment before which."""
        now = self._time_service.now()
        due: Dict[str, datetime] = {}
        ran_out: List[Agreement] = []
        for agreement in agreements:
            if agreement.broken_off() and agreement.forget_before is not None:
                due[agreement.person] = agreement.forget_before
            elif agreement.over(now) and not agreement.forgotten():
                if agreement.withdrawn():
                    due[agreement.person] = now
                else:
                    ran_out.append(agreement)
            elif agreement.over(now) and agreement.look_again_at is not None and agreement.look_again_at <= now:
                due[agreement.person] = now  # what the answer to their question left behind
        if ran_out:
            wrote = await asyncio.to_thread(self._last_messages, now - TEMPORARY_TERM, now)
            anothers = await asyncio.to_thread(lambda: {a.person for a in ran_out if self.is_anothers(a)}) - set(wrote)
            if anothers:
                logger.info(
                    "Left to the place where they wrote last: %d person(s) whose 14 days are over", len(anothers)
                )
                ran_out = [agreement for agreement in ran_out if agreement.person not in anothers]
            silent = {agreement.person for agreement in ran_out} - set(wrote)
            only_names = await asyncio.to_thread(self._only_names, silent)
            for agreement in ran_out:
                if agreement.person in wrote:
                    await self._renew(agreement.person, wrote[agreement.person])
                elif agreement.person in only_names:
                    await self.without_an_end(agreement.person)
                elif not await self._is_kept(agreement.person):
                    due[agreement.person] = now
        return due

    async def was_here(self, person: str, before: datetime) -> bool:
        """Whether they wrote within the term, although their agreement says that it ran out. Then it is renewed.

        ``before`` leaves out the message that brings them back.
        """
        last = await asyncio.to_thread(self._last_messages, before - TEMPORARY_TERM, before)
        if person in last:
            await self._renew(person, last[person])
        return person in last

    async def _renew(self, person: str, last_message: datetime) -> None:
        logger.warning("An agreement had run out although its person wrote within the term: renewed")
        until = last_message + TEMPORARY_TERM
        await asyncio.to_thread(lambda: self.note(person, renewed(until, self._time_service)))
        self._drop_from_memory(person)

    async def without_an_end(self, name: str) -> None:
        """This is nobody who can run out of time (see the module's text)."""
        await asyncio.to_thread(self._take_the_end_out, name)
        self._drop_from_memory(name)

    def _take_the_end_out(self, name: str) -> None:
        if begin_agreement(name, None, _WITHOUT_AN_END, self._time_service):
            return
        agreement = agreement_of(name)
        if agreement is not None and agreement.stream == ConsentStream.TEMPORARY and agreement.expires_at is not None:
            self.note(name, {"expires_at": None})

    def _only_names(self, people: Set[str]) -> Set[str]:
        """Which of these the agent was only told about."""
        been_here = _BeenHere(self._filter)
        return {person for person in people if not been_here(person)}

    @staticmethod
    def _last_messages(since: datetime, until: datetime) -> Dict[str, datetime]:
        """When each person last wrote between these two moments, from the tasks their messages made."""
        wrote: Dict[str, datetime] = {}
        for task in walk_tasks(created_after=since):
            context = task.context
            if context is None or not context.user_id or context.origin not in _FROM_A_PERSON:
                continue
            made = moment(task.created_at)
            if made is not None and since < made <= until:
                wrote.setdefault(context.user_id, made)  # newest first
        return wrote

    # ------------------------------------------------------------------
    # What
    # ------------------------------------------------------------------

    async def _forget_one(self, person: str, before: datetime) -> None:
        async with self._one_at_a_time:
            await self._forget({person: before})

    async def _forget(self, due: Dict[str, datetime], deleted_before: bool = False) -> Forgotten:
        """Delete what there is of these people. ``deleted_before``: the side log has to be emptied in any case."""
        if not due or self._stop.is_set():
            return Forgotten()
        try:
            for person, before in due.items():
                await asyncio.to_thread(self._begun_with, person, before)
            if self._filter is None or self._secrets is None or self._archive_dir is None:
                # A route makes a consent service of its own when it is asked before the agent's services are up. It does
                # not know every place, and what it left out would count as gone.
                logger.warning("It is written down who is to be forgotten; the agent's own consent service does it")
                return Forgotten()
            in_side_log, self._in_side_log = self._in_side_log, True  # also when this is broken off
            profiles = await self._filter.forget_people(due)
            work = await asyncio.to_thread(self._delete_what_is_stored, due)
            done = work.done
            done.profiles = profiles
            if work.keys:
                done.keys = await self._secrets.forget_secrets_of(due, work.keys)
            for person in due:
                self._drop_from_memory(person)
            if deleted_before or done.anything():
                await self._clear_side_log(work.asked_for)
            else:
                self._in_side_log = in_side_log
            now = self._time_service.now()
            await asyncio.to_thread(self._finish, due, work, now)
            for person in due:
                if person not in work.failed:
                    self._on_forgotten(person, now)
        except _Stopped:
            logger.info("Stopped while people were being forgotten; the rest is done at the next start")
            return Forgotten()
        except Exception as e:  # noqa: BLE001 - their records say that it was broken off, and the next sweep goes on
            logger.error("Forgetting was broken off and is taken up again: %s: %s", type(e).__name__, e)
            return Forgotten()
        done.people = len(due) - len(work.failed)
        logger.info(
            "Forgotten: %d person(s), with %d note(s), %d task(s), %d archived thought(s), %d filter profile(s), "
            "%d key(s), %d chat row(s). Left because they may be somebody else's: %d note(s). Not finished, and taken up "
            "again: %d person(s).",
            done.people,
            done.notes,
            done.tasks,
            done.archived,
            done.profiles,
            done.keys,
            done.chat_rows,
            done.unsure,
            len(work.failed),
        )
        return done

    def _go_on(self) -> None:
        if self._stop.is_set():
            raise _Stopped

    def _delete_what_is_stored(self, due: Dict[str, datetime]) -> _Work:
        """First what the next prompt would show of them. Their tasks last: they lead to the rest after a stop."""
        work = _Work()
        now = self._time_service.now()
        agreements = all_agreements()
        work.asked_for = any(agreement.withdrawn() for agreement in agreements if agreement.person in due)
        not_due = [agreement for agreement in agreements if agreement.person not in due]
        gone = {agreement.person for agreement in not_due if agreement.over(now) and agreement.forgotten()}
        others = {agreement.person for agreement in not_due} - gone
        theirs = _Theirs(due, others, gone, been_here=_BeenHere(self._filter))
        self._delete_notes(theirs, due, work)
        tasks = self._tasks_of(theirs, due)
        for _, task in tasks:
            work.keys.update(_references(task.description, task.updated_info_content))
        person_of_task = {**_owed_tasks(due)[0], **{task.task_id: person for person, task in tasks}}
        self._delete_archived_thoughts(theirs, due, person_of_task, work)
        settled: Set[str] = set()
        if correlations.can_delete_correlations():
            rows = correlations.correlations_of(due, person_of_task)
            self._go_on()
            work.done.chat_rows = correlations.delete_correlations([row for ids in rows.values() for row in ids])
            settled = set(due) - work.failed  # for the others the way from a task to its person is needed once more
        self._write_down_owed([(person, task) for person, task in tasks if person not in settled])
        self._delete_tasks(tasks, work)
        for node_id in _owed_tasks(settled)[1]:
            delete_graph_node(node_id, GraphScope.LOCAL)
        return work

    def _tasks_of(self, theirs: _Theirs, due: Dict[str, datetime]) -> List[Tuple[str, Task]]:
        """Their tasks from before their moment, newest first."""
        found: List[Tuple[str, Task]] = []
        for task in walk_tasks(created_before=max(due.values())):
            self._go_on()
            person = theirs.of_task(task)
            made = moment(task.created_at)
            if person is not None and made is not None and made < due[person]:
                found.append((person, task))
        return found

    def _delete_tasks(self, tasks: List[Tuple[str, Task]], work: _Work) -> None:
        for person, task in tasks:
            self._go_on()
            if task.status not in _NOT_THROUGH and delete_task(task.task_id):
                work.done.tasks += 1
            else:  # it waits or runs, or the answer to it does
                work.waiting.setdefault(person, []).append(task.task_id)

    def _delete_notes(self, theirs: _Theirs, due: Dict[str, datetime], work: _Work) -> None:
        for scope in GraphScope:
            for kind in KINDS_OF_NOTES:
                go: List[Tuple[str, GraphNode]] = []
                for node, stored in walk_nodes_with_age(scope, kind.value):
                    self._go_on()
                    person, unsure = theirs.of_note(node)
                    if person is not None and (stored is None or stored < due[person]):
                        go.append((person, node))
                    work.done.unsure += int(unsure)
                for person, node in go:
                    self._go_on()
                    if not self._delete_note(node, work):
                        work.failed.add(person)

    @staticmethod
    def _delete_note(node: GraphNode, work: _Work) -> bool:
        if not delete_graph_node(node.id, node.scope):
            return get_graph_node(node.id, node.scope) is None
        work.done.notes += 1
        references = _plain(node).get("secret_refs")
        if isinstance(references, list):
            work.keys.update(str(reference).lower() for reference in references if reference)
        return True

    def _delete_archived_thoughts(
        self, theirs: _Theirs, due: Dict[str, datetime], person_of_task: Dict[str, str], work: _Work
    ) -> None:
        """Take their lines out of the archive. Everything else in it stays as it is, byte by byte."""
        if self._archive_dir is None or not self._archive_dir.is_dir():
            return
        for path in sorted(self._archive_dir.glob("archive_thoughts_*.jsonl")):
            self._go_on()
            found: Set[str] = set(due)  # until it has been read, anybody's lines can be in it
            try:
                kept: List[str] = []
                in_it: List[str] = []
                with open(path, encoding="utf-8", errors="surrogateescape", newline="") as lines:
                    for line in lines:
                        thought = _json_object(line)
                        person = theirs.of_archived_thought(thought, person_of_task) if thought else None
                        made = moment(thought.get("created_at")) if thought and person else None
                        if person is not None and (made is None or made < due[person]):
                            in_it.append(person)
                            work.keys.update(_references(line))
                        else:
                            kept.append(line)
                found = set(in_it)
                if in_it:
                    _write_anew(path, kept)
                    work.done.archived += len(in_it)
            except OSError as e:  # on Windows somebody else can hold it open; the next hour tries it again
                logger.warning("A file of the archive could not be read or replaced: %s", type(e).__name__)
                work.failed.update(found)

    # ------------------------------------------------------------------
    # The old chat
    # ------------------------------------------------------------------

    def _write_down_owed(self, tasks: List[Tuple[str, Task]]) -> None:
        """These tasks go now, and with them the way from a row to its person. So it is written down first."""
        by_person: Dict[str, List[str]] = {}
        for person, task in tasks:
            by_person.setdefault(person, []).append(task.task_id)
        now = self._time_service.now()
        for person, task_ids in by_person.items():
            for i in range(0, len(task_ids), _OWED_PER_NODE):
                some = task_ids[i : i + _OWED_PER_NODE]
                # Named after what it holds, so that writing it down twice leaves one.
                name = uuid.uuid5(uuid.NAMESPACE_OID, "|".join(some))
                add_graph_node(
                    GraphNode(
                        id=f"{_OWED_PREFIX}{person}/{name}",
                        type=NodeType.CONSENT,
                        scope=GraphScope.LOCAL,
                        attributes={"person": person, "tasks": list(some)},
                        updated_by="consent_manager",
                        updated_at=now,
                    ),
                    self._time_service,
                )

    def _pay_what_is_owed(self, agreements: List[Agreement]) -> int:
        """Delete the chat rows of people who were forgotten while the store could not."""
        if not correlations.can_delete_correlations() or self._stop.is_set():
            return 0
        now = self._time_service.now()
        owed: Dict[str, datetime] = {}
        for agreement in agreements:
            tried = agreement.chat_rows_tried_at
            if agreement.chat_rows_owed and agreement.forget_before is not None:
                if tried is None or tried + _ROWS_AGAIN <= now:
                    owed[agreement.person] = agreement.forget_before
        if not owed:
            return 0
        for person in owed:
            self._write(person, {"chat_rows_tried_at": now.isoformat()})
        written_down, _ = _owed_tasks(owed)
        rows = correlations.correlations_of(owed, written_down)
        deleted = correlations.delete_correlations([row for ids in rows.values() for row in ids])
        # Where a question is still open, or its answer is there to be read, the way to its rows is needed once more.
        settled = [a.person for a in agreements if a.person in owed and not a.waiting_tasks and a.look_again_at is None]
        for node_id in _owed_tasks(settled)[1]:
            delete_graph_node(node_id, GraphScope.LOCAL)
        for person in owed:
            self._write(person, {"chat_rows_owed": False})
        logger.info("Deleted %d chat row(s) that were still owed to %d person(s)", deleted, len(owed))
        return deleted

    async def _clear_side_log(self, asked_for: bool) -> None:
        """What was deleted is out of the database at once, but its text stays in SQLite's log beside it for a while.

        Emptying that log writes the database anew, so it is only done after something was deleted, and for a large one
        only when somebody asked to be forgotten. An agent with a large database writes enough by itself to overwrite the
        log within the hour.
        """
        await asyncio.to_thread(empty_the_side_log, asked_for)
        self._in_side_log = False

    # ------------------------------------------------------------------
    # Afterwards
    # ------------------------------------------------------------------

    def _finish(self, due: Dict[str, datetime], work: _Work, now: datetime) -> None:
        can_delete_rows = correlations.can_delete_correlations()
        for person in due:
            if person in work.failed:
                continue  # its record goes on saying that this was broken off
            waiting = work.waiting.get(person, [])
            self._write(
                person,
                {
                    "forgotten_at": now.isoformat(),
                    "waiting_tasks": list(waiting),
                    "look_again_at": None,
                    "chat_rows_owed": not can_delete_rows,
                },
            )
            decay = get_graph_node(f"consent_decay/{person}", GraphScope.LOCAL)
            if decay is not None:
                decay.attributes = {"patterns_anonymized": True, "decay_complete_at": now.isoformat()}
                add_graph_node(decay, self._time_service)

    def _after_their_questions(self, agreements: List[Agreement]) -> int:
        """A task that had to stay goes once it is through, and later whatever the answer left behind."""
        now = self._time_service.now()
        deleted = 0
        for agreement in agreements:
            waiting = agreement.waiting_tasks
            if not waiting or self._stop.is_set() or all(_still_waits(task_id) for task_id in waiting):
                continue
            came_back = not agreement.over(now)
            before = agreement.forget_before if came_back and agreement.forget_before is not None else now
            work = _Work()
            tasks = self._tasks_of(_Theirs([agreement.person]), {agreement.person: before})
            self._write_down_owed(tasks)  # the answer is theirs to read, so no row of it goes now
            self._delete_tasks(tasks, work)
            deleted += work.done.tasks
            still = work.waiting.get(agreement.person, [])
            if came_back:
                # What hangs on the answer goes with it when their new agreement ends.
                still = [task_id for task_id in still if _still_waits(task_id)]
            again = None if still or came_back else (now + TEMPORARY_TERM).isoformat()
            self._write(agreement.person, {"waiting_tasks": list(still), "look_again_at": again})
        return deleted

    def note(self, person: str, says: JSONDict) -> None:
        """Write these values into the record of somebody's agreement."""
        note_on_agreement(person, says, self._time_service)

    def _write(self, person: str, says: JSONDict) -> None:
        """Write down how far it has come here."""
        note_on_forgetting(person, says, self._time_service)

    def _begun_with(self, person: str, before: datetime) -> None:
        """Nothing from before this moment is theirs any more. That holds for every process, and never goes back."""
        agreement = agreement_of(person)
        if agreement is None or agreement.forget_before is None or agreement.forget_before < before:
            self.note(person, {"forget_before": before.isoformat()})


def _named_after(node_id: str) -> List[str]:
    """Whom a node like ``user/<id>``, ``preferences/<id>``, ``channel/api_<id>`` or ``user_<id>`` can be named after."""
    kind, _, name = node_id.partition("/")
    if kind not in _NAMED_AFTER:
        name = node_id[len("user_") :] if node_id.startswith("user_") else ""
    return [who for who in (name, name[len("api_") :] if name.startswith("api_") else "") if who]


def _write_anew(path: Path, lines: List[str]) -> None:
    """Replace a file by these lines of it: they are written beside it first, then the new file takes its place."""
    if not lines:
        path.unlink()
        return
    beside = path.with_suffix(".tmp")
    try:
        with open(beside, "w", encoding="utf-8", errors="surrogateescape", newline="") as file:
            file.writelines(lines)
        shutil.copymode(path, beside)
        os.replace(beside, path)
    except OSError:
        beside.unlink(missing_ok=True)
        raise


def _names_of(person: str) -> List[str]:
    """What names this person where it stands alone."""
    return [f"user/{person}", f"api_{person}", *([person] if len(person) >= _TELLING_LENGTH else [])]


def _plain(node: GraphNode) -> JSONDict:
    return node.attributes if isinstance(node.attributes, dict) else node.attributes.model_dump(mode="json")


def _owed_tasks(people: Iterable[str]) -> Tuple[Dict[str, str], List[str]]:
    """Whose each task was that is written down for these people, and the nodes it is written in."""
    wanted = frozenset(people)
    person_of_task: Dict[str, str] = {}
    written_in: List[str] = []
    for node in get_nodes_by_type(NodeType.CONSENT.value, GraphScope.LOCAL, limit=1_000_000) if wanted else []:
        says = node.attributes if isinstance(node.attributes, dict) else {}
        person, tasks = says.get("person"), says.get("tasks")
        if node.id.startswith(_OWED_PREFIX) and isinstance(person, str) and person in wanted:
            written_in.append(node.id)
            person_of_task.update({str(task_id): person for task_id in tasks} if isinstance(tasks, list) else {})
    return person_of_task, written_in


def _still_waits(task_id: str) -> bool:
    task = get_task_by_id_any_occurrence(task_id)
    return task is not None and task.status in _NOT_THROUGH


def moment(value: object) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _json_object(line: str) -> Optional[JSONDict]:
    try:
        value: JSONValue = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _references(*texts: Optional[str]) -> Set[str]:
    """The references of keys in these texts."""
    return {match.group(1).lower() for text in texts if text for match in REFERENCE.finditer(text)}


def _store_size() -> int:
    file = store_file()
    return file.stat().st_size if file is not None and file.is_file() else 0


def empty_the_side_log(asked_for: bool) -> None:
    engine = get_persist_engine()
    if engine is None or on_postgres():
        return  # PostgreSQL takes deleted rows out by itself
    if not asked_for and _store_size() >= _SMALL_STORE:
        logger.info(
            "The side log is left to be overwritten by the next writes: the database is too large to write it anew"
        )
        return
    try:
        report = _json_object(str(engine.maintain(True))) or {}
    except Exception as e:  # noqa: BLE001 - what was deleted is deleted; ordinary writes take the rest out later
        logger.warning("The side log could not be emptied and is overwritten later: %s: %s", type(e).__name__, e)
        return
    vacuum = report.get("vacuum")
    outcome = vacuum.get("wal_truncation") if isinstance(vacuum, dict) else None
    if outcome != "truncated":
        logger.info("The side log was not emptied (%s) and is overwritten later", outcome)


__all__ = ["KINDS_OF_NOTES", "Forgetting", "Forgotten", "empty_the_side_log", "moment"]
