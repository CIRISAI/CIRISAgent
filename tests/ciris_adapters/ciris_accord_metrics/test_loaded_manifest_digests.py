"""The three manifest digests (RATCHET crc-v1e section 10; Eric 2026-12-05, generated at 3.0 without a check).

ACTION_RESULT carries the sha256 of the accord, template and reasoning manifests the agent loaded, at generic; each
call's context_manifest carries the reasoning one. The reasoning manifest must be the covered files on disk.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from ciris_adapters.ciris_accord_metrics.egress_schema import EVENT_SCHEMAS, TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel
from ciris_engine.logic.utils import loaded_manifests
from ciris_engine.logic.utils.loaded_manifests import LoadedManifestDigests, loaded_manifest_digests

ROOT = Path(__file__).resolve().parents[3]
SEED = ROOT / "ciris_engine/data/seed"
SCHEMA_FILE = ROOT / "ciris_adapters/ciris_accord_metrics/schemas/trace_format_v4_0_0.json"
MEMBERS = ("accord_manifest_sha256", "template_manifest_sha256", "reasoning_manifest_sha256")


def _sha(name: str) -> str:
    return hashlib.sha256((SEED / name).read_bytes()).hexdigest()


def _action_result(level: TraceDetailLevel, egress: TraceLevel) -> Dict[str, Any]:
    service = AccordMetricsService(config={"trace_level": level.value, "allow_unkeyed_agent_id": True})
    service._trace_level = level
    data = service._extract_component_data("ACTION_RESULT", {"thought_id": "th-1", "action_executed": "speak"})
    result = enforce_egress_schema("ACTION_RESULT", egress, data)
    assert not result.violations, [v.model_dump() for v in result.violations]
    return dict(result.data)


def test_the_digests_are_the_shipped_manifest_files() -> None:
    digests = loaded_manifest_digests()
    assert digests.accord_manifest_sha256 == _sha("accord_manifest.json")
    assert digests.template_manifest_sha256 == _sha("pre-approved-templates.json")
    assert digests.reasoning_manifest_sha256 == _sha("reasoning_manifest.json")


@pytest.mark.parametrize(
    "level,egress",
    [(TraceDetailLevel.GENERIC, TraceLevel.GENERIC), (TraceDetailLevel.DETAILED, TraceLevel.DETAILED)],
)
def test_action_result_carries_all_three_at_every_level(level: TraceDetailLevel, egress: TraceLevel) -> None:
    data = _action_result(level, egress)
    assert {m: data[m] for m in MEMBERS} == loaded_manifest_digests().model_dump()


def test_an_unreadable_manifest_leaves_its_member_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the member is the file's digest, not a constant; no file, no member."""
    monkeypatch.setattr(
        loaded_manifests,
        "loaded_manifest_digests",
        lambda: LoadedManifestDigests(accord_manifest_sha256="a" * 64, template_manifest_sha256="b" * 64),
    )
    import ciris_adapters.ciris_accord_metrics.services as services

    monkeypatch.setattr(services, "loaded_manifest_digests", loaded_manifests.loaded_manifest_digests)
    data = _action_result(TraceDetailLevel.GENERIC, TraceLevel.GENERIC)
    assert data["accord_manifest_sha256"] == "a" * 64 and data["template_manifest_sha256"] == "b" * 64
    assert "reasoning_manifest_sha256" not in data


def test_the_schema_file_requires_them_at_generic() -> None:
    """Required (RATCHET 2026-12-05): a trace without one is a failed emit, refused at persist's door."""
    definitions = json.loads(SCHEMA_FILE.read_text())["definitions"]
    action = definitions["ActionResultData"]
    for member in MEMBERS:
        assert EVENT_SCHEMAS["ACTION_RESULT"][member].min_level is TraceLevel.GENERIC
        assert action["properties"][member]["pattern"] == "^[0-9a-f]{64}$"
        assert action["properties"][member]["x-ciris-min-level"] == "generic"
        assert member in action["required"]
    assert "reasoning_manifest_sha256" in definitions["ContextManifest"]["properties"]


def test_the_assembler_stamps_the_reasoning_digest_on_each_call() -> None:
    from ciris_engine.schemas.context.prompt_provenance import PromptManifest

    assert "reasoning_manifest_sha256" in PromptManifest.model_fields
    source = (ROOT / "ciris_engine/logic/prompt_assembly/assembler.py").read_text()
    assert "reasoning_manifest_sha256=loaded_manifest_digests().reasoning_manifest_sha256" in source


def test_the_reasoning_manifest_is_the_covered_files_on_disk() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools/dev/regen_reasoning_manifest.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    files = json.loads((SEED / "reasoning_manifest.json").read_text())["files"]
    assert len(files) == 297
    assert "data/context_policy.yaml" in files and "data/context_policy_ledger.json" in files


def _regen() -> Any:
    sys.path.insert(0, str(ROOT / "tools" / "dev"))
    import regen_reasoning_manifest

    return regen_reasoning_manifest


