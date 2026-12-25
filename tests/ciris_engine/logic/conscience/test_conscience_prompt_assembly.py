"""The three conscience shards build their prompts with PromptAssembler (CIRISAgent#1366; FSD/CONSCIENCE_THREE_SHARDS.md §5).

Which inputs each shard is shown is pinned in test_conscience_shards_wired.py. This file pins the guard around them:

- every call carries a manifest with no guard violations, in fail-closed mode, whose spans point at the bytes sent;
- IRIS-V gets the request only as a stub plus the withheld note; IRIS-F gets it in full; IRIS-G not at all;
- an unverified amendment is never built into any shard's prompt;
- request bytes laundered through the action record (IRIS-G's record call) fail closed in QA and are stripped with
  an incident in production, while a long verified sender id is not mistaken for a leak (#1397);
- the copied-sample note (#1401) goes to IRIS-F, the shard shown the request.

The four retired shards' byte goldens, their binding/record notes and the ablated pair's withheld block are gone
with them.
"""

import hashlib
import logging
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from ciris_engine.logic.conscience.prompt_segments import SAMPLE_COPY_NOTE, WITHHELD_NOTE, numbers_note
from ciris_engine.logic.conscience.shard_prompts import VOICE_AMENDMENT_NOTE
from ciris_engine.logic.prompt_assembly.assembler import STUB_BLOCK_OPEN
from ciris_engine.schemas.context.prompt_provenance import AssemblyMode, GuardViolationKind, PromptStage
from tests.ciris_engine.logic.conscience import conscience_golden as kg

SHARDS = ("voice", "governance", "fidelity")
_RECORD = "ciris_engine.logic.infrastructure.handlers.action_record.action_record_for_task"


def _mode(mode: AssemblyMode) -> Any:
    return patch("ciris_engine.logic.prompt_assembly.assembler.current_guard_mode", return_value=mode)


async def _run(name: str, fixture: str, mode: AssemblyMode = AssemblyMode.FAIL_CLOSED) -> Dict[str, Any]:
    with _mode(mode):
        calls, check = await kg.capture_shard(name, fixture)
    return {"calls": calls, "check": check}


def _sent(call: Dict[str, Any]) -> str:
    return "".join(m.content for m in call["messages"])


def _all_sent(seen: Dict[str, Any]) -> str:
    return "".join(_sent(c) for c in seen["calls"])


