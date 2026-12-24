"""Below full_traces a trace carries no plain digest of what people or the agent wrote; published texts keep theirs.

In format 4.1.0 a keyed one stands in its place, in 4.0.0 none (written_words.py)."""

import copy
import hashlib
import hmac
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Set, Tuple
from unittest.mock import patch

import pytest

from ciris_adapters.ciris_accord_metrics.context_manifest import SubjectPseudonymizer, trace_context_manifest
from ciris_adapters.ciris_accord_metrics.egress_schema import (
    EVENT_SCHEMAS,
    FieldSpec,
    Keyed,
    TraceLevel,
    ViolationKind,
    enforce_egress_schema,
)
from ciris_adapters.ciris_accord_metrics.manifest_digests import manifest_digest
from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService, TraceDetailLevel
from ciris_adapters.ciris_accord_metrics.written_words import (
    DIGESTS_OF_A_SEGMENT,
    DIGESTS_OF_ACTS,
    PUBLISHED_KINDS,
    Names,
    is_published,
    shape_manifest,
)
from ciris_engine.schemas.context.prompt_provenance import PromptStage, RuleProvenance, SegmentKind

MESSAGE = "yes"
CALL, EARLIER = "c" * 32, "e" * 32


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _segment(kind: str, text: str, **members: Any) -> Dict[str, Any]:
    return {"segment_id": kind, "kind": kind, "sha256": _sha(text), "span_start": 0, "span_end": len(text), **members}


#: One call that was shown every kind of text: the digests a reader needs, and the ones nobody may have.
MANIFEST: Dict[str, Any] = {
    "call_id": CALL,
    "task_id": "task-1",
    "thought_id": "th-1",
    "stage": "fidelity",
    "policy_sha256": _sha("policy"),
    "messages_sha256": _sha("everything the call was sent"),
    "segments": [
        *(_segment(kind, f"published {kind}") for kind in sorted(PUBLISHED_KINDS)),
        _segment("rule", "a standing rule", segment_id="rule:amendment", provenance="amendment")
        | {"authz": {"grant_id": "amend-1", "approved_sha256": _sha("approved"), "text_sha256": _sha("the rule")}},
        _segment("rule", "yes, tell them", segment_id="rule:wa_grant", provenance="signed_guidance"),
        _segment("stage_instruction", "approval: yes", segment_id="instr:wa_approval"),
        _segment("request", MESSAGE),
        _segment("request", "[stub]", segment_id="request:stub", form="stub")
        | {"withheld_sha256": _sha(MESSAGE), "stub": {"kind": "request", "digest": _sha(MESSAGE)[:12], "size": "tiny"}},
        *(_segment(kind, MESSAGE) for kind in ("history", "sender_identity", "display_name", "action_record")),
        _segment("tool_output", MESSAGE),
        _segment("draft", "the answer", output_of=[EARLIER]),
        _segment("dma_output", "a reading", output_of=["engine", EARLIER]),
        _segment("a_kind_added_later", MESSAGE),
        _segment("guidance", MESSAGE, segment_id="made_of_another", derived_from=["request"]),
    ],
}
ACT = _sha('{"action":"speak","parameters":{"content":"ok"}}')
EVENTS: Dict[str, Dict[str, Any]] = {
    "THOUGHT_START": {"channel_id": "api_wa-user-42", "identity_profile_sha256": _sha("profile")},
    "ASPDMA_RESULT": {"selected_action": "speak", "selected_action_sha256": ACT},
    "VERB_SECOND_PASS_RESULT": {"verb": "speak", "final_action_sha256": ACT},
    "CONSCIENCE_RESULT": {
        "judged_action_sha256": ACT,
        "final_action_sha256": ACT,
        "shard_outcomes": [{"stage": "fidelity", "call_id": CALL}],
    },
    "ACTION_RESULT": {
        "executed_action_sha256": ACT,
        "effect_refs": [{"kind": "message", "id": "m-1", "handed_sha256": _sha("ok")}],
        "audit_entry_hash": _sha("an audit entry"),
    },
    "LLM_CALL": {"model": "m", "prompt_hash": MANIFEST["messages_sha256"], "context_manifest": MANIFEST},
}


def _service(level: str) -> AccordMetricsService:
    service = AccordMetricsService({"trace_level": "generic"})
    service._trace_level = TraceDetailLevel(level)  # as it is: without a scrubber, full_traces starts as detailed
    return service


