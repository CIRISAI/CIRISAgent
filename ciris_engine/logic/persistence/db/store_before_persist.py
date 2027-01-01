"""The database of an agent up to 2.8 is set aside, so that today's version starts on its home.

Up to 2.8 the agent made its own tables in `ciris_engine.db`. Since 2.9 the file is Persist's, and Persist refuses one it
didn't make. So for somebody who went from such a version straight to 3.x nothing started any more, and the app could
only say that the engine failed to start (#1447).

3.0 carries nothing over from 2.x, so nothing is lost by beginning with a new store. The old file is moved into a folder
beside it and never deleted here. Persist says in its refusal when it was an agent that made the file. Any other stays
where it is: `CIRIS_DB_PATH` may name somebody else's database, and then the refusal is the right answer.
"""

import itertools
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: What Persist (64.0.0) says in its refusal of such a file. These words are agreed with it.
AN_AGENT_MADE_IT = "an agent from before 2.9 made it"

FOLDER = "from-before-2.9"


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


def set_aside(db: Path) -> Path:
    """Move a store that an agent up to 2.8 made into a folder beside it. Returns that folder."""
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
