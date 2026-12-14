"""Each QA leg mints its own node key: one node, one owner.

The release build runs a postgres leg and then a sqlite leg in one workspace.
Each leg wiped ``data/`` and the owner's keys and kept ``identity/``, so both
legs ran one node key under two owners, both announced to the canonical, and
the second leg's node read "no owner": 423 NODE_UNCLAIMED on every act, 3 of 3
runs on 288c5f0bb (49209720856, 49210792798).

The second half of this file drives the runner's real entry point twice in one
home, as the multi-backend loop's two child processes do, with a stand-in for
the server that mints a node key only when the home holds none (which is what
the node does). A leg that inherits the other's key fails it.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, List

import pytest

from tools.qa_runner import __main__ as qa_main
from tools.qa_runner.node_claim import QA_HARNESS_USER, fresh_qa_home
from tools.qa_runner.run_kind import RUN_KIND_ENV_VAR

NODE_SEED = "ciris-node-bootstrap.ed25519.seed.blob"


def _a_home_a_leg_has_used(home: Path) -> None:
    identity = home / "identity"
    (identity / "user").mkdir(parents=True)
    (identity / "user" / "qa-harness-user.ed25519.seed").write_text("owner")
    (identity / "keys").mkdir()
    (identity / "keys" / "qa-harness-user.master.key").write_text("owner")
    (identity / "keys" / "ciris-node-bootstrap.master.key").write_text("node")
    (identity / NODE_SEED).write_text("node")
    (identity / "ml_dsa_65.seed").write_text("node")
    (home / "data" / "edge").mkdir(parents=True)
    (home / "data" / "ciris_engine.db").write_text("db")
    (home / "keys").mkdir()
    (home / "keys" / "qa-harness-user.mldsa65.seed.blob").write_text("owner")
    (home / "keys" / "something-else.pem").write_text("not the harness's")


def test_a_used_home_becomes_a_first_run_home(tmp_path: Path) -> None:
    _a_home_a_leg_has_used(tmp_path)
    removed = fresh_qa_home(tmp_path, QA_HARNESS_USER)
    assert not (tmp_path / "identity").exists(), "the node's key outlived the wipe: the next leg runs the same node"
    assert not (tmp_path / "data").exists()
    assert not list((tmp_path / "keys").glob("qa-harness-user.*"))
    # The legacy keys/ directory is not the harness's alone.
    assert (tmp_path / "keys" / "something-else.pem").exists()
    assert {p.name for p in removed} >= {"identity", "data"}


def test_a_first_run_home_has_nothing_to_clear(tmp_path: Path) -> None:
    assert fresh_qa_home(tmp_path, QA_HARNESS_USER) == []


class _Leg:
    """What one backend leg found in its home, and the node key it ran with."""

    def __init__(self, backend: str, inherited: List[str], node_key: str) -> None:
        self.backend = backend
        self.inherited = inherited
        self.node_key = node_key


def _run_leg(backend: str, port: int, home: Path, monkeypatch: pytest.MonkeyPatch, legs: List[_Leg]) -> None:
    """One child of the multi-backend loop: `python -m tools.qa_runner auth --database-backends <backend> ...`."""

    class _StandInRunner:
        def __init__(self, config: Any, modules: Any = None) -> None:
            self.config = config

        def run(self, modules: Any) -> bool:
            identity = home / "identity"
            inherited = sorted(str(p.relative_to(home)) for p in identity.rglob("*") if p.is_file())
            # The node: it mints a key only when its home holds none.
            seed = identity / NODE_SEED
            if not seed.exists():
                identity.mkdir(parents=True, exist_ok=True)
                seed.write_text(uuid.uuid4().hex)
            (identity / "user").mkdir(exist_ok=True)
            (identity / "user" / "qa-harness-user.ed25519.seed").write_text(f"owner of the {backend} leg")
            (home / "data").mkdir(exist_ok=True)
            (home / "data" / "ciris_engine.db").write_text(backend)
            legs.append(_Leg(backend, inherited, seed.read_text()))
            return True

    monkeypatch.chdir(home)
    # main() declares the run kind in this process's environment; hand it back afterwards.
    monkeypatch.setenv(RUN_KIND_ENV_VAR, "qa")
    monkeypatch.setattr(qa_main, "QARunner", _StandInRunner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa_runner",
            "auth",
            "--database-backends",
            backend,
            "--port",
            str(port),
            "--url",
            f"http://localhost:{port}",
            "--report-dir",
            f"qa_reports/{backend}",
        ],
    )
    with pytest.raises(SystemExit) as done:
        qa_main.main()
    assert done.value.code == 0


def test_two_backend_legs_in_one_home_each_run_their_own_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legs: List[_Leg] = []
    # The order the release build uses: postgres first, sqlite last.
    _run_leg("postgres", 8001, tmp_path, monkeypatch, legs)
    _run_leg("sqlite", 8080, tmp_path, monkeypatch, legs)

    first, second = legs
    assert (first.backend, second.backend) == ("postgres", "sqlite")
    assert (
        first.inherited == [] and second.inherited == []
    ), f"the {second.backend} leg started with the {first.backend} leg's keys: {second.inherited}"
    assert first.node_key != second.node_key, "both legs ran one node key, under two owners"
    # The last leg's state is what stays on disk, which is what the upgrade fixture captures.
    assert (tmp_path / "data" / "ciris_engine.db").read_text() == "sqlite"
    assert (tmp_path / "identity" / NODE_SEED).read_text() == second.node_key
