"""CIRISAgent's CIRISHarness host: the pieces that run without a runner (the legs themselves are proven in CI)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.dev import harness_build as hb
from tools.qa_runner import harness_adapters as ha
from tools.qa_runner import harness_probe as hp

ROOT = Path(__file__).resolve().parents[3]


def test_manifest_names_only_existing_paths() -> None:
    doc = json.loads((ROOT / "ciris-harness.json").read_text(encoding="utf-8"))
    assert doc["host"] == "CIRISAgent"
    assert doc["adapters"] == "tools.qa_runner.harness_adapters"
    for member in ("runs", "platform_legs", "log_gate"):
        assert (ROOT / doc[member]).exists(), f"{member}: {doc[member]} does not exist"
    assert "cards_bundle" in doc["$comment"], "the TODO for CIRISHarness 0.6.0's cards_bundle is gone"


def test_every_platform_has_a_host_and_only_desktops_bring_up() -> None:
    assert isinstance(ha.platform("linux"), ha.AgentDesktopHost)
    assert isinstance(ha.platform("macos"), ha.AgentDesktopHost)
    assert isinstance(ha.platform("android"), ha.NotPortedHost)
    assert isinstance(ha.platform("ios"), ha.NotPortedHost)
    with pytest.raises(ha.LegFailed):
        ha.platform("plan9")


def test_teardown_of_a_leg_that_never_started_is_quiet(tmp_path) -> None:
    assert ha._stop(tmp_path / "agent.pid") == "none started"
    assert ha._copy_logs(ha.LegPaths(tmp_path / "work", tmp_path / "ev")) == "no agent logs"
    assert ha.NotPortedHost("ios").teardown(None, 1.0) == "nothing was started"  # type: ignore[arg-type]


def test_leg_paths_put_the_incidents_log_in_the_leg_home(tmp_path) -> None:
    p = ha.LegPaths(tmp_path / "linux", tmp_path / "ev")
    assert p.incidents_log == tmp_path / "linux" / "ciris-home" / "logs" / "incidents_latest.log"


def test_pinned_reads_exactly_one_requirement(tmp_path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("ciris-client==0.6.8  # note\nciris-server==0.6.10\n", encoding="utf-8")
    assert hb.pinned("ciris-client", req) == "0.6.8"
    assert hb.pinned("ciris-server", req) == "0.6.10"
    req.write_text("ciris-client==0.6.8\nciris-client==0.6.9\n", encoding="utf-8")
    with pytest.raises(hb.BuildFailed):
        hb.pinned("ciris-client", req)


def test_the_real_requirements_pin_both_components() -> None:
    assert hb.pinned("ciris-client")
    assert hb.pinned("ciris-server")


def test_resolved_form_reads_the_run_components() -> None:
    env = {"HARNESS_COMPONENTS": json.dumps({"client": {"form": "preview"}, "server": {"form": "pin"}})}
    assert hb.resolved_form("client", env) == "preview"
    assert hb.resolved_form("server", env) == "pin"
    assert hb.resolved_form("client", {}) == "pin"


def test_build_refuses_a_platform_it_does_not_build() -> None:
    assert hb.main(["android"]) == hb.NOT_YET


def test_probe_reads_setup_required() -> None:
    assert hp._setup_required('{"data": {"setup_required": true}}') is True
    assert hp._setup_required('{"data": {"setup_required": false}}') is False
    assert hp._setup_required("not json") is None


def test_probe_against_nothing_fails_every_fact() -> None:
    rep = hp.probe("http://127.0.0.1:9", "http://127.0.0.1:9")
    assert rep.tests and all(c.status != "passed" for c in rep.tests)