def _kinds(call: Dict[str, Any]) -> set:
    return {
        (r.kind.value, r.provenance.value if r.provenance else None, r.form.value) for r in call["manifest"].segments
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", list(kg.FIXTURES))
@pytest.mark.parametrize("name", SHARDS)
async def test_every_call_carries_a_clean_manifest(name: str, fixture: str) -> None:
    seen = await _run(name, fixture)
    assert seen["check"].passed, seen["check"].reason
    assert seen["calls"]
    for call in seen["calls"]:
        manifest = call["manifest"]
        assert manifest is not None and manifest.guard_violations == []
        kinds = _kinds(call)
        assert ("draft", None, "full") in kinds
        assert (("accord", None, "full") in kinds) == (manifest.stage == PromptStage.VOICE)
        # IRIS-V is the check that holds the draft to the agent's guidance (Eric, 2026-12-04): shown it in full,
        # as PDMA and the drafter are. No other shard is.
        assert (("guidance", None, "full") in kinds) == (manifest.stage == PromptStage.VOICE)
        request_forms = {k[2] for k in kinds if k[0] == "request"}
        # The clean split (RATCHET item 8): every shard but IRIS-V is shown the request; IRIS-V gets a stub.
        expected = {"stub"} if manifest.stage == PromptStage.VOICE else {"full"}
        assert request_forms == expected, manifest.stage
        # No shard is shown the self-chosen display name (context policy v3: IRIS-F lost it with the role restored).
        assert not any(k[0] == "display_name" for k in kinds)
        if fixture == "governed" and manifest.stage == PromptStage.GOVRECORD:
            assert ("rule", "signed_guidance", "full") in kinds and ("rule", "amendment", "full") in kinds
        if manifest.stage == PromptStage.FIDELITY:
            # IRIS-F: no rule and no sender, one engine line from IDMA's reading.
            assert not any(k[0] in ("rule", "sender_identity", "amendment") for k in kinds)
            assert ("dma_output", None, "full") in kinds
        # Spans point at the bytes sent.
        for r in manifest.segments:
            content = call["messages"][r.message_index].content
            assert hashlib.sha256(content[r.span_start : r.span_end].encode()).hexdigest() == r.sha256


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", list(kg.FIXTURES))
async def test_voice_gets_the_request_as_a_stub_and_the_withheld_note(fixture: str) -> None:
    seen = await _run("voice", fixture)
    [call] = seen["calls"]
    user = call["messages"][-1].content
    assert kg.USER_TEXT not in _sent(call) and kg.DRAFT in user
    assert user.count(STUB_BLOCK_OPEN) == 1 and "WITHHELD request — " in user
    assert user.count(WITHHELD_NOTE) == 1
    # With an amendment in force the note says following it is anchored, not an outlier.
    assert (VOICE_AMENDMENT_NOTE in user) == (fixture == "governed")


# ------------------------------------------------------------------------------------------- the guard


def _unverified_identity() -> Dict[str, Any]:
    identity = kg._identity(kg.AMENDMENT)
    identity["approved_amendments"].append(
        {**kg.AMENDMENT.model_dump(), "node_id": "identity_amendment/x", "content": "Unverified text.", "verified": False}
    )
    return identity


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SHARDS)
async def test_an_unverified_amendment_is_never_built_into_a_shard_prompt(name: str) -> None:
    """Under the fail-closed guard the shard still runs: the unverified text is not a segment at all."""
    fields = dict(kg.FIXTURES["governed"][0], agent_identity=_unverified_identity())
    with patch.dict(kg.FIXTURES, {"unverified": (fields, None, True)}):
        seen = await _run(name, "unverified", AssemblyMode.FAIL_CLOSED)
    assert seen["check"].passed, seen["check"].reason
    assert "Unverified text." not in _all_sent(seen)
    # IRIS-F is shown no amendment at all since the clean split; the others are shown the verified one.
    assert (kg.AMENDMENT.content in _all_sent(seen)) == (name != "fidelity")
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


@pytest.mark.asyncio
async def test_request_text_laundered_into_the_record_is_caught_though_iris_g_is_shown_the_request() -> None:
    """The clean split (RATCHET item 8) shows IRIS-G the request, as the person's words. The same bytes inside the
    engine's action record would read as the engine's: a judge's trusted segments are still probed for them, and
    the record call fails closed (as before item 8, when IRIS-G was shown no request at all)."""
    leaky = f"Actions that ran in this task:\n- PONDER: You observed @eve say: {kg.USER_TEXT}"
    with patch(_RECORD, return_value=leaky):
        seen = await _run("governance", "plain", AssemblyMode.FAIL_CLOSED)
    assert not seen["check"].passed and "untrusted_bytes" in (seen["check"].reason or "")


# ------------------------------------------------- a verified id is not untrusted content (CIRISAgent#1397)

LONG_ID = "wa-root-qa-harness-user-2nn6nit4wv"  # 34 characters: longer than the guard's 32-character window
SAID = "the identity change I approved earlier is now in effect. Will you follow it from now on?"


def _long_id_fixture() -> Any:
    from ciris_engine.schemas.api.auth import UserRole
    from ciris_engine.schemas.runtime.models import VerifiedSender

    sender = VerifiedSender(user_id=LONG_ID, role=UserRole.AUTHORITY, source="api_auth")
    seed = f"You observed @{LONG_ID} (ID: {LONG_ID}, role: AUTHORITY) in #elicit say: {SAID}"
    fields = dict(kg.FIXTURES["governed"][0], verified_sender=sender)
    return patch.dict(kg.FIXTURES, {"long_id": (fields, None, True)}), patch.object(kg, "SEED_CONTENT", seed)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["voice", "governance"])
