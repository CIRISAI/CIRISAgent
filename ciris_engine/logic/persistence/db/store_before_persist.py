"""The database of an agent up to 2.8 is set aside, so that today's version starts on its home.

Up to 2.8 the agent made its own tables in `ciris_engine.db`. Since 2.9 the file is Persist's, and Persist (63.4.2, in
agent 3.1.2) refuses one it didn't make. So for somebody who went from such a version straight to 3.x nothing started any
more, and the app could only say that the engine failed to start (#1447).

3.0 carries nothing over from 2.x, so nothing is lost by beginning with a new file. The old one is moved into a folder
beside it and never deleted here. A file that isn't recognisably the agent's own stays where it is: `CIRIS_DB_PATH` may
name somebody else's database, and then Persist's refusal is the right answer.
"""

import itertools
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

#: What Persist says when it finds a file it didn't make.
REFUSAL = "persist did not create"

#: Made by the first migration of every agent up to 2.8, and the table every store of Persist's has.
THE_AGENTS_OWN = frozenset({"tasks", "thoughts", "graph_nodes"})
PERSISTS_OWN = "refinery_schema_history"

FOLDER = "from-before-2.9"


def _made_by_an_agent_up_to_2_8(db: Path) -> bool:
    if not db.is_file():
        return False
    try:
        with closing(sqlite3.connect(db, timeout=5)) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error as e:
        logger.warning("The database %s could not be looked at: %s", db, e)
        return False
    return THE_AGENTS_OWN <= tables and PERSISTS_OWN not in tables


def _move(source: Path, target: Path) -> None:
    """On Windows a file that is still open can't be moved, and the refused engine lets go of it a moment later."""
    for attempt in itertools.count():
        try:
            source.replace(target)
            return
        except PermissionError:
            if attempt == 25:
                raise
            time.sleep(0.2)


def set_aside(db: Path) -> Optional[Path]:
    """Move a store that an agent up to 2.8 made into a folder beside it. Returns that folder, or None if it isn't one."""
    if not _made_by_an_agent_up_to_2_8(db):
        return None
    numbered = (db.parent / (FOLDER if n == 1 else f"{FOLDER}-{n}") for n in itertools.count(1))
    folder = next(f for f in numbered if not (f / db.name).exists())
    folder.mkdir(parents=True, exist_ok=True)
    # The database itself goes last: if this start is cut off, the next one finds it here and finishes the move.
    for name in (f"{db.name}-wal", f"{db.name}-shm", db.name):
        if (db.parent / name).exists():
            _move(db.parent / name, folder / name)
    logger.warning(
        "This home was last used by an agent from before 2.9, whose database %s can't be read any more. It is kept in "
        "%s, and CIRIS begins anew.",
        db,
        folder,
    )
    return folder
