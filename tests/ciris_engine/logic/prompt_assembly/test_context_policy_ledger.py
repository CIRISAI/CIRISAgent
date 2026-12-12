"""A context policy version names exactly one file (context_policy_ledger.json).

Two different files once both said ``version: 7`` (8660ade2f, ecc8ce7fb), and a trace's policy_version could not
tell them apart. Version 7 is the file in the tree A1 signed the 0.6 manifests at (6b796c1d7): 68b9e954... These
tests make a changed policy fail until it takes a new version and its own canonical ledger entry.
"""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from ciris_engine.logic.prompt_assembly.policy import (
    DEFAULT_POLICY_PATH,
    POLICY_LEDGER_PATH,
    canonical_policy_digest,
    load_context_policy,
    parse_context_policy,
    policy_is_its_version,
)

LEDGER = json.loads(POLICY_LEDGER_PATH.read_text(encoding="utf-8"))
SIGNED_V7 = "68b9e95434f4ff416000735aea8ed13c8cae59a6df3b65ed3ac3d7bca01a765c"


def test_the_shipped_policy_is_the_ledgers_file_for_its_version() -> None:
    policy = load_context_policy()
    assert policy_is_its_version(policy), (
        f"context_policy.yaml (sha256 {policy.source_sha256}) is not the ledger's version {policy.version}. "
        "A change to the policy takes the next version, and a new 'canonical' entry and 'history' row in "
        "context_policy_ledger.json."
    )


def test_version_7_is_the_file_in_the_a1_signed_tree() -> None:
    assert canonical_policy_digest(7) == SIGNED_V7


def test_each_canonical_digest_names_one_version() -> None:
    digests = list(LEDGER["canonical"].values())
    assert len(digests) == len(set(digests))


def test_the_history_marks_each_digest_once_and_every_canonical_is_in_it() -> None:
    history = {row["sha256"]: row for row in LEDGER["history"]}
    assert len(history) == len(LEDGER["history"]), "a digest is listed twice"
    for version, digest in LEDGER["canonical"].items():
        assert digest in history and history[digest]["version"] == int(version)
        assert history[digest]["status"].startswith("canonical")
    for digest, row in history.items():
        if LEDGER["canonical"].get(str(row["version"])) != digest:
            assert row["status"].startswith("superseded"), row


def test_a_changed_policy_under_the_same_version_is_refused() -> None:
    """Negative control: the same version over different bytes is not its version."""
    raw = DEFAULT_POLICY_PATH.read_bytes() + b"\n# an edit that kept the version\n"
    changed = parse_context_policy(raw)
    assert changed.source_sha256 != SIGNED_V7 and not policy_is_its_version(changed)


def test_the_ledger_history_matches_git_where_git_is_available() -> None:
    root = DEFAULT_POLICY_PATH.parents[2]
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "log", "--format=%h", "--", "ciris_engine/data/context_policy.yaml"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("no git history here")
    if not out:
        pytest.skip("no git history here")
    recorded = {row["sha256"] for row in LEDGER["history"]}
    for commit in out:
        blob = subprocess.run(
            ["git", "-C", str(root), "show", f"{commit}:ciris_engine/data/context_policy.yaml"],
            capture_output=True,
            check=True,
        ).stdout
        assert hashlib.sha256(blob).hexdigest() in recorded, f"{commit}'s policy is not in the ledger history"