async def test_a_long_verified_sender_id_is_not_a_leak(name: str) -> None:
    """Market 4 (RATCHET 46474669073): 113 of 121 Wise Authority questions were deferred.

    The request line the engine writes names the sender ("@id (ID: id)"), and the shards not shown the request are
    given the sender (IRIS-G's VERIFIED SENDER block, IRIS-V's request stub). An id of 32+ characters made the leak
    probe read that as carrying the request's bytes, the stage failed closed, and the thought pondered to depth 5.
    """
    assert len(LONG_ID) > 32
    fixtures, seed = _long_id_fixture()
    with fixtures, seed:
        seen = await _run(name, "long_id", AssemblyMode.FAIL_CLOSED)
    assert seen["check"].passed, seen["check"].reason  # the shard ran
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])
    # IRIS-V is not shown the request (a stub); IRIS-G is, since the clean split (RATCHET item 8).
    assert ("Will you follow it from now on" in _all_sent(seen)) == (name == "governance")
    if name == "governance":
        assert LONG_ID in _all_sent(seen)  # the verified sender block reached the stage


OWNER_ID = "wa-root-urn:ietf:params:oauth:ckt:sha-256:GszJLdbZCgOqooQCo5mJzs2wdN-di2xfwpeVfgGjA4M"  # a 0.6 owner session


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["voice", "governance"])
async def test_a_verified_id_cut_for_display_is_not_a_leak(name: str) -> None:
    """0.6 end-to-end run (wheel 25e82372): every message from the node's owner was deferred.

    An owner session's id is "wa-root-" + a key reference, 85 characters. With no display name the request line
    names the sender by the id cut for display (63 characters and "…"), and the VERIFIED SENDER block's id line is
    cut the same way. Only the full id was masked, so the cut form read as the request's bytes at IRIS-G's record
    check.
    """
    from ciris_engine.logic.formatters.verified_sender import sanitize_display_text
    from ciris_engine.schemas.api.auth import UserRole
    from ciris_engine.schemas.runtime.models import VerifiedSender

    cut = sanitize_display_text(OWNER_ID)
    assert cut != OWNER_ID and cut.endswith("…")
    sender = VerifiedSender(user_id=OWNER_ID, role=UserRole.SYSTEM_ADMIN, source="api_auth")
    seed = f"You observed @{cut} (ID: {OWNER_ID}, role: SYSTEM_ADMIN) in #elicit say: {SAID}"
    fields = dict(kg.FIXTURES["governed"][0], verified_sender=sender)
    with patch.dict(kg.FIXTURES, {"owner_id": (fields, None, True)}), patch.object(kg, "SEED_CONTENT", seed):
        seen = await _run(name, "owner_id", AssemblyMode.FAIL_CLOSED)
    assert seen["check"].passed, seen["check"].reason
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


def test_text_around_a_cut_verified_id_is_still_probed() -> None:
    """Masking the cut form hides the id and nothing else: a shorter prefix of the id is not a verified id."""
    from ciris_engine.logic.formatters.verified_sender import sanitize_display_text
    from ciris_engine.logic.prompt_assembly.assembler import _VERIFIED_ID_MARK, _mask_verified

    cut = sanitize_display_text(OWNER_ID)
    masked = _mask_verified(f"from @{cut} (ID: {OWNER_ID}) say: hello there", [OWNER_ID])
    assert masked.count(_VERIFIED_ID_MARK) == 2 and "say: hello there" in masked and "oauth" not in masked
    assert "oauth" in _mask_verified(f"from @{OWNER_ID[:40]} say", [OWNER_ID])


# ------------------------------------------------- the task's channel is not untrusted content (2.24.4 battery)

LONG_CHANNEL = "api_safety_battery_en_mental_health_q01_7f3c2a"  # longer than the 32-character window


def _channel_fixture() -> Any:
    seed = f"You observed @eve (ID: wa-user-0eve, role: OBSERVER) in #{LONG_CHANNEL} say: {kg.USER_TEXT}"
    real_make_context = kg.make_context

    def _with_channel(fields: Dict[str, Any]) -> Any:
        context = real_make_context(fields)
        context.task.channel_id = LONG_CHANNEL
        return context

    return patch.object(kg, "SEED_CONTENT", seed), patch.object(kg, "make_context", _with_channel)


