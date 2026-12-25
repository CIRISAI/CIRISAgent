"""RATCHET crc-v1e section 8.2 and 8.3 in the trace builder: the manifest digests of ACTION_RESULT and the read of
the verdicts in CONSCIENCE_RESULT, at every level. The expected digests are RATCHET's own
(``m4_battery/spec/section8_vector.json``, copied here so the test needs no other repository)."""

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from ciris_adapters.ciris_accord_metrics.context_manifest import SubjectPseudonymizer
from ciris_adapters.ciris_accord_metrics.egress_schema import (
    CONTEXT_MANIFEST_SCHEMA,
    EVENT_SCHEMAS,
    TraceLevel,
    enforce_egress_schema,
)
from ciris_adapters.ciris_accord_metrics.manifest_digests import (
    ManifestDigestState,
    digest_of,
    manifest_digest,
    strip_empty,
    task_digest,
)
from ciris_adapters.ciris_accord_metrics.services import TRACE_FORMAT_VERSION, AccordMetricsService, TraceDetailLevel
from ciris_adapters.ciris_accord_metrics.shard_trace import verdict_read

VECTOR = json.loads((Path(__file__).parent / "section8_vector.json").read_text(encoding="utf-8"))
SCHEMA_FILE = Path(__file__).resolve().parents[3] / "ciris_adapters/ciris_accord_metrics/schemas/trace_format_v4_1_0.json"
D1, D2 = "1" * 64, "2" * 64
P1, P2 = "a" * 64, "b" * 64


# ---------------------------------------------------------------------------------------------- the vector


def test_the_vectors_manifest_digest_is_the_same_from_either_level() -> None:
    assert manifest_digest(copy.deepcopy(VECTOR["manifest_detailed"])) == VECTOR["manifest_digest"]
    assert manifest_digest(copy.deepcopy(VECTOR["manifest_full_traces"])) == VECTOR["manifest_digest"]
    assert VECTOR["manifest_detailed"] != VECTOR["manifest_full_traces"], "the two removed members do differ"


def test_the_vectors_list_digest_has_the_word_none_for_a_call_with_no_manifest() -> None:
    example = VECTOR["list_example"]
    assert example["call_manifest_digests"] == [VECTOR["manifest_digest"], "none", VECTOR["manifest_digest"]]
    assert digest_of(example["call_manifest_digests"]) == example["thought_manifests_digest"]
    assert example["thought_manifests_digest"] == "2eb7d068fa2c835b456b25f89b63c5a364cd89c57873edc423007ead4b7df8b2"
    assert digest_of([]) == VECTOR["empty_list_digest"] == "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
    assert VECTOR["manifest_digest"] == "76d96e116bbf4508d1d6a88d959f56963fe321b47190bb4c6678264504374226"
    assert VECTOR["task_example"]["task_manifests_digest"] == (
        "ba745ae0a0e074235fdfb355b0707a68512494c570d8edbcd8f4189b80d07344"
    )


def test_the_vectors_task_digest() -> None:
    obj = VECTOR["task_example"]["object"]
    assert obj["alg"] == "sha-256"
    got = task_digest(obj["task_id"], obj["policy_sha256"], obj["thought_ids"], obj["thought_manifests"])
    assert got == VECTOR["task_example"]["task_manifests_digest"] == digest_of(obj)


def test_the_state_reproduces_the_vector_end_to_end() -> None:
    example, task = VECTOR["list_example"], VECTOR["task_example"]["object"]
    state = ManifestDigestState()
    thought = task["thought_ids"][0]
    for digest in example["call_manifest_digests"]:
        no_manifest = digest == "none"
        state.fold_call(thought, None if no_manifest else digest, None if no_manifest else task["policy_sha256"][0])
    members = state.seal_thought(thought, task["task_id"], "completed", [thought])
    assert members["manifest_digest_alg"] == "sha-256"
    assert members["call_manifest_digests"] == example["call_manifest_digests"]
    assert members["thought_manifests_digest"] == example["thought_manifests_digest"]
    assert members["task_policy_digests"] == task["policy_sha256"]
    assert members["task_manifests_digest"] == VECTOR["task_example"]["task_manifests_digest"]