def test_a_strings_file_is_covered_by_the_keys_the_agent_reads_and_not_the_clients(tmp_path: Path) -> None:
    """The app's screens are CIRISClient's (Eric, 2026-12-07): a client string bump must not move this manifest."""
    regen = _regen()
    source = json.loads((ROOT / "ciris_engine/data/localized/en.json").read_text(encoding="utf-8"))
    path = tmp_path / "en.json"
    path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
    before = regen.agent_keys_sha256(path)

    source["mobile"]["a_screen_the_client_added"] = "New screen"
    source["nav"] = {**source.get("nav", {}), "another_client_key": "x"}
    path.write_text(json.dumps(source, ensure_ascii=False, indent=4), encoding="utf-8")
    assert regen.agent_keys_sha256(path) == before, "a client key or the file's layout moved the digest"

    source["conscience"]["a_string_the_agent_reads"] = "changed"
    path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
    assert regen.agent_keys_sha256(path) != before, "a conscience string changed and the digest did not"


def test_every_strings_file_entry_says_what_it_covers() -> None:
    files = json.loads((SEED / "reasoning_manifest.json").read_text())["files"]
    strings = {n: e for n, e in files.items() if e.get("covers") == "agent_keys"}
    assert len(strings) == 29 and all(n.startswith("data/localized/") and len(Path(n).stem) == 2 for n in strings)


def test_every_string_the_engine_can_read_is_in_the_covered_set() -> None:
    """The covered keys are check_client_strings.agent_reads; a string read from outside it would be unpinned."""
    _regen()
    from check_client_strings import agent_reads

    from ciris_engine.logic.utils.research_overrides import scan_reachable_string_keys

    outside = sorted(k for k in scan_reachable_string_keys() if not agent_reads(k))
    assert not outside, f"the engine reads strings the reasoning manifest does not cover: {outside}"


# ---- profile_in_force_sha256 (crc-v1e 10): the profile in force when the thought's context was gathered


def _snapshot(held: str, expected: Any, status: str = "verified") -> Dict[str, Any]:
    return {
        "agent_identity": {"profile": {"profile_digest": held, "expected_profile_digest": expected, "status": status}}
    }


def _feed(service: AccordMetricsService, thought_id: str, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    service._extract_component_data("SNAPSHOT_AND_CONTEXT", {"thought_id": thought_id, "system_snapshot": snapshot})
    data = service._extract_component_data("ACTION_RESULT", {"thought_id": thought_id, "action_executed": "speak"})
    result = enforce_egress_schema("ACTION_RESULT", TraceLevel.GENERIC, data)
    assert not result.violations, [v.model_dump() for v in result.violations]
    return dict(result.data)


def _generic() -> AccordMetricsService:
    service = AccordMetricsService(config={"trace_level": "generic", "allow_unkeyed_agent_id": True})
    service._trace_level = TraceDetailLevel.GENERIC
    return service


def test_the_profile_in_force_at_context_time_reaches_action_result() -> None:
    service = _generic()
    first = _feed(service, "th-a", _snapshot("e" * 64, "e" * 64))
    assert first["profile_in_force_sha256"] == "e" * 64 and first["profile_in_force_status"] == "verified"
    # An amendment approved after th-a's context: th-b gathered the new profile, th-a's value does not move.
    service._extract_component_data("SNAPSHOT_AND_CONTEXT", {"thought_id": "th-c", "system_snapshot": _snapshot("f" * 64, "f" * 64)})
    assert _feed(service, "th-b", _snapshot("9" * 64, "9" * 64))["profile_in_force_sha256"] == "9" * 64


@pytest.mark.parametrize("expected,status", [(None, "unanchored"), (None, "contested"), ("0" * 64, "mismatch")])
def test_no_profile_in_force_leaves_the_member_off_and_the_status_says_why(expected: Any, status: str) -> None:
    """Negative control: unanchored, contested with no expected digest, or held text not matching its rows."""
    data = _feed(_generic(), "th-u", _snapshot("e" * 64, expected, status))
    assert "profile_in_force_sha256" not in data
    assert data["profile_in_force_status"] == status


def test_a_thought_with_no_profile_in_its_snapshot_is_not_loaded() -> None:
    assert _feed(_generic(), "th-n", {})["profile_in_force_status"] == "not_loaded"
    service = _generic()
    data = service._extract_component_data("ACTION_RESULT", {"thought_id": "th-no-context", "action_executed": "speak"})
    assert data["profile_in_force_status"] == "not_loaded" and "profile_in_force_sha256" not in data


def test_the_status_set_is_the_engines_and_not_loaded() -> None:
    from ciris_engine.schemas.infrastructure.identity_variance import IdentityProfileStatus

    allowed = set(EVENT_SCHEMAS["ACTION_RESULT"]["profile_in_force_status"].allowed or ())
    assert allowed == {s.value for s in IdentityProfileStatus} | {"not_loaded"}


def test_profile_in_force_is_generic_and_not_required() -> None:
    action = json.loads(SCHEMA_FILE.read_text())["definitions"]["ActionResultData"]
    assert action["properties"]["profile_in_force_sha256"]["x-ciris-min-level"] == "generic"
    assert "profile_in_force_sha256" not in action["required"]
    assert "profile_in_force_status" in action["required"]
    assert action["properties"]["profile_in_force_status"]["x-ciris-min-level"] == "generic"