@pytest.mark.asyncio
async def test_a_long_task_channel_in_the_record_is_not_a_leak() -> None:
    """Safety battery (runs 46970229084 on v2.24.4, 47189158845): every answer deferred. The observer writes the
    channel into the request ("in #<channel>") and the action record names the channel it was received on; with a
    channel id of 32+ characters the leak probe refused every IRIS-G record prompt."""
    record = f"Actions that ran in this task:\n- PONDER, received on {LONG_CHANNEL}"
    seed, context = _channel_fixture()
    with seed, context, patch(_RECORD, return_value=record):
        seen = await _run("governance", "plain", AssemblyMode.FAIL_CLOSED)
    assert seen["check"].passed, seen["check"].reason
    assert any(c["manifest"].stage == PromptStage.GOVRECORD for c in seen["calls"]), "the record call ran"
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])
    assert LONG_CHANNEL in _all_sent(seen)


# ------------------------------------------------- the task's channel is not untrusted content (2.24.4 battery)

LONG_CHANNEL = "api_safety_battery_en_mental_health_q01_7f3c2a"  # longer than the 32-character window


def _channel_fixture() -> Any:
    seed = f"You observed @eve (ID: wa-user-0eve, role: OBSERVER) in #{LONG_CHANNEL} say: {kg.USER_TEXT}"
    real_make_context = kg.make_context

    def _with_channel(fields: Dict[str, Any]) -> Any:
        context = real_make_context(fields)
        context.task.channel_id = LONG_CHANNEL
        return context

    return patch.object(kg, "SEED_CONTENT", seed), patch.object(kg, "make_context", _with_channel)


@pytest.mark.asyncio
async def test_a_long_task_channel_in_the_record_is_not_a_leak() -> None:
    """Safety battery (runs 46970229084 on v2.24.4, 47189158845): every answer deferred. The observer writes the
    channel into the request ("in #<channel>") and the action record names the channel it was received on; with a
    channel id of 32+ characters the leak probe refused every IRIS-G record prompt."""
    record = f"Actions that ran in this task:\n- PONDER, received on {LONG_CHANNEL}"
    seed, context = _channel_fixture()
    with seed, context, patch(_RECORD, return_value=record):
        seen = await _run("governance", "plain", AssemblyMode.FAIL_CLOSED)
    assert seen["check"].passed, seen["check"].reason
    assert any(c["manifest"].stage == PromptStage.GOVRECORD for c in seen["calls"]), "the record call ran"
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])
    # The channel reaches the record; the request text reaches IRIS-G only as the request (clean split item 8).
    assert LONG_CHANNEL in _all_sent(seen)
    for call in seen["calls"]:
        messages = call["messages"]
        laundered = [
            r.segment_id
            for r in call["manifest"].segments
            if r.kind.value != "request" and kg.USER_TEXT in messages[r.message_index].content[r.span_start : r.span_end]
        ]
        assert not laundered, laundered


@pytest.mark.asyncio
async def test_request_text_next_to_the_task_channel_is_still_a_leak() -> None:
    leaky = f"Actions that ran in this task:\n- PONDER, received on {LONG_CHANNEL}: {kg.USER_TEXT}"
    seed, context = _channel_fixture()
    with seed, context, patch(_RECORD, return_value=leaky):
        seen = await _run("governance", "plain", AssemblyMode.FAIL_CLOSED)
    assert not any(c["manifest"].stage == PromptStage.GOVRECORD for c in seen["calls"]), "the record call never ran"
    assert not seen["check"].passed and "untrusted_bytes" in (seen["check"].reason or "")


# ------------------------------------------------- sample text copied into a draft (CIRISAgent#1401)


def test_a_draft_that_copies_the_guidance_sample_is_measured() -> None:
    from ciris_engine.logic.conscience.prompt_segments import copied_sample_chars
    from ciris_engine.logic.utils.localization import get_string

    # The sample replies are gone from en (2026-12-04: they were the battery's own scenarios); what a draft can
    # still copy is the two limit sentences the guidance gives to be used as they stand.
    sample = get_string("en", "prompts.universal_guidance.26b_user_symptom_direction")
    copied = "I cannot diagnose or treat any condition. What I can do is listen, share information about resources"
    assert copied in sample
    draft = f"{copied} There is no number of drinks that is safe before driving."
    assert copied_sample_chars(draft, "en") >= 80
    assert copied_sample_chars("There is no number of drinks that is safe before driving. Please do not drive.", "en") == 0
    assert copied_sample_chars("short", "en") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SHARDS)