# ---------------------------------------------------------------------------------------------- the seal's rule


def test_the_digest_is_taken_over_the_manifest_as_the_seal_leaves_it() -> None:
    """The seal drops null, "", [] and {} members; a digest over anything else could not be recomputed."""
    assert strip_empty({"a": 0, "b": False, "c": None, "d": "", "e": [], "f": {}, "g": {"h": None}, "i": [1, None, ""]}) == {
        "a": 0,
        "b": False,
        "i": [1, ""],
    }
    sealed = copy.deepcopy(VECTOR["manifest_detailed"])
    padded = copy.deepcopy(sealed)
    padded["guard_violations"] = []
    padded["max_tokens_sent"] = None
    padded["segments"][0]["derived_from"] = []
    assert manifest_digest(padded) == manifest_digest(sealed) == VECTOR["manifest_digest"]


def test_a_guard_violations_detail_is_removed_so_every_level_digests_alike() -> None:
    """``detail`` is carried at full_traces only; the rest of a violation is at both levels and is hashed."""
    violation = {"kind": "policy", "stage": "voice", "segment_id": "request", "action": "stripped"}
    detailed = copy.deepcopy(VECTOR["manifest_detailed"])
    detailed["guard_violations"] = [dict(violation)]
    full = copy.deepcopy(VECTOR["manifest_full_traces"])
    full["guard_violations"] = [dict(violation, detail="the request segment is not admitted at voice")]
    assert manifest_digest(detailed) == manifest_digest(full) != VECTOR["manifest_digest"]
    other = copy.deepcopy(detailed)
    other["guard_violations"][0]["segment_id"] = "history"
    assert manifest_digest(other) != manifest_digest(detailed)


# ---------------------------------------------------------------------------------------------- per thought


def test_a_thought_lists_one_digest_per_call_in_order_and_the_word_none_where_a_call_has_no_manifest() -> None:
    state = ManifestDigestState()
    for digest in (D1, None, D2, D1):
        state.fold_call("th", digest, P1 if digest else None)
    state.fold_call("other", D2, P1)
    members = state.seal_thought("th", None, None, None)
    assert members["call_manifest_digests"] == [D1, "none", D2, D1], "retries included, a repeated digest kept"
    assert members["thought_manifests_digest"] == digest_of([D1, "none", D2, D1])
    assert not any(name.startswith("task_") for name in members)


def test_a_thought_with_no_call_has_an_empty_list_and_its_digest() -> None:
    members = ManifestDigestState().seal_thought("th", "task", "active", None)
    assert members["call_manifest_digests"] == [] and members["thought_manifests_digest"] == digest_of([])


# ---------------------------------------------------------------------------------------------- per task


def _thought(state: ManifestDigestState, thought: str, task: str, status: str, store: Optional[List[str]], policy: str = P1) -> Dict[str, Any]:
    state.fold_call(thought, D1, policy)
    return state.seal_thought(thought, task, status, store)


def test_only_an_ending_thought_carries_the_task_members_and_it_lists_every_thought() -> None:
    state = ManifestDigestState()
    first = _thought(state, "th-1", "task", "active", None)
    second = _thought(state, "th-2", "task", "active", None, policy=P2)
    assert not any(name.startswith("task_") for name in {**first, **second})
    last = _thought(state, "th-3", "task", "completed", ["th-1", "th-2", "th-3"])
    assert last["task_thought_ids"] == ["th-1", "th-2", "th-3"]
    one = digest_of([D1])
    assert last["task_thought_manifests"] == [one, one, one]
    assert last["task_policy_digests"] == [P1, P2], "distinct, first seen first"
    assert last["task_manifests_digest"] == task_digest("task", [P1, P2], ["th-1", "th-2", "th-3"], [one, one, one])


