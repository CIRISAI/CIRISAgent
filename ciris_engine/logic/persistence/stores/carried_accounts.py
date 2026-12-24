"""Accounts of a 2.x home that agents 3.0.0 to 3.1.1 carried into the new store, switched off again.

3.0 is a new installation: the store deletes a 2.x database and nothing of it is brought over. The agent still ran its
aid for the jump from 2.7 to 2.9, which copied the `wa_cert` rows of a home born before 2.9.0 out of the audit database,
the owner's account included. With a ROOT account in its store the node takes first run for over: it offers no setup and
writes no claim PIN. With no owner binding it is unowned all the same, so the agent holds, and nobody can change that
(found with a copy of a hosted agent's 2.18 home, 2026-12-23).

The aid is gone. This runs before the node starts, on a home it was used on, and only where nobody ever claimed the
node: no ROOT account but the carried ones, and no signed ownership statement about this node in its store. The rows
stay, inactive; nothing is deleted.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional, Set

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ciris_engine.schemas.config.essential import EssentialConfig

logger = logging.getLogger(__name__)

_ROLES = ("root", "authority", "observer")
_PAGE = 1000


def _audit_database(config: Optional["EssentialConfig"]) -> Optional[Path]:
    """The audit database of a home on SQLite, unless it is the file the store has open.

    A second SQLite library on the store's own file faults the process with SIGBUS (the locks are per process), so
    that file is never opened here.
    """
    from ciris_engine.logic.config.db_paths import get_audit_db_full_path, get_sqlite_db_full_path

    audit = get_audit_db_full_path(config)
    if not audit or "://" in audit or not Path(audit).is_file():
        return None
    main = get_sqlite_db_full_path(config)
    if main and "://" not in main and Path(main).resolve() == Path(audit).resolve():
        return None
    return Path(audit)


def _accounts_of_2x(database: Path) -> Set[str]:
    """The ids in the audit database's `wa_cert` table; none where 2.x kept no accounts there (2.9.0 and later)."""
    with sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wa_cert'").fetchone():
            return set()
        return {str(row[0]) for row in connection.execute("SELECT wa_id FROM wa_cert") if row[0]}


def _ever_claimed(engine: Any) -> bool:
    """Whether the store holds an ownership statement about this node, ended or not.

    Read from the signed bytes: they carry the row's family and the key it is about as text. One that only mentions the
    node counts too, so a doubt leaves everything as it is.
    """
    node = str(engine.local_derived_key_id()).encode()
    cursor: Optional[str] = None
    while True:
        page = engine.edition2_statements_since(cursor, _PAGE)
        for _, statement in page:
            if b"ownership:" in statement and node in statement:
                return True
        if len(page) < _PAGE:
            return False
        cursor = page[-1][0]


def switch_off_carried_accounts(config: Optional["EssentialConfig"] = None) -> List[str]:
    """Switch the carried accounts off where nobody owns the node; the ids switched off. Never raises."""
    from ciris_engine.logic.persistence.models.graph import get_persist_engine

    try:
        database = _audit_database(config)
        old = _accounts_of_2x(database) if database else set()
        engine = get_persist_engine() if old else None
        if engine is None:
            return []
        active = {
            role: [str(row["wa_id"]) for row in json.loads(engine.wa_cert_list_by_role(role, 1000))] for role in _ROLES
        }
        carried = [wa_id for ids in active.values() for wa_id in ids if wa_id in old]
        if not set(active["root"]) & old:
            return []
        if set(active["root"]) - old or _ever_claimed(engine):
            logger.info(
                "%d account(s) of a 2.x home are in the store and stay: the node has been claimed", len(carried)
            )
            return []
        for wa_id in carried:
            engine.wa_cert_set_active(wa_id, False)
        logger.warning(
            "%d account(s) of a 2.x home were in the store of a node nobody owns, and kept its setup closed. They are "
            "switched off; the node can be set up now.",
            len(carried),
        )
        return carried
    except Exception:  # noqa: BLE001 - a start is worth more than this repair
        logger.exception("The accounts carried over from a 2.x home could not be looked at; the start goes on")
        return []