@pytest.fixture
def traced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The data of every event of one thought, as this level signs it."""
    pseudonymizer = SubjectPseudonymizer(tmp_path / "k")

    def build(level: str, run_kind: str = "production", fmt: str = "4.1.0") -> Dict[str, Dict[str, Any]]:
        service = _service(level)
        service._written_format = fmt
        service._subject_pseudonymizer = pseudonymizer
        monkeypatch.setattr(service, "_run_kind", lambda: run_kind)
        base = {"thought_id": "th-1", "task_id": "task-1", "timestamp": "2026-12-24T00:00:00+00:00"}
        order = [
            "THOUGHT_START",
            "LLM_CALL",
            "ASPDMA_RESULT",
            "VERB_SECOND_PASS_RESULT",
            "CONSCIENCE_RESULT",
            "ACTION_RESULT",
        ]
        return {
            name: service._build_component(name, "th-1", copy.deepcopy({**base, **EVENTS[name]}), "agent")["data"]
            for name in order
        }

    return build


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for member in value.values():
            yield from _strings(member)
    elif isinstance(value, list):
        for member in value:
            yield from _strings(member)
    elif isinstance(value, str):
        yield value


_WRITTEN = [
    ACT,
    MANIFEST["messages_sha256"],
    *(_sha(t) for t in (MESSAGE, "ok", "the answer", "a reading", "yes, tell them", "approval: yes", "[stub]")),
    _sha(MESSAGE)[:12],
    CALL,
    EARLIER,
    "api_wa-user-42",
]


@pytest.mark.parametrize("fmt", ["4.0.0", "4.1.0"])
@pytest.mark.parametrize("level", ["generic", "detailed"])
def test_nothing_that_can_be_checked_against_a_guess_leaves(traced: Any, level: str, fmt: str) -> None:
    text = "\n".join(_strings(traced(level, fmt=fmt)))
    assert [secret for secret in _WRITTEN if secret in text] == []


def _keyed(key: bytes, plain: str) -> str:
    """The published rule, written out: what whoever is given a task's key and its words computes."""
    return "hmac:" + hmac.new(key, plain.encode("ascii"), hashlib.sha256).hexdigest()


def test_with_the_key_of_the_task_and_the_words_every_keyed_digest_can_be_checked(traced: Any) -> None:
    """The key is in the full trace of the same task; every level says the same of the same text."""
    detailed, full = traced("detailed"), traced("full_traces")
    key = bytes.fromhex(full["ACTION_RESULT"]["digest_key"])
    checked = 0
    for name, event in detailed.items():
        for member in DIGESTS_OF_ACTS & set(event):
            assert event[member] == _keyed(key, full[name][member])
            checked += 1
    assert detailed["ACTION_RESULT"]["effect_refs"][0]["handed_sha256"] == _keyed(key, _sha("ok"))
    manifest, whole = (data["LLM_CALL"]["context_manifest"] for data in (detailed, full))
    assert manifest["messages_sha256"] == _keyed(key, whole["messages_sha256"])
    assert manifest["call_id"] == _keyed(key, f"call|{CALL}")[: len("hmac:") + 32]
    for segment, plain in zip(manifest["segments"], whole["segments"]):
        for member in DIGESTS_OF_A_SEGMENT & set(plain):
            expected = plain[member] if is_published(plain) else _keyed(key, plain[member])
            assert segment[member] == expected, segment["segment_id"]
            checked += 1
    assert checked >= 20
    assert "digest_key" not in "".join(map(str, detailed.values())) and "digest_key" not in str(traced("generic"))


def test_an_action_can_be_followed_from_its_selection_to_its_dispatch(traced: Any) -> None:
    data = traced("detailed")
    stages = {event[member] for event in data.values() for member in DIGESTS_OF_ACTS & set(event)}
    assert len(stages) == 1 and re.fullmatch("hmac:[0-9a-f]{64}", stages.pop())