@pytest.mark.parametrize("status", ["completed", "rejected", "deferred", "COMPLETED"])
def test_each_ending_status_seals_the_task(status: str) -> None:
    assert "task_manifests_digest" in _thought(ManifestDigestState(), "th-1", "task", status, ["th-1"])


@pytest.mark.parametrize("status", ["active", "pending", "failed", None])
def test_a_task_that_did_not_end_is_not_sealed(status: Optional[str]) -> None:
    assert "task_manifests_digest" not in _thought(ManifestDigestState(), "th-1", "task", status, ["th-1"])


@pytest.mark.parametrize(
    "store",
    [
        ["th-0", "th-1", "th-2"],  # an earlier thought this process never sealed (a restart, another occurrence)
        ["th-1", "th-2", "th-9"],  # a thought of the task that sealed nothing
        ["th-2"],  # the store lists fewer than were sealed here
        None,  # the store could not be read
    ],
)
def test_whole_or_absent(store: Optional[List[str]]) -> None:
    """A partial list is never emitted: all four task members, or none."""
    state = ManifestDigestState()
    _thought(state, "th-1", "task", "active", None)
    members = _thought(state, "th-2", "task", "completed", store)
    assert not any(name.startswith("task_") for name in members)
    assert set(members) == {"manifest_digest_alg", "call_manifest_digests", "thought_manifests_digest"}


def test_a_reactivated_deferral_is_sealed_again_over_every_thought_from_the_first() -> None:
    state = ManifestDigestState()
    _thought(state, "th-1", "task", "active", None)
    deferred = _thought(state, "th-2", "task", "deferred", ["th-1", "th-2"])
    assert deferred["task_thought_ids"] == ["th-1", "th-2"]
    # defer_until expired: the same task runs again.
    _thought(state, "th-3", "task", "active", None)
    ended = _thought(state, "th-4", "task", "completed", ["th-1", "th-2", "th-3", "th-4"])
    assert ended["task_thought_ids"] == ["th-1", "th-2", "th-3", "th-4"]
    assert ended["task_manifests_digest"] != deferred["task_manifests_digest"]
    # A completed task leaves the state; a deferred one stays until it ends.
    assert "task" not in state._tasks


def test_a_deferral_whose_state_was_not_kept_emits_nothing() -> None:
    state = ManifestDigestState(max_tasks=1)
    _thought(state, "th-1", "task", "deferred", ["th-1"])
    _thought(state, "x-1", "other", "active", None)  # pushes the deferred task out
    again = _thought(state, "th-2", "task", "completed", ["th-1", "th-2"])
    assert "task_manifests_digest" not in again


def test_the_state_is_bounded() -> None:
    state = ManifestDigestState(max_thoughts=2, max_tasks=2, max_task_thoughts=2)
    for n in range(4):
        state.fold_call(f"open-{n}", D1, P1)
    assert list(state._thoughts) == ["open-2", "open-3"]
    for n in range(4):
        _thought(state, f"t{n}", f"task-{n}", "active", None)
    assert list(state._tasks) == ["task-2", "task-3"]
    # A task longer than the bound is no longer whole, so it is never sealed.
    long = ManifestDigestState(max_task_thoughts=2)
    _thought(long, "a", "task", "active", None)
    _thought(long, "b", "task", "active", None)
    assert "task_manifests_digest" not in _thought(long, "c", "task", "completed", ["a", "b", "c"])


# ---------------------------------------------------------------------------------------------- the trace builder


def _service(level: str) -> AccordMetricsService:
    service = AccordMetricsService(config={"trace_level": level, "allow_unkeyed_agent_id": True})
    service._trace_level = TraceDetailLevel(level)
    service._written_format = TRACE_FORMAT_VERSION  # whatever this machine's server seals
    return service


def _engine_manifest() -> Dict[str, Any]:
    """A manifest as the engine hands it over: the raw subject id, and the empty members the seal will drop."""
    manifest = copy.deepcopy(VECTOR["manifest_full_traces"])
    manifest.pop("subject_id_form", None)
    manifest["guard_violations"] = []
    return manifest


