"""The iOS host stops restarting the runtime once "run without AI" is chosen in a session.

The node can only serve from the next app launch: in this process the parked
runtime's Edge still holds :4242 (CIRISAgent#1152). Restarting the runtime
instead failed every time with "Edge transport ports are held" (CIRISClient
five-platform iOS leg, runs 45832940789 on server 0.5.254 and 46225725643 on 0.5.255).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, List

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "apps" / "ios" / "Resources" / "app"


@pytest.fixture
def kmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.syspath_prepend(str(APP))
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("kmp_main_under_test", APP / "ciris_ios" / "kmp_main.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "write_status_file", lambda status: None)
    return module


def _iterations(kmp: Any, monkeypatch: pytest.MonkeyPatch, node_only_after: int) -> List[int]:
    """Run the loop; the run-without-AI flag appears once ``node_only_after`` iterations have run."""
    from ciris_engine import node_only

    ran: List[int] = []

    def iteration(restart_count: int) -> tuple:
        ran.append(restart_count)
        return True, False  # the runtime asked to restart (the wizard's restart signal)

    monkeypatch.setattr(kmp, "_run_runtime_iteration", iteration)
    monkeypatch.setattr(node_only, "node_only_config", lambda *a, **k: object() if len(ran) >= node_only_after else None)
    kmp._run_main_loop(5)
    return ran


def test_a_session_that_chose_node_only_is_not_restarted(kmp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _iterations(kmp, monkeypatch, node_only_after=1) == [0]


def test_without_the_choice_the_runtime_still_restarts(kmp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the ordinary post-setup restart is unchanged."""
    assert _iterations(kmp, monkeypatch, node_only_after=99) == [0, 1, 2, 3, 4]
