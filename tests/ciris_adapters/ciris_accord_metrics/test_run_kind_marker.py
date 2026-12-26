"""Run-kind marker on sealed traces + the local tee under the mock LLM (#1244 / #1245).

The marker rides the existing ``deployment_type`` string of the signed
deployment_profile / correlation_metadata blocks, so the canonical sees it at
every trace level with no wire change. ``mock`` comes only from the mock LLM and
cannot be overridden; ``qa`` / ``battery`` come from the harness.

The local tee is an ALLOWED sink under the mock LLM: the LensClient still gets
its ``local_copy_dir``, so QA keeps its on-disk trace stream while nothing
ships remotely.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService


class _StubEngine:
    def local_key_id(self) -> str:
        return "k"

    def local_derived_key_id(self) -> str:
        return "k-derived"


@pytest.fixture
def lens_kwargs(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Capture LensClient construction; no substrate, no network."""
    captured: List[Dict[str, Any]] = []

    class _LensClient:
        def __init__(self, consent_ts: Any, level: str, **kwargs: Any) -> None:
            captured.append({"consent_ts": consent_ts, "level": level, **kwargs})

    fake = types.ModuleType("ciris_server")
    fake.LensClient = _LensClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ciris_server", fake)

    import ciris_engine.logic.persistence.models.graph as graph_mod
    import ciris_engine.logic.runtime.edge_runtime as edge_mod

    monkeypatch.setattr(graph_mod, "get_persist_engine", lambda: _StubEngine())
    monkeypatch.setattr(edge_mod, "get_federation_address", lambda: None)
    return captured


def _build(tmp_path: Path, **config: Any) -> Dict[str, Any]:
    service = AccordMetricsService(config={"local_copy_dir": str(tmp_path), "consent_given": True, **config})
    service._build_lens_client()
    return {"profile": service._build_deployment_profile(), "metrics_type": service.get_metrics()["deployment_type"]}


def test_no_place_of_a_person_is_handed_to_the_trace_client(
    monkeypatch: pytest.MonkeyPatch, lens_kwargs: List[Dict[str, Any]], tmp_path: Path
) -> None:
    """The switch that offered to share it changed no trace and is gone (#1411); an old settings file may still hold it."""
    for key, value in (
        ("CIRIS_SHARE_LOCATION_IN_TRACES", "true"),
        ("CIRIS_USER_LOCATION", "Sentinel City"),
        ("CIRIS_USER_TIMEZONE", "Sentinel/Zone"),
        ("CIRIS_USER_LATITUDE", "12.345678"),
        ("CIRIS_USER_LONGITUDE", "-98.765432"),
    ):
        monkeypatch.setenv(key, value)
    _build(tmp_path)
    handed = repr(lens_kwargs[0])
    assert not [key for key in lens_kwargs[0] if "location" in key or key.startswith("user_")]
    assert not [word for word in ("Sentinel", "12.345678", "98.765432") if word in handed]


@pytest.mark.parametrize("version", ["4_0_0", "4_1_0"])
def test_the_trace_format_has_no_member_for_a_persons_place(version: str) -> None:
    import json

    import ciris_adapters.ciris_accord_metrics as adapter

    path = Path(adapter.__file__).parent / "schemas" / f"trace_format_v{version}.json"

    def names(node: Any) -> List[str]:
        if isinstance(node, dict):
            own = list(node["properties"]) if isinstance(node.get("properties"), dict) else []
            return own + [name for value in node.values() for name in names(value)]
        return [name for value in node for name in names(value)] if isinstance(node, list) else []

    found = names(json.loads(path.read_text(encoding="utf-8")))
    assert "model_name" in found or "event_type" in found, "the walk finds no member at all"
    place = ("latitude", "longitude", "user_location", "user_timezone", "location_proof", "share_location")
    assert not [name for name in found if any(word in name for word in place)]


def test_mock_llm_marks_mock_and_keeps_the_local_tee(
    mock_llm_mode: None, lens_kwargs: List[Dict[str, Any]], tmp_path: Path
) -> None:
    out = _build(tmp_path, deployment_type="production")  # operator config cannot hide it
    kw = lens_kwargs[0]
    assert kw["deployment_type"] == "mock"
    assert kw["deployment_profile"]["deployment_type"] == "mock"
    assert out["metrics_type"] == "mock"
    assert kw["local_copy_dir"] and Path(kw["local_copy_dir"]).parent == tmp_path