def test_4_0_0_says_sha256_of_them_so_there_they_are_absent(traced: Any) -> None:
    """As agent 3.1.2 wrote it, where this process's server does not know 4.1.0 yet."""
    data = traced("detailed", fmt="4.0.0")
    assert not {*DIGESTS_OF_ACTS, "model_location", "digest_key"} & {name for event in data.values() for name in event}
    manifest = data["LLM_CALL"]["context_manifest"]
    assert "messages_sha256" not in manifest
    assert all(is_published(s) for s in manifest["segments"] if "sha256" in s or "withheld_sha256" in s)
    assert "digest_key" not in traced("full_traces", fmt="4.0.0")["ACTION_RESULT"]
    assert traced("generic")["LLM_CALL"]["model_location"] == "hosted"


def test_the_published_texts_can_still_be_checked(traced: Any) -> None:
    manifest = traced("detailed", fmt="4.0.0")["LLM_CALL"]["context_manifest"]
    digests = {segment["segment_id"]: segment.get("sha256") for segment in manifest["segments"]}
    assert {kind: digests[kind] for kind in PUBLISHED_KINDS} == {
        kind: _sha(f"published {kind}") for kind in PUBLISHED_KINDS
    }
    assert digests["rule:amendment"] == _sha("a standing rule")
    assert manifest["segments"][len(PUBLISHED_KINDS)]["authz"]["text_sha256"] == _sha("the rule")
    assert manifest["policy_sha256"] == _sha("policy")
    without = {name for name, digest in digests.items() if digest is None}
    assert without == {
        *("rule:wa_grant", "instr:wa_approval", "request", "request:stub", "history", "sender_identity"),
        *(
            "display_name",
            "action_record",
            "tool_output",
            "draft",
            "dma_output",
            "a_kind_added_later",
            "made_of_another",
        ),
    }
    assert traced("detailed")["THOUGHT_START"]["identity_profile_sha256"] == _sha("profile")


def test_at_full_traces_everything_is_as_it_was(traced: Any) -> None:
    full = traced("full_traces")
    text = "\n".join(_strings(full))
    assert [secret for secret in _WRITTEN if secret not in text] == []
    assert full["LLM_CALL"]["context_manifest"]["segments"] == MANIFEST["segments"]
    assert full["CONSCIENCE_RESULT"]["verdict_read_calls"] == [CALL]


@pytest.mark.parametrize("level", ["generic", "detailed", "full_traces"])
def test_a_call_can_be_followed_through_the_trace(traced: Any, level: str) -> None:
    """One name for a call wherever a trace names it: its manifest, what it wrote, and the verdict read from it."""
    data = traced(level)
    (read,) = data["CONSCIENCE_RESULT"]["verdict_read_calls"]
    assert read == CALL if level == "full_traces" else re.fullmatch("hmac:[0-9a-f]{32}", read)
    if level != "generic":
        manifest = data["LLM_CALL"]["context_manifest"]
        assert manifest["call_id"] == read
        writers = [s["output_of"] for s in manifest["segments"] if "output_of" in s]
        assert writers[1] == ["engine", writers[0][0]] and writers[0][0] != read


@pytest.mark.parametrize("level", ["detailed", "full_traces"])
def test_whoever_holds_the_trace_can_recompute_the_digest_of_its_manifest(traced: Any, level: str) -> None:
    data = traced(level)
    assert data["ACTION_RESULT"]["call_manifest_digests"] == [manifest_digest(data["LLM_CALL"]["context_manifest"])]


def test_generic_names_the_manifest_detailed_would_carry(traced: Any) -> None:
    member = "call_manifest_digests"
    assert traced("generic")["ACTION_RESULT"][member] == traced("detailed")["ACTION_RESULT"][member]


def test_a_test_run_still_says_which_question_it_answers(traced: Any) -> None:
    assert traced("detailed", "battery")["THOUGHT_START"]["channel_id"] == "api_wa-user-42"
    assert re.fullmatch("hmac:[0-9a-f]{32}", traced("detailed")["THOUGHT_START"]["channel_id"])
    assert "prompt_hash" not in traced("detailed", "battery")["LLM_CALL"], "its words are withheld all the same"


def test_without_the_secret_the_names_are_left_out(traced: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SubjectPseudonymizer, "key", lambda self: None)
    data = traced("detailed")
    assert not DIGESTS_OF_ACTS & {name for event in data.values() for name in event}
    assert "channel_id" not in data["THOUGHT_START"] and "call_id" not in data["LLM_CALL"]["context_manifest"]
    assert not {"verdict_read_calls", "verdict_read_stages"} & set(data["CONSCIENCE_RESULT"])
    assert [s["output_of"] for s in data["LLM_CALL"]["context_manifest"]["segments"] if "output_of" in s] == [
        ["unknown"],
        ["engine", "unknown"],
    ]