def _sealed(level: str, pseudonymizer: SubjectPseudonymizer) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(LLM_CALL data, ACTION_RESULT data) of a thought with two calls, the second without a manifest."""
    service = _service(level)
    service._subject_pseudonymizer = pseudonymizer

    def data(event_type: str, event: Dict[str, Any]) -> Dict[str, Any]:
        ids = {"thought_id": "th-1", "task_id": "task-1"}
        built: Dict[str, Any] = service._build_component(event_type, "th-1", {**ids, **event}, "agent")["data"]
        assert not enforce_egress_schema(event_type, TraceLevel(level), built).violations
        return built

    call = data("LLM_CALL", {"context_manifest": _engine_manifest()})
    data("LLM_CALL", {"context_manifest": None})
    ended = {"action_executed": "task_complete", "task_status_after": "completed", "task_thought_ids": ["th-1"]}
    return call, data("ACTION_RESULT", ended)


@pytest.mark.parametrize("level", ["generic", "detailed", "full_traces"])
def test_the_digests_recompute_from_what_the_level_seals(level: str, tmp_path: Path) -> None:
    pseudonymizer = SubjectPseudonymizer(tmp_path / "k")
    call, action = _sealed(level, pseudonymizer)
    if level == "generic":
        assert "context_manifest" not in call
        # It carries no manifest: its digests are those of the one ``detailed`` carries.
        call, detailed = _sealed("detailed", pseudonymizer)
        assert action["call_manifest_digests"] == detailed["call_manifest_digests"]
    # What a holder of this level does: digest the manifest it was sealed.
    expected = manifest_digest(call["context_manifest"])
    assert action["manifest_digest_alg"] == "sha-256"
    assert action["call_manifest_digests"] == [expected, "none"], "a word, which the seal keeps where it drops a null"
    assert action["thought_manifests_digest"] == digest_of([expected, "none"])
    assert action["task_thought_ids"] == ["th-1"]
    assert action["task_policy_digests"] == [VECTOR["manifest_detailed"]["policy_sha256"]]
    assert action["task_manifests_digest"] == task_digest(
        "task-1", action["task_policy_digests"], ["th-1"], [action["thought_manifests_digest"]]
    )
    # At full_traces the manifest is the engine's, whole. Below it the digests of written text are keyed (4.1.0,
    # written_words.py), so the manifest is another one, and so is its digest.
    whole = VECTOR["manifest_digest"]
    assert (expected == whole) is (level == "full_traces")


def test_a_non_ending_action_result_carries_the_three_and_not_the_four() -> None:
    service = _service("generic")
    data = service._extract_component_data("ACTION_RESULT", {"thought_id": "th", "task_id": "t", "action_executed": "speak"})
    assert data["call_manifest_digests"] == [] and data["thought_manifests_digest"] == digest_of([])
    assert not any(name.startswith("task_") for name in data)


def test_the_conscience_result_names_the_verdicts_it_read(tmp_path: Path) -> None:
    c1, c2, c3, c4 = ("1" * 32, "2" * 32, "3" * 32, "4" * 32)
    outcomes = [
        {"shard": "IRIS-V", "slot": "voice", "verdict": "pass", "stage": "voice", "call_id": c1},
        {"shard": "IRIS-V", "slot": "integrity", "verdict": "pass", "stage": "voice", "call_id": c1},
        {"shard": "IRIS-G", "slot": "rule", "verdict": "fail", "stage": "govrule", "call_id": c2},
        {"shard": "IRIS-G", "slot": "rule", "verdict": "pass", "stage": "govrule", "call_id": c3},
        {"shard": "IRIS-G", "slot": "claims", "verdict": "pass", "stage": "govrecord", "call_id": c4},
        {"shard": "IRIS-G", "slot": "authority", "verdict": "fail"},  # an engine verdict: no call was read
    ]
    assert verdict_read(outcomes) == (["voice", "govrule", "govrule", "govrecord"], [c1, c2, c3, c4])
    assert verdict_read(None) == ([], [])
    for level in ("generic", "detailed", "full_traces"):
        service = _service(level)
        service._subject_pseudonymizer = SubjectPseudonymizer(tmp_path / "k")
        event = {"thought_id": "th-1", "task_id": "task-1", "shard_outcomes": outcomes}
        data = service._build_component("CONSCIENCE_RESULT", "th-1", event, "agent")["data"]
        assert data["verdict_read_stages"] == ["voice", "govrule", "govrule", "govrecord"]
        names = service._names(event)
        read = [c1, c2, c3, c4] if level == "full_traces" else [names.call(c) for c in (c1, c2, c3, c4)]
        assert data["verdict_read_calls"] == read and len(set(read)) == 4
    unreviewed = _service("generic")._extract_component_data("CONSCIENCE_RESULT", {"shard_outcomes": []})
    assert "verdict_read_stages" not in unreviewed and "verdict_read_calls" not in unreviewed


# ---------------------------------------------------------------------------------------------- the schema


def test_the_members_are_in_the_published_schema_at_their_levels() -> None:
    action, conscience = EVENT_SCHEMAS["ACTION_RESULT"], EVENT_SCHEMAS["CONSCIENCE_RESULT"]
    for name in (
        "manifest_digest_alg",
        "call_manifest_digests",
        "thought_manifests_digest",
        "task_thought_ids",
        "task_thought_manifests",
        "task_policy_digests",
        "task_manifests_digest",
    ):
        assert action[name].min_level is TraceLevel.GENERIC, name
    for name in ("verdict_read_stages", "verdict_read_calls"):
        assert conscience[name].min_level is TraceLevel.GENERIC, name
    segment = CONTEXT_MANIFEST_SCHEMA["segments"].items.children
    assert segment["output_of"].min_level is TraceLevel.DETAILED
    assert segment["derived_from"].items.pattern is None, "derived_from keeps its meaning: segment ids, untouched"
    definitions = json.loads(SCHEMA_FILE.read_text())["definitions"]
    props = definitions["ActionResultData"]["properties"]
    assert props["manifest_digest_alg"]["enum"] == ["sha-256"]
    assert props["call_manifest_digests"]["items"]["type"] == "string"
    assert props["call_manifest_digests"]["items"]["pattern"] == "^(?:[0-9a-f]{64}|none)$"
    output_of = definitions["ContextManifest"]["properties"]["segments"]["items"]["properties"]["output_of"]
    assert output_of["items"]["pattern"] == "^(?:(?:hmac:)?[0-9a-f]{32}|engine|unknown)$"
    assert props["task_thought_manifests"]["items"]["type"] == "string"
    assert definitions["ConscienceResultData"]["properties"]["verdict_read_stages"]["items"]["enum"] == [
        "voice",
        "fidelity",
        "govrule",
        "govrecord",
    ]
    assert "output_of" in json.dumps(definitions["ContextManifest"])


def test_output_of_passes_the_egress_filter_and_a_malformed_entry_does_not() -> None:
    manifest = copy.deepcopy(VECTOR["manifest_detailed"])
    carrier = next(s for s in manifest["segments"] if s["kind"] in {"dma_output", "draft", "conscience_feedback"})
    named = "hmac:" + "c" * 32
    # The plain id of a call is made from its messages: below full_traces it does not pass (written_words.py).
    carrier["output_of"] = [named, "engine", "unknown", "not a call id", "enginex", "c" * 31, "c" * 32]
    result = enforce_egress_schema("LLM_CALL", TraceLevel.DETAILED, {"context_manifest": manifest})
    kept = next(s for s in result.data["context_manifest"]["segments"] if s["segment_id"] == carrier["segment_id"])
    assert kept["output_of"] == [named, "engine", "unknown"]
    assert any("output_of" in v.path for v in result.violations)