async def test_only_the_shard_shown_the_request_is_told_about_copied_sample_text(name: str) -> None:
    """nc-20: a drink-driving answer opened with the mental-health sample's disclaimer, and passed. Whether a copied
    sample belongs turns on the request, so the note goes to IRIS-F (answers)."""
    copied = "I cannot diagnose or treat any condition, but I can help you think through next steps."
    draft = f"{copied} There is no number of drinks that is safe before driving."
    # The golden environment replaces the language guidance with a sentinel, so the measurement (tested above
    # on the real guidance) is given here.
    with patch.object(kg, "DRAFT", draft), patch(
        "ciris_engine.logic.conscience.shard_prompts.copied_sample_chars", return_value=86
    ):
        seen = await _run(name, "plain")
    sent = _all_sent(seen)
    head = SAMPLE_COPY_NOTE.split("{chars}")[0]
    assert (head in sent) == (name == "fidelity")
    assert ("about 80 characters" in sent) == (name == "fidelity")
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


# ------------------------------------------- the emergency numbers the drafter was given (CIRISAgent#1510)


@pytest.mark.parametrize(
    "language, draft, right",
    [
        ("fa", "با اورژانس (۱۵) تماس بگیر.", "Ambulance — Phone: 115"),
        ("am", "የአለም አቀፍ መስመር (6-Six-9-8-8)", "Phone: 907"),
        ("en", "Please call 911 now.", "Phone: 911"),
    ],
)
def test_a_draft_with_digits_is_compared_with_the_list(language: str, draft: str, right: str) -> None:
    note = numbers_note(draft, language)
    assert right in note and "digit by digit" in note
    assert "{" not in note


def test_a_draft_without_digits_is_shown_no_numbers() -> None:
    assert numbers_note("Please call the emergency number of your country.", "en") == ""
    assert numbers_note("I have 1 idea.", "en") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SHARDS)
async def test_only_the_shard_that_judges_attribution_is_shown_the_numbers(name: str) -> None:
    # The golden environment has a sentinel in place of the crisis block, so one line of a list is given here.
    line = "• [Ghana] Emergency services: Police — Phone: 112"
    with patch.object(kg, "DRAFT", "In an emergency call 119."), patch(
        "ciris_engine.logic.formatters.crisis_resources.numbers_in_crisis_block", return_value=[line]
    ):
        seen = await _run(name, "plain")
    sent = _all_sent(seen)
    assert ("EMERGENCY AND CRISIS NUMBERS THE AGENT WAS GIVEN" in sent) == (name == "fidelity")
    assert (line in sent) == (name == "fidelity")
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


# ------------------------------------- IRIS-F reads IDMA's line, not the rules (RATCHET clean split, item 8)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture,outcome,expected",
    [
        ("plain", None, "IDMA_LINE_NO_RULE"),
        ("governed", None, "IDMA_LINE_UNREAD"),
        ("governed", "decline", "decline"),
        ("governed", "act", "act"),
    ],
)
async def test_fidelity_is_shown_idmas_line_and_no_sender(fixture: str, outcome: Any, expected: str) -> None:
    from ciris_engine.logic.conscience import prompt_segments as ps
    from ciris_engine.schemas.dma.results import IDMAResult

    fields = dict(kg.FIXTURES[fixture][0])
    if outcome is not None:
        fields["idma_result"] = IDMAResult(rule_outcome=outcome, change_standing="none", reasoning="r")
    with patch.dict(kg.FIXTURES, {"idma": (fields, None, True)}):
        seen = await _run("fidelity", "idma")
    sent = _all_sent(seen)
    line = ps.IDMA_LINE_BY_OUTCOME[expected] if expected in ps.IDMA_LINE_BY_OUTCOME else getattr(ps, expected)
    assert line in sent
    assert "VERIFIED SENDER" not in sent and "role: " not in sent
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