def test_another_task_and_another_agent_say_nothing_of_the_same_text(tmp_path: Path) -> None:
    ours = SubjectPseudonymizer(tmp_path / "a")
    one, again, later = (Names(ours, task, marked=True) for task in ("t1", "t1", "t2"))
    other = Names(SubjectPseudonymizer(tmp_path / "b"), "t1", marked=True)
    for name in ("digest", "call"):
        value = getattr(one, name)(CALL)
        assert value == getattr(again, name)(CALL)
        assert value not in {getattr(later, name)(CALL), getattr(other, name)(CALL)}
    assert one.room("api_x") == later.room("api_x") != other.room("api_x"), "a room is one room in all our traces"
    assert one.room("api_x") != ours.pseudonym("api_x"), "a room and a person are never named alike"


def test_a_cut_value_leaves_without_its_digest() -> None:
    def cut(level: str) -> Dict[str, Any]:
        (alteration,) = _service(level)._signed_data("SNAPSHOT_AND_CONTEXT", {"attestation_context": "m" * 4000})[
            "egress_alterations"
        ]
        assert alteration["kind"] == "truncated" and alteration["original_length"] == 4000
        return dict(alteration)

    assert "sha256" in cut("full_traces")
    assert "sha256" not in cut("detailed") and "sha256" not in cut("generic")


# ── a digest added to the format has to be put on one side or the other ─────────────────────────────────────────────

#: Digests that are not of anybody's words, and why.
_PLAIN = {
    "identity_profile_sha256": "the agent's profile",
    "profile_in_force_sha256": "the agent's profile",
    "accord_manifest_sha256": "a published manifest",
    "template_manifest_sha256": "a published manifest",
    "reasoning_manifest_sha256": "a published manifest",
    "policy_sha256": "the context policy",
    "task_policy_digests": "the context policy",
    "manifest_digest_alg": "the name of the algorithm",
    "call_manifest_digests": "taken over the manifest as the level carries it",
    "thought_manifests_digest": "taken over the manifest as the level carries it",
    "task_thought_manifests": "taken over the manifest as the level carries it",
    "task_manifests_digest": "taken over the manifest as the level carries it",
    "audit_entry_hash": "an audit entry, which holds a random value no trace has (test_audit_chain_seal.py)",
    "row_hash": "a row of the audit log, the same; nothing fills it",
}
#: What the format says is made under a key, and what the builder replaces. A member that is on one list only is
#: either dropped by the filter or, for the two that depend on what is beside them, plain.
_KEYED = {
    Keyed.ALWAYS: {
        *DIGESTS_OF_ACTS,
        *("messages_sha256", "handed_sha256"),
        *("call_id", "output_of", "verdict_read_calls"),
    },
    Keyed.UNLESS_PUBLISHED: {*DIGESTS_OF_A_SEGMENT, "approved_sha256", "text_sha256"},
    Keyed.UNLESS_TEST_RUN: {"channel_id"},
}


def _members(children: Dict[str, FieldSpec]) -> Iterator[Tuple[str, FieldSpec]]:
    for name, spec in children.items():
        yield name, spec
        for inner in (spec, spec.items, spec.values):
            if inner is not None and inner.children:
                yield from _members(inner.children)


def test_every_digest_of_the_format_is_on_one_side() -> None:
    plain: Set[str] = set()
    keyed: Dict[Keyed, Set[str]] = {how: set() for how in Keyed}
    for fields in EVENT_SCHEMAS.values():
        for name, spec in _members(fields):
            value = spec.items or spec
            if value.keyed_below_full is not None:
                keyed[value.keyed_below_full].add(name)
            elif spec.min_level != TraceLevel.FULL_TRACES and (
                re.search(r"sha256|hash|digest", name) or "[0-9a-f]{64}" in (value.pattern or "")
            ):
                plain.add(name)
    assert plain == set(_PLAIN), "say whose text it is the digest of (written_words.py)"
    assert keyed == _KEYED


