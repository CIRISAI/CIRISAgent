"""The iOS host stops restarting the runtime once "run without AI" is chosen in a session.

The node can only serve from the next app launch: in this process the parked
runtime's Edge still holds :4242 (CIRISAgent#1152). Restarting the runtime
instead failed every time with "Edge transport ports are held" (CIRISClient
five-platform iOS leg, runs 45832940789 on server 0.5.254 and 46225725643 on 0.5.255).
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from pathlib import Path
from typing import Any, List

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "apps" / "ios" / "Resources" / "app"


def _stub(name: str, **attrs: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


@pytest.fixture
def kmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.syspath_prepend(str(APP))
    monkeypatch.setenv("CIRIS_HOME", str(tmp_path))
    # Only kmp_main.py and ios_main.py are tracked; the other ciris_ios modules ship
    # inside Resources.zip, so a CI checkout has none of them. Stub the two kmp_main
    # imports at load time, the same everywhere.
    monkeypatch.setitem(sys.modules, "ciris_ios.crypto_compat", _stub("ciris_ios.crypto_compat"))
    monkeypatch.setitem(
        sys.modules,
        "ciris_ios.ios_logger",
        _stub(
            "ciris_ios.ios_logger",
            get_log_dir=lambda: tmp_path,
            init_logging=lambda name: logging.getLogger(name),
            log_phase=lambda *a, **k: None,
            log_step=lambda *a, **k: None,
            write_status_file=lambda *a, **k: None,
        ),
    )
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
