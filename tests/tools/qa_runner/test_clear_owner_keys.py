"""The QA wipe clears the owner's keys, so a second run in one home can mint and claim again.

Release build 47751734813: the sqlite leg ran in the home the postgres leg had used. ``data/`` was wiped, the
owner's key in ``identity/user/`` was not, and server 0.6 refused the mint (409 ``self_identity.alias_held``),
so the node stayed unclaimed and the leg failed before its first test.
"""

from __future__ import annotations

from pathlib import Path

from tools.qa_runner.node_claim import QA_HARNESS_USER, clear_owner_keys, owner_key_alias


def test_the_alias_follows_the_servers_slug_rule() -> None:
    assert owner_key_alias(QA_HARNESS_USER) == "qa-harness-user"
    assert owner_key_alias("  Eric Moore v1 ") == "eric-moore-v1"
    assert owner_key_alias("a__b!!") == "a-b"


def test_the_owner_keys_go_and_the_node_key_stays(tmp_path: Path) -> None:
    identity = tmp_path / "identity"
    (identity / "user").mkdir(parents=True)
    (identity / "user" / "qa-harness-user.ed25519.seed").write_text("x")
    (identity / "user" / "active_user_alias").write_text("qa-harness-user")
    (identity / "keys").mkdir()
    (identity / "keys" / "qa-harness-user.mldsa65.seed.blob").write_text("x")
    (identity / "keys" / "qa-harness-user.master.key").write_text("x")
    node_half = identity / "keys" / "ciris-node-bootstrap.master.key"
    node_half.write_text("x")
    node_seed = identity / "ciris-node-bootstrap.ed25519.seed.blob"
    node_seed.write_text("x")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "qa-harness-user.mldsa65.seed.blob").write_text("x")

    removed = clear_owner_keys(tmp_path, QA_HARNESS_USER)

    assert not (identity / "user").exists()
    assert not list((identity / "keys").glob("qa-harness-user.*"))
    assert not list((tmp_path / "keys").glob("qa-harness-user.*"))
    assert node_half.exists() and node_seed.exists()
    assert len(removed) == 4


def test_a_fresh_home_has_nothing_to_clear(tmp_path: Path) -> None:
    assert clear_owner_keys(tmp_path, QA_HARNESS_USER) == []