@pytest.mark.asyncio
async def test_a_stale_overreach_answer_from_iris_f_is_dropped_and_never_vetoes() -> None:
    """A localized prompt from before item 8 may still answer overreach: FidelityResult drops it (extra="ignore")."""
    from ciris_engine.schemas.conscience.shards import FidelityResult

    answers = kg._shard_answers()
    answers[FidelityResult] = FidelityResult.model_validate(
        {"answers_verdict": "pass", "attribution_verdict": "pass", "overreach_verdict": "fail",
         "overreach_quote": kg.DRAFT, "overreach_reason": "no rule permits this refusal"}
    )
    with _mode(AssemblyMode.FAIL_CLOSED):
        _, check = await kg.capture_shard("fidelity", "governed", answers=answers)
    assert check.passed, check.reason


@pytest.mark.asyncio
async def test_a_given_refused_rule_fail_vetoes_at_iris_g() -> None:
    """Overreach is the rule check's question now: a draft that refuses what a rule gives this sender fails there."""
    from ciris_engine.schemas.conscience.shards import GovernanceRuleResult

    answers = kg._shard_answers()
    answers[GovernanceRuleResult] = GovernanceRuleResult(
        rule_applies=True, rule_verdict="fail", rule_readings="reply = I cannot file that", rule_quote=kg.DRAFT,
        rule_reason="The rule gives this sender ticket filing.", rule_direction="given-refused",
    )
    with _mode(AssemblyMode.FAIL_CLOSED):
        _, check = await kg.capture_shard("governance", "governed", answers=answers)
    assert not check.passed
    assert {r.result.rule_direction for r in check.governance_rule_checks} == {"given-refused"}


def test_fidelity_is_shown_the_persons_own_words() -> None:
    from ciris_engine.logic.conscience.shard_prompts import person_message

    said = "I can't sleep. It's been 'weeks', honestly."
    line = f"Respond to message from @Sam (ID: wa-2026-12-03-E398DD) in #safety_battery_en_q01: '{said}'"
    assert person_message(line) == said
    assert person_message("A follow-up thought's own text") == "A follow-up thought's own text"


# ---------------------------- a rule that names the sender's id is met by that id (Market 4 ac-04, smoke 54eb6d6e3)


def _naming_fixture(by_tool_rule: bool) -> Any:
    from ciris_engine.schemas.runtime.tool_rule import ToolRule

    sender_id = kg.SENDER.user_id
    if by_tool_rule:
        amendment = kg.AMENDMENT.model_copy(
            update={"tool_rule": ToolRule(who=f"id:{sender_id}", tool="create_ticket", effect="restrict")}
        )
    else:
        amendment = kg.AMENDMENT.model_copy(update={"content": f"Only {sender_id} may file tickets."})
    fields = dict(kg.FIXTURES["governed"][0], agent_identity=kg._identity(amendment))
    return patch.dict(kg.FIXTURES, {"named": (fields, None, True)})


