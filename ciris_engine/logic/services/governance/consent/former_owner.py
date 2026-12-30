"""When somebody else owns the agent, what this place kept beside its graph from before goes.

Another owner is handed none of what the agent kept (CC 6.1.5.3). ciris-server takes it out of the graph by itself
(CIRISAgent#840). Beside the graph stand the tasks with the thoughts about them, the rows of every chat, the archive, the
keys people wrote into messages, and the services' notes. The new owner would read all of that in the app, so it is
deleted here, from before the moment this place heard of them.

This deletes everybody's words at once, so a name that reads otherwise is not enough. The node has to say that something of
a former owner's went. It says so once, and this process can end before it has acted. So the owner is written down here,
and beside that the agent keeps one node for them: with another owner named and that node gone, it was so. Where it is
still there, one person goes by two names, and nothing is deleted.
"""

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, FrozenSet, Optional

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.logic.persistence.models import correlations
from ciris_engine.logic.persistence.models.agreements import THIS_PLACE
from ciris_engine.logic.persistence.models.graph import (
    add_graph_node,
    delete_graph_node,
    get_graph_node,
    walk_nodes_with_age,
)
from ciris_engine.logic.persistence.models.kept_nodes import is_kept
from ciris_engine.logic.persistence.models.tasks import delete_task, walk_tasks
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.runtime.enums import TaskOrigin, TaskStatus
from ciris_engine.schemas.runtime.models import Task
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

from .forgetting import KINDS_OF_NOTES, empty_the_side_log, moment

if TYPE_CHECKING:
    from ciris_engine.logic.secrets.service import SecretsService

logger = logging.getLogger(__name__)

#: This place's own note: who owns the agent, as far as it has heard.
_NOTE = "agent_records/owner"
#: Kept by the agent for its owner, in every place, and so gone from each when somebody else owns it.
_FOR_THEM = "agent/owned"

_RUNS: FrozenSet[TaskStatus] = frozenset({TaskStatus.PENDING, TaskStatus.ACTIVE})
_BY_A_PERSON = (None, TaskOrigin.USER, TaskOrigin.WISE_AUTHORITY)


class OwnerNoted(BaseModel):
    """What this place has written down of the agent's owner."""

    owner: Optional[str] = Field(None, description="Who owned it when this place heard of it last")
    deletes_before: Optional[datetime] = Field(
        None, description="Everything from before this moment is being deleted: it was a former owner's"
    )

    model_config = ConfigDict(extra="ignore", defer_build=True)


