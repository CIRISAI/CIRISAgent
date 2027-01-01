"""What holds the agent, or orders the commands that do: records that stand until their owner ends them.

The owner's stop, the owner's pause, the last accepted signed command, and the count of changes among them. Each is one
text in the agent's store (``standing/<name>``, a note of this place). Until 3.1.6 each was a file, and the file is still
the way out: a store that does not take a record must not cost the owner their stop, so it is written there instead. A
file that is there counts first, and goes into the store at the next read that can put it there.

Only the code that owns a record writes it. The memory service refuses these ids (``is_standing``), so neither the agent
nor anybody through the memory API can end a stop or make one.

Read at the moment of every act: a file `stat`, and what this process last read or wrote. Nobody else writes the store
while this process has it.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

logger = logging.getLogger(__name__)

_PREFIX = "standing/"
_TEXT = "record"


class StandingUnreadable(Exception):
    """A record is there, or may be there, and cannot be read."""


def is_standing(node_id: str) -> bool:
    return node_id.startswith(_PREFIX)


def _store() -> Optional[Any]:
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    return get_persist_engine()


class StandingRecord:
    """One record. `file` says where it was until 3.1.6 and where it goes when the store does not take it."""

    def __init__(self, name: str, file: Callable[[], Path]) -> None:
        self.node_id = _PREFIX + name
        self._file = file
        self._lock = threading.RLock()
        self._known_of: Optional[Any] = None  # the store that `_known` was read from or written to
        self._known: Optional[str] = None
        self._refused_by: Optional[Any] = None  # the store that did not take the file: not asked again at every read

    def read(self) -> Optional[str]:
        """The text, or None when there is no record. Raises `StandingUnreadable`."""
        with self._lock:
            store = _store()
            try:
                text: Optional[str] = self._file().read_text(encoding="utf-8")
            except (FileNotFoundError, NotADirectoryError):
                text = None
            except (OSError, ValueError) as error:
                raise StandingUnreadable(f"{self._file()}: {error}") from error
            if text is not None:
                if store is not None and store is not self._refused_by:
                    if self._put(store, text):
                        self._drop_file()
                    else:
                        self._refused_by = store
                return text
            if store is None:  # before the store is open nothing acts
                return None
            if store is not self._known_of:
                self._known, self._known_of = self._get(store), store
            return self._known

    def write(self, text: str) -> None:
        """Keep the text, in the store or else in the file. Raises OSError when neither takes it."""
        with self._lock:
            store = _store()
            if store is not None and self._put(store, text) and self._drop_file():
                return
            path = self._file()
            path.parent.mkdir(parents=True, exist_ok=True)
            new = path.with_name(path.name + ".tmp")
            with open(new, "w", encoding="utf-8") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
            os.replace(new, path)

    def clear(self) -> bool:
        """End the record everywhere. Whether there was one. Raises when it would still be there."""
        with self._lock:
            store = _store()
            there = False
            if store is not None:
                from ciris_engine.logic.persistence.models.graph import scope_in_the_store

                self._known_of = None
                there = bool(store.cirisgraph_delete_node(self.node_id, scope_in_the_store(GraphScope.LOCAL), True))
                if self._get(store) is not None:
                    raise StandingUnreadable(f"{self.node_id} is still in the store")
                self._known, self._known_of = None, store
            try:
                self._file().unlink()
                there = True
            except (FileNotFoundError, NotADirectoryError):
                pass
            return there

    def _get(self, store: Any) -> Optional[str]:
        from ciris_engine.logic.persistence.models.graph import node_in_the_store

        try:
            node = node_in_the_store(store, self.node_id, GraphScope.LOCAL)
        except Exception as error:
            raise StandingUnreadable(f"{self.node_id}: {type(error).__name__}") from error
        if node is None:
            return None
        text = node.attributes.get(_TEXT) if isinstance(node.attributes, dict) else None
        if not isinstance(text, str):
            raise StandingUnreadable(f"{self.node_id} has no text")
        return text

    def _put(self, store: Any, text: str) -> bool:
        from ciris_engine.logic.persistence.models.graph import add_graph_node
        from ciris_engine.logic.services.lifecycle.time import TimeService

        node = GraphNode(
            id=self.node_id,
            type=NodeType.CONFIG,
            scope=GraphScope.LOCAL,
            attributes={_TEXT: text},
            updated_by="standing",
        )
        self._known_of = None
        try:
            add_graph_node(node, TimeService())
        except Exception as error:  # noqa: BLE001 - whatever it is, the file takes the record
            logger.critical("%s could not be written to the store (%s)", self.node_id, type(error).__name__)
            return False
        self._known, self._known_of = text, store
        return True

    def _drop_file(self) -> bool:
        """The store has the record. A file that stays would count before it, so False means: write the file too."""
        try:
            self._file().unlink()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as error:
            logger.error("%s could not be removed (%s)", self._file(), error)
            return False
        return True