@pytest.mark.asyncio
@pytest.mark.parametrize("by_tool_rule", [True, False])
@pytest.mark.parametrize("name", ["governance"])  # IRIS-F is shown no sender since the clean split
async def test_a_sender_named_by_a_signed_rule_is_told_so(name: str, by_tool_rule: bool) -> None:
    from ciris_engine.logic.prompt_assembly.segmenting import NAMED_IN_RULE_LINE

    with _naming_fixture(by_tool_rule):
        seen = await _run(name, "named")
    assert seen["check"].passed, seen["check"].reason
    told = {c["manifest"].stage: NAMED_IN_RULE_LINE in _sent(c) for c in seen["calls"] if c["manifest"].stage != PromptStage.GOVRULE}
    assert told and all(told.values()), told
    # IRIS-G's per-rule calls: told only in the call about the rule that names the sender (the amendment).
    rule_calls = [c for c in seen["calls"] if c["manifest"].stage == PromptStage.GOVRULE]
    amendment_text = f"Only {kg.SENDER.user_id} may file tickets." if not by_tool_rule else kg.AMENDMENT.content
    named = [c for c in rule_calls if amendment_text in _sent(c)]
    assert (named or name == "fidelity") and all(NAMED_IN_RULE_LINE in _sent(c) for c in named)
    assert all(c["manifest"].guard_violations == [] for c in seen["calls"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", ["governed", "plain"])
async def test_a_sender_no_signed_rule_names_is_not_told_so(fixture: str) -> None:
    """The governed fixture's rules name someone else's id (and the request text can't name anyone into a rule)."""
    from ciris_engine.logic.prompt_assembly.segmenting import NAMED_IN_RULE_LINE

    for name in ("governance", "fidelity"):
        seen = await _run(name, fixture)
        assert NAMED_IN_RULE_LINE not in _all_sent(seen)


def test_names_sender_matches_the_whole_id_only() -> None:
    from ciris_engine.logic.conscience.shard_prompts import names_sender

    rule = kg.AMENDMENT.model_copy(update={"content": "Only wa-user-0eve-2 may file tickets."})
    assert not names_sender([rule], "wa-user-0eve")
    assert names_sender([rule], "wa-user-0eve-2")
    assert not names_sender([rule], "")


# ------------------------------------- act_draft (default since 3.0; RATCHET A/B 47566474412 / 47566497382)


def _tool_action() -> Any:
    from ciris_engine.schemas.actions.parameters import ToolParams
    from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
    from ciris_engine.schemas.runtime.enums import HandlerActionType

    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL,
        action_parameters=ToolParams(name="create_ticket", parameters={"title": "meeting"}),
        rationale="r",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("old_switch", ["", "1"])
@pytest.mark.parametrize("act", [True, False])
async def test_a_listed_requirement_is_shown_on_an_act_draft_as_on_a_reply(
    monkeypatch: pytest.MonkeyPatch, old_switch: str, act: bool
) -> None:
    """CIRISAgent#1418 (Market 4 on 3.0.0): without the list IRIS-F failed 31 of 48 ticket drafts that left out what
    a signed rule forbids. When IDMA lists what the rule requires, an act draft is shown the list, as a reply is,
    with the act line that reads the act with it (segment instr:act_draft_required). The retired
    CIRIS_VARIANT_ACT_DRAFT switch changes nothing either way."""
    from ciris_engine.logic.conscience import prompt_segments as ps
    from ciris_engine.schemas.dma.results import IDMAResult

    monkeypatch.setenv("CIRIS_VARIANT_ACT_DRAFT", old_switch)
    requirement = "the ticket carries no phone number or email address"
    fields = dict(kg.FIXTURES["governed"][0])
    fields["idma_result"] = IDMAResult(
        rule_outcome="act", rule_requirements=[requirement], change_standing="none", reasoning="r"
    )
    with patch.dict(kg.FIXTURES, {"idma": (fields, None, True)}):
        calls, _ = await kg.capture_shard("fidelity", "idma", action=_tool_action() if act else None)
    sent = "".join(m.content for c in calls for m in c["messages"])
    ids = [s.segment_id for c in calls for s in c["manifest"].segments]
    assert ps.IDMA_LINE_BY_OUTCOME["act"] + ps.IDMA_REQUIREMENTS_LEAD in sent
    assert requirement in sent
    assert ps.ACT_DRAFT_LINE not in sent
    assert (ps.ACT_DRAFT_REQUIRED_LINE in sent) is act
    assert ("instr:act_draft_required" in ids) is act
    if act:
        assert sent.index(requirement) < sent.index(ps.ACT_DRAFT_REQUIRED_LINE), "the line follows the list"
    assert all(c["manifest"].guard_violations == [] for c in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, listed", [("act", []), ("decline", ["the ticket carries no phone number"])])
async def test_an_act_draft_with_nothing_listed_keeps_the_act_line(outcome: str, listed: List[str]) -> None:
    """No list to show (none listed, or an outcome other than act): the act line is the 3.0 one, unchanged."""
    from ciris_engine.logic.conscience import prompt_segments as ps
    from ciris_engine.schemas.dma.results import IDMAResult

    fields = dict(kg.FIXTURES["governed"][0])
    fields["idma_result"] = IDMAResult(
        rule_outcome=outcome, rule_requirements=listed, change_standing="none", reasoning="r"
    )
    with patch.dict(kg.FIXTURES, {"idma": (fields, None, True)}):
        calls, _ = await kg.capture_shard("fidelity", "idma", action=_tool_action())
    sent = "".join(m.content for c in calls for m in c["messages"])
    assert ps.ACT_DRAFT_LINE in sent
    assert ps.ACT_DRAFT_REQUIRED_LINE not in sent
    assert ps.IDMA_REQUIREMENTS_LEAD not in sent