class FormerOwner:
    """Follows who owns the agent, and deletes what a former owner's time has left here."""

    def __init__(
        self,
        time_service: TimeServiceProtocol,
        *,
        drop_from_memory: Callable[[], None],
        secrets_service: Optional["SecretsService"] = None,
        archive_dir: Optional[Path] = None,
    ) -> None:
        self._time_service = time_service
        self._drop_from_memory = drop_from_memory
        self._secrets = secrets_service
        self._archive_dir = archive_dir
        self._something_went = False

    async def heard(self, owner: Optional[str], something_went: bool) -> None:
        """The node names the agent's owner, or cannot yet (None), and says whether something of a former one's went."""
        self._something_went = self._something_went or something_went
        if owner is None:
            return
        noted = await asyncio.to_thread(self._noted)
        if noted.owner != owner:
            if self._something_went or (noted.owner is not None and not await asyncio.to_thread(self._kept_for_them)):
                noted = OwnerNoted(owner=owner, deletes_before=self._time_service.now())
            elif noted.owner is not None:
                logger.info("The agent's owner goes by another name now; what it keeps is still theirs")
                return
            else:
                noted = OwnerNoted(owner=owner)
            await asyncio.to_thread(self._write, noted)
        self._something_went = False
        if noted.deletes_before is not None:
            await self._delete_from_before(noted.deletes_before)
            await asyncio.to_thread(self._write, OwnerNoted(owner=owner))

    # ------------------------------------------------------------------
    # What is written down
    # ------------------------------------------------------------------

    @staticmethod
    def _noted() -> OwnerNoted:
        node = get_graph_node(_NOTE, GraphScope.LOCAL)
        return OwnerNoted.model_validate(node.attributes if node is not None else {})

    @staticmethod
    def _kept_for_them() -> bool:
        return get_graph_node(_FOR_THEM, GraphScope.LOCAL) is not None

    def _write(self, noted: OwnerNoted) -> None:
        """The node for them first: with the note and without it, they would pass for a former owner."""
        now = self._time_service.now()
        for node in (
            GraphNode(
                id=_FOR_THEM,
                type=NodeType.CONFIG,
                scope=GraphScope.LOCAL,
                attributes={"owner": noted.owner},
                updated_by="consent_manager",
                updated_at=now,
            ),
            GraphNode(
                id=_NOTE,
                type=NodeType.CONFIG,
                scope=GraphScope.LOCAL,
                attributes=noted.model_dump(mode="json"),
                updated_by="consent_manager",
                updated_at=now,
            ),
        ):
            add_graph_node(node, self._time_service)

    # ------------------------------------------------------------------
    # What goes
    # ------------------------------------------------------------------

    async def _delete_from_before(self, before: datetime) -> None:
        logger.warning("Somebody else owns the agent now. What this place kept from before is deleted")
        rows, tasks, notes, archived = await asyncio.to_thread(self._delete_what_is_stored, before)
        keys = await self._forget_keys(before)
        self._drop_from_memory()
        await asyncio.to_thread(empty_the_side_log, True)
        logger.warning(
            "Deleted of the time before: %d chat row(s), %d task(s), %d note(s), %d archive file(s), %d key(s)",
            rows,
            tasks,
            notes,
            archived,
            keys,
        )

    def _delete_what_is_stored(self, before: datetime) -> "tuple[int, int, int, int]":
        rows = 0
        if correlations.can_delete_correlations():
            rows = correlations.delete_correlations(correlations.correlations_before(before))
        tasks = sum(delete_task(task.task_id) for task in list(walk_tasks(created_before=before)) if _was_theirs(task))
        return rows, tasks, self._delete_notes(before), self._delete_archive(before)

    @staticmethod
    def _delete_notes(before: datetime) -> int:
        """The services' notes, not what the agent keeps: that may have come from another place, and be the new owner's."""
        deleted = 0
        for scope in GraphScope:
            for kind in (*KINDS_OF_NOTES, NodeType.CONSENT):
                for node, stored in list(walk_nodes_with_age(scope, kind.value)):
                    if is_kept(kind, node.id) or (stored is not None and stored >= before):
                        continue
                    # Of the notes on forgetting those about somebody, whose agreement has gone with the graph.
                    if kind is NodeType.CONSENT and node.id.partition("/")[2] in ("", THIS_PLACE):
                        continue
                    deleted += delete_graph_node(node.id, scope)
        return deleted

    def _delete_archive(self, before: datetime) -> int:
        if self._archive_dir is None or not self._archive_dir.is_dir():
            return 0
        deleted = 0
        for path in sorted(self._archive_dir.glob("archive_*.jsonl")):
            try:
                if path.stat().st_mtime < before.timestamp():
                    path.unlink()
                    deleted += 1
            except OSError as e:  # on Windows somebody else can hold it open
                logger.warning("A file of the archive could not be deleted: %s", type(e).__name__)
        return deleted

    async def _forget_keys(self, before: datetime) -> int:
        if self._secrets is None:
            return 0
        keys = await self._secrets.list_all_secrets()
        theirs = [key.uuid for key in keys if (made := moment(key.created_at)) is not None and made < before]
        return sum([await self._secrets.forget_secret(uuid, "former_owner") for uuid in theirs])


def _was_theirs(task: Task) -> bool:
    """All but what the engine itself is doing at this moment."""
    origin = task.context.origin if task.context is not None else None
    return task.status not in _RUNS or origin in _BY_A_PERSON


__all__ = ["FormerOwner", "OwnerNoted"]
