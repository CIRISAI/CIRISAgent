"""Accounts that came along from a 2.x home go again where nobody owns the node, and only there."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from ciris_engine.logic.persistence.stores import carried_accounts

NODE = "urn:ietf:params:oauth:ckt:sha-256:this-node"
OWNERSHIP = b"\x10ceg-row/2 ownership:.relation:.target_kind:.version "


class Store:
    """The four calls of the persist engine the repair makes, with their real shapes (0.7.7)."""

    def __init__(self, accounts, statements=()):
        self.accounts = {wa_id: [role, True] for wa_id, role in accounts.items()}
        self.statements = [(f"{n}:row", statement) for n, statement in enumerate(statements)]

    def local_derived_key_id(self):
        return NODE

    def wa_cert_list_by_role(self, role, limit):
        return json.dumps(
            [{"wa_id": wa_id} for wa_id, (r, active) in self.accounts.items() if r == role and active][:limit]
        )

    def wa_cert_set_active(self, wa_id, active):
        self.accounts[wa_id][1] = active
        return True

    def edition2_statements_since(self, cursor=None, limit=1000):
        start = 0 if cursor is None else 1 + next(n for n, (c, _) in enumerate(self.statements) if c == cursor)
        return self.statements[start : start + limit]

    @property
    def active(self):
        return {wa_id for wa_id, (_, active) in self.accounts.items() if active}


@pytest.fixture
def run(tmp_path, monkeypatch):
    def go(store, old=("wa-2026-01-02-AAAAAA", "wa-2026-01-02-BBBBBB"), audit="ciris_audit.db"):
        database = tmp_path / audit
        if not database.exists():
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE audit_log (id INTEGER)")
                if old is not None:
                    connection.execute("CREATE TABLE wa_cert (wa_id TEXT, role TEXT)")
                    connection.executemany("INSERT INTO wa_cert VALUES (?, 'root')", [(wa_id,) for wa_id in old])
        monkeypatch.setattr(
            "ciris_engine.logic.config.db_paths.get_audit_db_full_path", lambda config=None: str(database)
        )
        monkeypatch.setattr(
            "ciris_engine.logic.config.db_paths.get_sqlite_db_full_path",
            lambda config=None: str(tmp_path / "ciris_engine.db"),
        )
        monkeypatch.setattr("ciris_engine.logic.persistence.models.graph.get_persist_engine", lambda: store)
        return carried_accounts.switch_off_carried_accounts(SimpleNamespace())

    return go


CARRIED = {"wa-2026-01-02-AAAAAA": "root", "wa-2026-01-02-BBBBBB": "observer"}


def test_a_node_nobody_owns_can_be_set_up_again(run):
    store = Store({**CARRIED, "wa-2026-12-23-CCCCCC": "observer"}, [b"key:record " + NODE.encode()])
    assert set(run(store)) == set(CARRIED)
    assert store.active == {"wa-2026-12-23-CCCCCC"}, "what this version made itself stays"
    assert run(store) == [], "and once is enough"


def test_a_claimed_node_keeps_everything(run):
    store = Store({**CARRIED, "wa-root-urn:ietf:params:oauth:ckt:sha-256:owner": "root"})
    assert run(store) == []
    assert store.active == set(store.accounts)


def test_an_owner_binding_made_with_the_carried_account_keeps_everything(run):
    """`upgrade-owner` binds the node and leaves the old ROOT as the owner's way in."""
    store = Store(CARRIED, [b"x"] * 2100 + [OWNERSHIP + NODE.encode()])
    assert run(store) == []
    assert store.active == set(CARRIED)


def test_somebody_elses_ownership_statement_is_none_about_this_node(run):
    store = Store(CARRIED, [OWNERSHIP + b"urn:ietf:params:oauth:ckt:sha-256:another-node"])
    assert set(run(store)) == set(CARRIED)


@pytest.mark.parametrize("old", [None, ()])
def test_a_home_from_2_9_or_later_has_nothing_to_look_at(run, old):
    store = Store({"wa-2026-12-23-CCCCCC": "root"})
    assert run(store, old=old) == []
    assert store.active == {"wa-2026-12-23-CCCCCC"}


def test_the_stores_own_file_is_never_opened(run):
    """A second SQLite library on it ends the process with SIGBUS."""
    store = Store(CARRIED)
    assert run(store, audit="ciris_engine.db") == [], "the audit path is the store's own file here"
    assert store.active == set(CARRIED)


def test_a_failure_never_stops_the_start(run):
    store = Store(CARRIED)
    store.wa_cert_list_by_role = lambda role, limit: (_ for _ in ()).throw(RuntimeError("closed"))
    assert run(store) == []