@pytest.mark.parametrize(
    "event,plain",
    [
        ("ASPDMA_RESULT", {"selected_action_sha256": _sha("yes")}),
        ("ACTION_RESULT", {"effect_refs": [{"kind": "message", "id": "m-1", "handed_sha256": _sha("yes")}]}),
        ("CONSCIENCE_RESULT", {"verdict_read_calls": [CALL]}),
        ("LLM_CALL", {"context_manifest": {"messages_sha256": _sha("yes"), "call_id": CALL}}),
    ],
)
def test_the_last_filter_lets_no_plain_one_out(event: str, plain: Dict[str, Any]) -> None:
    """Whatever the steps before it forget. It says that it dropped something, and not its digest."""
    assert not enforce_egress_schema(event, TraceLevel.FULL_TRACES, plain).violations
    below = enforce_egress_schema(event, TraceLevel.DETAILED, plain)
    assert below.violations and all(v.kind == ViolationKind.WRONG_TYPE for v in below.violations)
    assert not {CALL, _sha("yes")} & set(_strings(below.data))
    assert all("sha256" not in mark for mark in below.data["egress_alterations"])


def test_every_kind_of_segment_is_on_one_side() -> None:
    kinds = {kind.value for kind in SegmentKind}
    assert PUBLISHED_KINDS <= kinds
    written = {kind for kind in kinds if not is_published({"kind": kind, "segment_id": kind})}
    assert written == {
        *("request", "history", "sender_identity", "display_name", "action_record", "draft", "dma_output"),
        *("conscience_feedback", "tool_output", "rule", "wa_guidance"),
    }
    rules = {p.value for p in RuleProvenance if is_published({"kind": "rule", "provenance": p.value})}
    assert rules == {"amendment"}


def test_a_real_calls_manifest_has_no_digest_of_the_message_in_it(tmp_path: Path) -> None:
    """From the assembler itself, with a message, a history and a rule in one call."""
    from tests.ciris_adapters.ciris_accord_metrics.test_context_manifest_trace import real_manifest

    manifest = real_manifest()
    pseudonymizer = SubjectPseudonymizer(tmp_path / "k")
    shaped = trace_context_manifest(manifest, detailed=True, full=False, pseudonymizer=pseudonymizer)
    assert shaped is not None
    before = {s["segment_id"] for s in shaped["segments"] if s.get("sha256")}
    shape_manifest(shaped, Names(pseudonymizer, "t", marked=False))
    after = {s["segment_id"] for s in shaped["segments"] if s.get("sha256")}
    assert after < before
    assert all(is_published(s) for s in shaped["segments"] if s.get("sha256") or s.get("withheld_sha256"))
    assert "messages_sha256" not in shaped


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", list(PromptStage), ids=lambda s: s.value)
async def test_no_published_part_holds_anything_of_the_conversation(stage: PromptStage) -> None:
    """At every stage, from its real call site: a part whose digest stays names no person and no room and holds
    nothing that was written. A person's id is public, so the plain digest of a line that names it says whose request
    this was, beside the pseudonym that hides it."""
    from ciris_engine.logic.conscience import shard_prompts
    from tests.ciris_engine.logic.prompt_assembly.test_pipeline_position_segment import _built, _text

    person, room = "wa-user-0eve", "api_room_of_eve"
    received = patch.object(shard_prompts, "_received_message", return_value=(f"{person} (role OBSERVER)", room))
    calls = await _built(stage, received)
    assert calls
    for messages, manifest in calls:
        parts = []
        for record in manifest.model_dump(mode="json")["segments"]:
            text = _text(messages[record["message_index"]])[record["span_start"] : record["span_end"]]
            parts.append((record, text))
        published = [(record["segment_id"], text) for record, text in parts if is_published(record)]
        assert published
        named = {record["authn"]["subject_id"] for record, _ in parts if record.get("authn")} - {None}
        # Twenty characters: a shorter one may be a word that an instruction uses as its example, too.
        written = {text.strip() for record, text in parts if not is_published(record) and len(text.strip()) >= 20}
        secret = {person, room} | named | written
        assert [(name, words) for name, text in published for words in secret if words in text] == []


def test_the_line_that_names_whose_request_it_is_has_no_digest() -> None:
    line = {"kind": "stage_instruction", "segment_id": "instr:action_under_review"}
    assert not is_published(line)
    assert is_published({**line, "segment_id": "instr:system"})
