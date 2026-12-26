"""The trace format declares itself as deployment_profile.trace_format_version = "3.3.0", and only where the local
persist has vendored that format: an admitter refuses the whole batch of a trace declaring a format it lacks.
Persist vendors 4.0.0 from 62.1.0 (the section 10 re-pin; 62.0.5 vendored it without the section 10 members); a server that lists it, or a harness override, also declares."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ciris_adapters.ciris_accord_metrics import services
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService

SCHEMA = json.loads(
    (Path(services.__file__).parent / "schemas" / "trace_format_v3_3_0.json").read_text(encoding="utf-8")
)
PROFILE = {
    "agent_role": "ally",
    "agent_template": "ally",
    "deployment_domain": "general",
    "deployment_type": "production",
    "deployment_region": None,
    "deployment_trust_mode": "sovereign",
    "trace_format_version": "3.3.0",
}


def _trace(profile, data=None):
    return {
        "trace_id": "th-1",
        "thought_id": "th-1",
        "agent_id_hash": "0123456789abcdef",
        "started_at": "2026-12-01T00:00:00Z",
        "completed_at": "2026-12-01T00:00:01Z",
        "trace_level": "detailed",
        "trace_schema_version": "3.3.0",
        "deployment_profile": profile,
        "components": [
            {
                "component_type": "action",
                "event_type": "ACTION_RESULT",
                "timestamp": "2026-12-01T00:00:01Z",
                "agent_id_hash": "0123456789abcdef",
                "data": data if data is not None else {"run_kind": "qa", "executed_action_sha256": "a" * 64},
            }
        ],
    }


def _errors(instance):
    # jsonschema is not a CI dependency: only the schema-validating tests skip without it (repo pattern).
    jsonschema = pytest.importorskip("jsonschema")
    return list(jsonschema.Draft7Validator(SCHEMA).iter_errors(instance))


@pytest.mark.parametrize(
    "version, declares",
    [("62.0.2", False), ("62.0.4", False), ("62.0.5", False), ("62.0.6", False), ("62.1.0", True), ("63.0.0", True), (None, False), ("x", False)],
)
def test_declared_only_where_persist_vendors_the_format(version, declares):
    """Persist vendors 4.0.0 from 62.1.0 (section 10 re-pin). The server's own capability list is the other way to know; it is held
    off here so the persist rule is read alone."""
    import ciris_server

    service = AccordMetricsService.__new__(AccordMetricsService)
    for name in ("_agent_name", "_agent_role", "_agent_template", "_deployment_region", "_deployment_domain", "_deployment_trust_mode"):
        setattr(service, name, None)
    with patch.object(ciris_server, "persist_version", version, create=True), patch.object(
        services, "_server_seals_trace_format", return_value=False
    ), patch.object(AccordMetricsService, "_effective_deployment_type", return_value="production"):
        profile = service._build_deployment_profile()
    assert set(AccordMetricsService.DEPLOYMENT_PROFILE_MEMBERS) <= set(profile)
    assert profile.get("trace_format_version") == (services.TRACE_FORMAT_BEFORE if declares else None)
    assert ("trace_format_version" in profile) is declares


def test_a_server_that_lists_the_format_declares_it():
    import ciris_server

    service = AccordMetricsService.__new__(AccordMetricsService)
    for name in ("_agent_name", "_agent_role", "_agent_template", "_deployment_region", "_deployment_domain", "_deployment_trust_mode"):
        setattr(service, name, None)
    with patch.object(ciris_server, "persist_version", "62.0.0", create=True), patch.object(
        services, "_server_seals_trace_format", return_value=True
    ), patch.object(AccordMetricsService, "_effective_deployment_type", return_value="production"):
        assert service._build_deployment_profile()["trace_format_version"] == services.TRACE_FORMAT_VERSION


def test_a_declared_trace_validates_and_the_profile_is_closed():
    assert _errors(_trace(PROFILE)) == []
    assert _errors(_trace({**PROFILE, "trace_format_version": "2.8.0"}))
    assert _errors(_trace({k: v for k, v in PROFILE.items() if k != "trace_format_version"}))
    # run_kind lives in every component's signed data, never in the profile.
    assert _errors(_trace({**PROFILE, "run_kind": "qa"}))
    without = _trace(PROFILE)
    del without["deployment_profile"]
    assert _errors(without)


def test_component_data_is_closed_and_needs_run_kind():
    assert _errors(_trace(PROFILE, {"run_kind": "qa", "not_a_member": 1}))
    assert _errors(_trace(PROFILE, {"executed_action_sha256": "a" * 64}))


@pytest.mark.parametrize("marker,env,declares", [("mock", "1", True), ("qa", "true", True), (None, "1", False), ("mock", "", False)])
def test_harness_override_never_applies_to_a_production_run(marker, env, declares, monkeypatch):
    import ciris_server

    service = AccordMetricsService.__new__(AccordMetricsService)
    for name in ("_agent_name", "_agent_role", "_agent_template", "_deployment_region", "_deployment_domain", "_deployment_trust_mode"):
        setattr(service, name, None)
    monkeypatch.setenv("CIRIS_ACCORD_METRICS_DECLARE_TRACE_FORMAT", env)
    with patch.object(ciris_server, "persist_version", "62.0.0", create=True), patch.object(
        AccordMetricsService, "_effective_deployment_type", return_value="production"
    ), patch.object(AccordMetricsService, "_run_kind_marker", return_value=marker), patch.object(
        services, "_server_seals_trace_format", return_value=False
    ):
        profile = service._build_deployment_profile()
    assert ("trace_format_version" in profile) is declares
    assert profile.get("trace_format_version") == (services.TRACE_FORMAT_VERSION if declares else None)
    # What it declares is what it writes: a production run on a server that does not list the format writes the one before.
    with patch.object(AccordMetricsService, "_run_kind_marker", return_value=marker), patch.object(
        services, "_server_seals_trace_format", return_value=False
    ):
        assert service._writes_current_format() is declares


def test_the_substrates_attempt_index_is_admitted_on_every_event():
    """lens-core adds data.attempt_index at seal, so a schema that closes data without it refuses every sealed
    trace (found by the server's pairing test, 2026-12-01)."""
    for name, definition in SCHEMA["definitions"].items():
        if name.endswith("Data") and definition.get("additionalProperties") is False and "run_kind" in definition["properties"]:
            assert definition["properties"]["attempt_index"]["type"] == "integer", name
    assert _errors(_trace(PROFILE, {"run_kind": "qa", "attempt_index": 0})) == []
    assert _errors(_trace(PROFILE, {"run_kind": "qa", "attempt_index": "0"}))


@pytest.mark.parametrize("member", ["signature", "signature_key_id", "signature_ml_dsa_65", "pubkey_ml_dsa_65", "pqc_key_id"])
def test_a_sealed_trace_carries_no_signature_member(member):
    """The row statement is the signature; an admitter refuses a trace blob that carries one."""
    assert member not in SCHEMA["properties"]
    assert _errors({**_trace(PROFILE), member: "x"})