@pytest.mark.parametrize("kind", ["qa", "battery"])
def test_harness_declared_run_kind_is_marked(
    real_llm_mode: None,
    lens_kwargs: List[Dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    monkeypatch.setenv("CIRIS_TRACE_RUN_KIND", kind)
    _build(tmp_path)
    assert lens_kwargs[0]["deployment_type"] == kind
    assert lens_kwargs[0]["deployment_profile"]["deployment_type"] == kind


def test_production_run_is_unchanged(real_llm_mode: None, lens_kwargs: List[Dict[str, Any]], tmp_path: Path) -> None:
    _build(tmp_path)
    assert lens_kwargs[0]["deployment_type"] is None  # undeclared, exactly as before
    assert lens_kwargs[0]["deployment_profile"]["deployment_type"] == "production"


def test_operator_value_survives_on_a_production_run(
    real_llm_mode: None, lens_kwargs: List[Dict[str, Any]], tmp_path: Path
) -> None:
    _build(tmp_path, deployment_type="research")
    assert lens_kwargs[0]["deployment_type"] == "research"


#: The v2.7.0 deployment_profile a default production run signed in 2.15.0.
#: The harness-flag backstop must not move these bytes by one.
_PRODUCTION_PROFILE_BYTES_2_15_0 = (
    b'{"agent_role":"unknown","agent_template":"unknown-default-unspecified",'
    b'"deployment_domain":"general","deployment_region":null,'
    b'"deployment_trust_mode":"sovereign","deployment_type":"production"}'
)


def _canonical(obj: Any) -> bytes:
    import json

    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def test_production_profile_bytes_are_unchanged_under_v2_7_0(
    real_llm_mode: None, lens_kwargs: List[Dict[str, Any]], tmp_path: Path
) -> None:
    """No harness flag, no declaration: byte-identical to the 2.15.0 profile."""
    out = _build(tmp_path)
    assert _canonical(lens_kwargs[0]["deployment_profile"]) == _PRODUCTION_PROFILE_BYTES_2_15_0
    assert _canonical(out["profile"]) == _PRODUCTION_PROFILE_BYTES_2_15_0
    assert lens_kwargs[0]["deployment_type"] is None


@pytest.mark.parametrize(
    "flag,value",
    [
        ("CIRIS_TESTING_MODE", "true"),
        ("CIRIS_BENCHMARK_MODE", "true"),
        ("CIRIS_TEST_MODE", "true"),
        ("CIRIS_RESEARCH_PROMPT_OVERRIDES", "/tmp/m.json"),
    ],
)
def test_harness_flag_without_a_declaration_marks_qa(
    real_llm_mode: None,
    lens_kwargs: List[Dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    value: str,
) -> None:
    monkeypatch.setenv(flag, value)
    _build(tmp_path, deployment_type="production")  # an operator value cannot hide a harness run
    assert lens_kwargs[0]["deployment_type"] == "qa"
    assert lens_kwargs[0]["deployment_profile"]["deployment_type"] == "qa"


@pytest.mark.asyncio
async def test_the_first_boot_names_the_agent_as_soon_as_it_has_a_name(
    lens_kwargs: List[Dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service starts before a new agent has an identity. The client it built then said "unknown" for the whole
    first boot (#1423): it is built again at the first thought that starts with the name known, and only then."""
    service = AccordMetricsService(config={"local_copy_dir": str(tmp_path), "consent_given": True})
    service._lens = service._build_lens_client()
    assert lens_kwargs[-1]["deployment_profile"]["agent_role"] == "unknown"

    known: List[str] = []
    service.agent_id_source = lambda: known[0] if known else None
    monkeypatch.setattr(service, "_follow_capture_switch", lambda: None)
    monkeypatch.setattr(service, "_ensure_mock_local_only", lambda: None)
    monkeypatch.setattr(service, "_build_and_capture", lambda *_: {"outcome": "opened"})

    async def event(kind: str, thought: str) -> None:
        await service._process_single_event({"event_type": kind, "thought_id": thought})

    await event("THOUGHT_START", "th_1")
    assert len(lens_kwargs) == 1, "not known yet"
    known.append("Ally")
    await event("DMA_RESULTS", "th_1")
    assert len(lens_kwargs) == 1, "a trace that is open keeps its client"
    await event("THOUGHT_START", "th_2")
    await event("THOUGHT_START", "th_3")
    assert len(lens_kwargs) == 2
    profile = lens_kwargs[-1]["deployment_profile"]
    assert (profile["agent_role"], profile["agent_template"]) == ("ally", "Ally-default-unspecified")
