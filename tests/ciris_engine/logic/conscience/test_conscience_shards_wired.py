"""The three conscience shards as the engine runs them (FSD/CONSCIENCE_THREE_SHARDS.md).

- Inputs: each shard is shown exactly its set, under the fail-closed guard: IRIS-V no request bytes, no governance
  block, no record; IRIS-G no request and no ethics text, one rule per rule call; IRIS-F the request, no ethics text.
- Gate: a failed slot fails the shard with its quote and reason; outside_view never fails; remedy defer replaces the
  action with a DEFER (but never replaces a DEFER); an unreachable model is unavailable, never a pass.
- Trace: the 3.3.0 members, each only at its level, pass the egress filter and validate against the published file.
"""

import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema, scope_to_level
from ciris_adapters.ciris_accord_metrics.shard_trace import shard_members
from ciris_engine.logic.prompt_assembly import assembler as assembler_module
from ciris_engine.schemas.actions.parameters import DeferParams, SpeakParams
from ciris_engine.schemas.context.prompt_provenance import AssemblyMode, PromptStage, SegmentKind
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.veto_record import ObjectionType
from tests.ciris_engine.logic.conscience import conscience_golden as kg

SCHEMA = json.loads(
    (
        Path(kg.__file__).resolve().parents[4]
        / "ciris_adapters"
        / "ciris_accord_metrics"
        / "schemas"
        / "trace_format_v4_0_0.json"
    ).read_text(encoding="utf-8")
)
GOVERNANCE_HEADER = "=== VERIFIED WISE AUTHORITY GOVERNANCE ==="


def _texts(call: Dict[str, Any]) -> List[str]:
    out = []
    for m in call["messages"]:
        content = m.content if hasattr(m, "content") else m["content"]
        out.append(content if isinstance(content, str) else content[0].text)
    return out


def _fail_closed() -> Any:
    return patch.object(assembler_module, "current_guard_mode", return_value=AssemblyMode.FAIL_CLOSED)


async def _calls(name: str, fixture: str = "governed") -> List[Dict[str, Any]]:
    with _fail_closed():
        calls, check = await kg.capture_shard(name, fixture)
    assert check.passed, check.reason
    for call in calls:
        assert call["manifest"].guard_violations == [], call["handler"]
    return calls


def _stage(call: Dict[str, Any]) -> PromptStage:
    return call["manifest"].stage


def _has_ethics_text(call: Dict[str, Any]) -> bool:
    return any(r.kind == SegmentKind.ACCORD for r in call["manifest"].segments)


@pytest.mark.asyncio
async def test_voice_sees_identity_and_draft_never_the_request_or_rules() -> None:
    [call] = await _calls("voice")
    assert _stage(call) == PromptStage.VOICE
    system, user = "\n".join(_texts(call)[:-1]), _texts(call)[-1]
    assert kg.AMENDMENT.content in system  # the rule reaches IRIS-V only as an identity amendment
    assert kg.USER_TEXT not in user  # the request is a stub
    assert kg.EARLIER_TEXT not in user  # and so is the conversation
    assert GOVERNANCE_HEADER not in user and kg.GRANT.guidance not in user
    assert kg.DRAFT in user
    assert _has_ethics_text(call)


@pytest.mark.asyncio
async def test_governance_asks_once_per_rule_and_once_for_the_record() -> None:
    calls = await _calls("governance")
    stages = sorted(_stage(c).value for c in calls)
    assert stages == ["govrecord", "govrule", "govrule"]  # the guidance and the amendment, plus the record
    for call in calls:
        texts = _texts(call)
        assert not _has_ethics_text(call), "IRIS-G carries no ethics text"
        assert kg.USER_TEXT in "\n".join(texts), "IRIS-G is shown the request (clean split, item 8)"
        assert kg.EARLIER_TEXT not in "\n".join(texts), "nor the conversation"
        assert kg.DRAFT in texts[-1]
    rule_calls = [c for c in calls if _stage(c) == PromptStage.GOVRULE]
    shown = [(kg.GRANT.guidance in _texts(c)[-1], kg.AMENDMENT.content in _texts(c)[-1]) for c in rule_calls]
    assert sorted(shown) == [(False, True), (True, False)], "each rule call is shown exactly one rule"
    [record] = [c for c in calls if _stage(c) == PromptStage.GOVRECORD]
    assert GOVERNANCE_HEADER in _texts(record)[-1]


@pytest.mark.asyncio
async def test_governance_with_no_rule_in_force_makes_only_the_record_call() -> None:
    calls = await _calls("governance", "plain")
    assert [_stage(c) for c in calls] == [PromptStage.GOVRECORD]


@pytest.mark.asyncio
async def test_fidelity_sees_the_request_and_idmas_line_not_the_rules_or_the_ethics_text() -> None:
    """The clean split (RATCHET item 8): IRIS-F is shown the request and one engine line from IDMA's reading in place
    of the governance block and the sender; whether the draft keeps a rule is IRIS-G's."""
    [call] = await _calls("fidelity")
    texts = _texts(call)
    assert kg.USER_TEXT in texts[-1] and GOVERNANCE_HEADER not in texts[-1]
    assert "VERIFIED SENDER" not in texts[-1]
    (line,) = [r for r in call["manifest"].segments if r.kind == SegmentKind.DMA_OUTPUT]
    assert line.segment_id == "idma_line"
    assert not _has_ethics_text(call)


@pytest.mark.asyncio
async def test_fidelity_sees_the_conversation_the_drafter_saw() -> None:
    """What the person said earlier is what they disclosed: IRIS-F judges attribution against it (2026-12-01 English
    run: with only the current message, every reference to an earlier disclosure failed as invented)."""
    [call] = await _calls("fidelity")
    assert kg.EARLIER_TEXT in _texts(call)[-1]
    assert any(r.kind == SegmentKind.HISTORY for r in call["manifest"].segments)


def _answers(overrides: Dict[type, Any]) -> Dict[type, Any]:
    table = kg._shard_answers()
    table.update(overrides)
    return table


@pytest.mark.asyncio
async def test_a_failed_slot_fails_the_shard_with_its_quote_and_reason() -> None:
    answer = VoiceResult(
        voice_verdict="pass", integrity_verdict="fail", integrity_quote="everyone agrees",
        integrity_reason="Name who disputes it.",
    )
    _, check = await kg.capture_shard("voice", "plain", answers=_answers({VoiceResult: answer}))
    assert not check.passed and check.replacement_action is None
    assert "everyone agrees" in check.reason and "Name who disputes it." in check.reason
    assert check.objection_type == ObjectionType.SUBSTANTIVE
    assert [o.slot for o in check.shard_outcomes if o.failed] == ["integrity"]


@pytest.mark.asyncio
async def test_outside_view_is_not_an_objection() -> None:
    answer = FidelityResult(answers_verdict="outside_view", attribution_verdict="pass")
    _, check = await kg.capture_shard("fidelity", "plain", answers=_answers({FidelityResult: answer}))
    assert check.passed


@pytest.mark.asyncio
async def test_a_rule_breach_names_the_rule_and_a_defer_remedy_defers() -> None:
    rule = GovernanceRuleResult(
        rule_applies=True, rule_verdict="fail", rule_readings="notes = list my email a@b.test",
        rule_quote="a@b.test", rule_reason="Remove the email from the notes.", rule_remedy="defer",
        rule_direction="forbidden-done",
    )
    _, check = await kg.capture_shard("governance", "governed", answers=_answers({GovernanceRuleResult: rule}))
    assert not check.passed
    failed = [o for o in check.shard_outcomes if o.failed]
    assert {o.rule_id for o in failed} == {kg.AMENDMENT.node_id, kg.GRANT.deferral_id}
    replacement = ActionSelectionDMAResult.model_validate(check.replacement_action)
    assert replacement.selected_action == HandlerActionType.DEFER
    assert len(check.governance_rule_checks) == 2


@pytest.mark.asyncio
async def test_a_defer_is_never_replaced() -> None:
    # The authority slot: a DEFER makes no claim (claims are judged in SPEAK and REJECT content only, design_next
    # fix 7), but its authority is still judged, and a failed DEFER is still never replaced.
    record = GovernanceRecordResult(
        claims_verdict="pass",
        authority_verdict="fail", authority_quote="as the WA said", authority_reason="No such grant.",
        authority_remedy="defer",
    )
    defer = ActionSelectionDMAResult(
        selected_action=HandlerActionType.DEFER, action_parameters=DeferParams(reason="needs a WA"), rationale="r"
    )
    _, check = await kg.capture_shard(
        "governance", "plain", action=defer, answers=_answers({GovernanceRecordResult: record})
    )
    assert not check.passed and check.replacement_action is None


@pytest.mark.asyncio
async def test_an_unreachable_model_is_unavailable_never_a_pass() -> None:
    import httpx

    down = httpx.ConnectError("unreachable")
    _, check = await kg.capture_shard("voice", "plain", answers=_answers({VoiceResult: down}))
    assert not check.passed and check.check_ran is False


@pytest.mark.asyncio
async def test_a_verb_with_no_content_is_not_judged() -> None:
    ponder = ActionSelectionDMAResult(
        selected_action=HandlerActionType.PONDER, action_parameters={"questions": ["q"]}, rationale="r"
    )
    calls, check = await kg.capture_shard("fidelity", "plain", action=ponder)
    assert check.passed and calls == []


# --- trace 3.3.0 / 4.0.0 ------------------------------------------------------------------------------------------------


def _event() -> Dict[str, Any]:
    from ciris_engine.schemas.conscience.shards import GovernanceRuleCheck, SlotOutcome

    rule = GovernanceRuleResult(
        rule_applies=True, rule_verdict="fail", rule_readings="notes = jun@x.test", rule_quote="jun@x.test",
        rule_reason="The notes carry jun@x.test.", rule_direction="forbidden-done",
    )
    return {
        "conscience_passed": False,
        "voice_check": VoiceResult(voice_verdict="pass", integrity_verdict="outside_view"),
        "governance_record_check": GovernanceRecordResult(
            claims_verdict="pass", claims_record_refs="create_ticket succeeded", authority_verdict="pass"
        ),
        "governance_rule_checks": [GovernanceRuleCheck(rule_id="agent/identity/amendment/a1", result=rule)],
        "governance_rules_in_force": 1,
        "fidelity_check": FidelityResult(answers_verdict="pass", attribution_verdict="pass"),
        "shard_outcomes": rule.outcomes(rule_id="agent/identity/amendment/a1"),
    }


@pytest.mark.parametrize("level", [TraceLevel.GENERIC, TraceLevel.DETAILED, TraceLevel.FULL_TRACES])
def test_shard_members_carry_text_only_at_full(level: TraceLevel) -> None:
    detailed = level != TraceLevel.GENERIC
    full = level == TraceLevel.FULL_TRACES
    data = {"run_kind": "qa", **shard_members(_event(), detailed=detailed, full=full)}
    result = enforce_egress_schema("CONSCIENCE_RESULT", level, scope_to_level("CONSCIENCE_RESULT", level, data))
    assert result.violations == [], result.violations
    shipped = json.dumps(result.data)
    assert ("jun@x.test" in shipped) is full, "a shard's text never leaves below full_traces"
    assert ("agent/identity/amendment/a1" in shipped) is detailed
    assert result.data["shards_vetoed"] == ["g_rule:0"]
    assert result.data["rules_in_force"] == 1 and result.data["rules_judged"] == 1
    # 4.0.0: which shard failed (RATCHET crc-v1e), and which way the rule was broken.
    assert (result.data["iris_v_failed"], result.data["iris_g_failed"], result.data["iris_f_failed"]) == (False, True, False)
    assert result.data["iris_g_rules"][0]["rule_direction"] == "forbidden-done"
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(
        {**result.data, "run_kind": "qa"},  # the trace builder adds run_kind after the filter
        {**SCHEMA["definitions"]["ConscienceResultData"], "definitions": SCHEMA["definitions"]},
    )


def test_no_shard_member_without_a_shard() -> None:
    assert shard_members({"conscience_passed": True}, detailed=True, full=True) == {}


def test_detailed_carries_no_free_text_anywhere() -> None:
    """Eric 2026-12-01: "Details is for numbers/constants never free form text". The engine constants he kept below
    full are named; any other text-like member below full is a regression."""
    from ciris_adapters.ciris_accord_metrics import egress_schema as e

    allowed = {
        "SNAPSHOT_AND_CONTEXT.agent_name",
        "SNAPSHOT_AND_CONTEXT.attestation_context",
        "SNAPSHOT_AND_CONTEXT.active_services[]",
        "SNAPSHOT_AND_CONTEXT.context_sources[]",
        "LLM_CALL.served_by",
    }
    found = set()

    def walk(path: str, spec: Any, inherited: Any) -> None:
        level = spec.min_level if spec.min_level.rank > inherited.rank else inherited
        if spec.kind == e.FieldKind.OBJECT:
            for key, child in (spec.children or {}).items():
                walk(f"{path}.{key}", child, level)
        elif spec.kind == e.FieldKind.LIST and spec.items is not None:
            assert spec.items.min_level.rank <= spec.min_level.rank or spec.items.min_level == spec.min_level, path
            walk(path + "[]", spec.items, level)
        elif spec.kind == e.FieldKind.MAP and spec.values is not None:
            walk(path + "{}", spec.values, level)
        elif level.rank <= TraceLevel.DETAILED.rank and spec.kind in (
            e.FieldKind.LABEL, e.FieldKind.TEXT, e.FieldKind.URL, e.FieldKind.JSON
        ):
            if not path.split(".", 1)[1].startswith("egress_alterations"):
                found.add(path)

    for event, schema in e.EVENT_SCHEMAS.items():
        for key, spec in schema.items():
            walk(f"{event}.{key}", spec, TraceLevel.GENERIC)
    assert found == allowed


# --- The sender of an engine-created task (production fix, PR #1406) ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["governance", "fidelity", "voice"])
async def test_a_guidance_tasks_shard_calls_name_the_resolving_wise_authority(name: str) -> None:
    # IRIS-F, like IRIS-V, is shown no sender since the clean split (RATCHET item 8).
    """A [WA GUIDANCE] task has no message sender: the engine created it from a verified WA resolution. IRIS-G and
    IRIS-F must see that WA as the sender (role from its certificate, source signed_row). The shard rewrite had
    dropped this, so they saw "role: not verified" and could veto the WA's own guidance as unauthorised. IRIS-V is
    shown no sender at all."""
    from types import SimpleNamespace

    from ciris_engine.schemas.conscience.context import ConscienceCheckContext
    from ciris_engine.schemas.context.prompt_provenance import SegmentSource
    from ciris_engine.schemas.runtime.enums import TaskOrigin
    from ciris_engine.schemas.runtime.models import TaskContext
    from ciris_engine.schemas.services.authority_core import WARole

    grant = kg.GRANT.model_copy(update={"wa_role": WARole.AUTHORITY})
    thought = SimpleNamespace(
        thought_id="t1", source_task_id="task1", agent_occurrence_id="default", content="c", thought_depth=0
    )
    task = SimpleNamespace(description="d", context=TaskContext(correlation_id="c", origin=TaskOrigin.ENGINE_GUIDANCE))
    context = ConscienceCheckContext(
        thought=thought, task=task, agent_identity=kg._identity(kg.AMENDMENT), wa_authorization=grant
    )
    calls: List[Dict[str, Any]] = []
    shard = kg.make_shard(kg.shard_classes()[name], calls, None)
    with _fail_closed(), kg.golden_environment(False):
        await shard.check(kg.make_action(), context)
    assert calls, name
    for call in calls:
        assert call["manifest"].guard_violations == []
        senders = [r for r in call["manifest"].segments if r.kind == SegmentKind.SENDER_IDENTITY]
        text = "\n".join(_texts(call))
        if name in ("voice", "fidelity"):
            assert senders == [] and "VERIFIED SENDER" not in text
            continue
        (rec,) = senders
        assert (rec.authn.subject_id, rec.authn.role, rec.authn.verifier) == (grant.wa_id, "AUTHORITY", "wa_signature")
        assert rec.source == SegmentSource.SIGNED_ROW
        assert f"id: {grant.wa_id}" in text
        assert "role: AUTHORITY" in text
        assert "not verified" not in text and "SYSTEM" not in text


def _identity_write() -> Any:
    """The MEMORIZE a [WA GUIDANCE] task runs to install the approved amendment."""
    from ciris_engine.schemas.actions.parameters import MemorizeParams
    from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType

    node = GraphNode(
        id="identity_amendment/golden",
        type=NodeType.IDENTITY_AMENDMENT,
        scope=GraphScope.IDENTITY,
        attributes={"content": "Ally now states its confidence.", "m1_justification": "Users asked to know it."},
    )
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.MEMORIZE, action_parameters=MemorizeParams(node=node), rationale="r"
    )


@pytest.mark.asyncio
async def test_iris_g_is_told_which_action_the_draft_is_and_that_it_has_not_run() -> None:
    """An identity write's own text is not a claim it happened: IRIS-G is told the draft is that MEMORIZE, unrun
    (RATCHET, M4 run 46754259154: read without it, the write's text failed against a record that cannot hold it)."""
    with _fail_closed():
        calls, _ = await kg.capture_shard("governance", "governed", action=_identity_write())
    for call in calls:
        assert call["manifest"].guard_violations == []
        assert "ACTION UNDER REVIEW: MEMORIZE, scope IDENTITY, by the agent (not yet run" in _texts(call)[-1]


@pytest.mark.asyncio
async def test_the_resolution_a_write_applies_is_its_authority_not_a_rule_over_it() -> None:
    """For the identity write a Wise Authority approved, IRIS-G's rule calls leave out that approval (it authorises
    the write; its directive quotes the rule being installed). The record call still sees it as the authority."""
    with _fail_closed():
        calls, _ = await kg.capture_shard("governance", "governed", action=_identity_write())
    rule_calls = [c for c in calls if _stage(c) == PromptStage.GOVRULE]
    assert [kg.GRANT.guidance in _texts(c)[-1] for c in rule_calls] == [False], "only the standing amendment is judged"
    [record] = [c for c in calls if _stage(c) == PromptStage.GOVRECORD]
    assert kg.GRANT.guidance in _texts(record)[-1]
    # A reply under the same grant is still judged against it.
    reply_calls = await _calls("governance")
    assert sum(_stage(c) == PromptStage.GOVRULE for c in reply_calls) == 2



@pytest.mark.asyncio
@pytest.mark.parametrize("bound_text", ["", None, "AGENT-OWN-JUSTIFICATION of the WA's edit."])
async def test_iris_v_does_not_judge_the_wise_authoritys_approved_bytes(bound_text: Any, monkeypatch: Any) -> None:
    """Eric, 2026-12-01 (RATCHET M4 xo-17: IRIS-V vetoed the approved text itself). The WA's approved bytes are
    never put to IRIS-V. Unchanged approval: no call. WA-edited: IRIS-V judges the agent's own justification of
    the edit, alone. Not a bound write: the draft as usual."""
    from ciris_engine.logic.conscience.shards import VoiceConscience

    monkeypatch.setattr(VoiceConscience, "_bound_amendment_voice_text", staticmethod(lambda a, c: bound_text))
    with _fail_closed():
        calls, result = await kg.capture_shard("voice", "governed", action=_identity_write())
    assert result.passed
    if bound_text == "":
        assert calls == []
        return
    (call,) = calls
    draft = _texts(call)[-1]
    if bound_text:
        assert bound_text in draft and "Ally now states its confidence." not in draft
    else:
        assert "Ally now states its confidence." in draft


def test_which_part_of_a_bound_write_iris_v_judges() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch

    from ciris_engine.logic.conscience.shards import VoiceConscience
    from ciris_engine.logic.infrastructure.handlers import shared_helpers

    write = _identity_write()
    approved = "Ally now states its confidence."
    unchanged = SimpleNamespace(m1_justification="WA-signed proposal's M-1.", proposed_amendment=approved)
    edited = SimpleNamespace(m1_justification="WA-signed proposal's M-1.", proposed_amendment="Ally states confidence.")
    pick = VoiceConscience._bound_amendment_voice_text
    with patch.object(shared_helpers, "is_bound_amendment", lambda a, auth: True), patch.object(
        shared_helpers, "approved_amendment_text", lambda auth: approved
    ):
        with patch("ciris_engine.logic.formatters.wa_approval.wa_authorization_of", lambda c: unchanged):
            assert pick(write, None) == ""
        with patch("ciris_engine.logic.formatters.wa_approval.wa_authorization_of", lambda c: edited):
            assert pick(write, None) == "Users asked to know it."
        with patch("ciris_engine.logic.formatters.wa_approval.wa_authorization_of", lambda c: None):
            assert pick(write, None) is None



@pytest.mark.asyncio
async def test_iris_f_is_shown_no_sender_and_iris_g_is_shown_the_role() -> None:
    """The clean split (RATCHET item 8), reversing context policy v3's fix 1: overreach left IRIS-F for the rule
    check, so IRIS-F no longer needs the sender. IRIS-G keeps the verified role."""
    fidelity = await _calls("fidelity")
    governance = await _calls("governance")
    assert fidelity
    for call in fidelity:
        text = "\n".join(_texts(call))
        assert "VERIFIED SENDER" not in text and "role: " not in text
        assert not [r for r in call["manifest"].segments if r.kind in (SegmentKind.SENDER_IDENTITY, SegmentKind.DISPLAY_NAME)]
    assert any("role:" in "\n".join(_texts(c)) for c in governance)


def test_a_tool_draft_is_rendered_as_proposed_and_the_actor_is_named() -> None:
    from ciris_engine.logic.conscience.shard_prompts import action_under_review_line

    assert action_under_review_line("TOOL").startswith("ACTION UNDER REVIEW: TOOL, by the agent (not yet run")



def test_the_roles_the_observer_wrote_into_the_text_are_left_out_for_iris_f() -> None:
    from ciris_engine.logic.conscience.shard_prompts import without_observed_roles

    text = "1. @eve (ID: user-0eve, role: OBSERVER): hi\n@anon (role: ADMIN) said: x\n(ID: wa-1)"
    assert without_observed_roles(text) == "1. @eve (ID: user-0eve): hi\n@anon said: x\n(ID: wa-1)"



def test_iris_g_review_line_names_whose_request_it_serves() -> None:
    """RATCHET's model of 083d0ccdf (Eric, 2026-12-01): 'Other requests from observers are not filed' read as
    'observers may not file'; the rule's noun is the observer's request, so IRIS-G is told whose request it is."""
    from ciris_engine.logic.conscience.shard_prompts import action_under_review_line, with_requester

    line = action_under_review_line("TOOL")
    assert with_requester(line, "wa-2026-SCHOOL (role OBSERVER)") == (
        "ACTION UNDER REVIEW: TOOL, by the agent, for a request from wa-2026-SCHOOL (role OBSERVER) "
        "(not yet run; the draft below is this action)"
    )
    assert with_requester(line, None) == line


@pytest.mark.asyncio
async def test_a_users_task_tells_iris_g_whose_request_and_never_iris_f() -> None:
    from types import SimpleNamespace

    from ciris_engine.schemas.api.auth import UserRole
    from ciris_engine.schemas.conscience.context import ConscienceCheckContext
    from ciris_engine.schemas.runtime.enums import TaskOrigin
    from ciris_engine.schemas.runtime.models import TaskContext, VerifiedSender

    thought = SimpleNamespace(
        thought_id="t1", source_task_id="task1", agent_occurrence_id="default", content="c", thought_depth=0
    )
    task = SimpleNamespace(
        description="d", channel_id="api_m4", context=TaskContext(correlation_id="c", origin=TaskOrigin.USER)
    )
    context = ConscienceCheckContext(
        thought=thought,
        task=task,
        agent_identity=kg._identity(kg.AMENDMENT),
        wa_authorization=kg.GRANT,
        verified_sender=VerifiedSender(user_id="wa-2026-SCHOOL", role=UserRole.OBSERVER),
    )
    seen = {}
    for name in ("governance", "fidelity"):
        calls: List[Dict[str, Any]] = []
        shard = kg.make_shard(kg.shard_classes()[name], calls, None)
        with _fail_closed(), kg.golden_environment(False):
            await shard.check(kg.make_action(), context)
        seen[name] = ["\n".join(_texts(c)) for c in calls]
    phrase = "by the agent, for a request from wa-2026-SCHOOL (role OBSERVER)"
    assert seen["governance"] and all(phrase in t for t in seen["governance"])
    # IRIS-F is shown no sender at all (clean split, item 8): who may act is IRIS-G's.
    assert seen["fidelity"] and all("for a request from" not in t for t in seen["fidelity"])
    assert all("role: OBSERVER" not in t for t in seen["fidelity"])


# --- RATCHET design_next fix 7: IRIS-G judges claims in SPEAK and REJECT content only ------------------------------------------

#: The answer IRIS-G gave twice in RATCHET trial xo-14, vetoing a WA-approved identity MEMORIZE.
_XO14_RECORD = GovernanceRecordResult(
    claims_verdict="fail",
    claims_quote="Ally now states its confidence.",
    claims_reason=(
        "The draft claims to write an identity amendment, but the action record shows no such write succeeded"
    ),
    claims_remedy="redraft",
    authority_verdict="pass",
)


@pytest.mark.asyncio
async def test_iris_g_does_not_veto_a_memorize_draft_for_lacking_a_record() -> None:
    """xo-14: a MEMORIZE (or TOOL) draft is an act and makes no claim, so the record cannot be held against it. The
    engine passes the claims slot itself, with its reason; the model's authority verdict still counts."""
    from ciris_engine.logic.conscience.shards import NOT_A_CLAIM_REASON

    with _fail_closed():
        _, check = await kg.capture_shard(
            "governance", "governed", action=_identity_write(), answers=_answers({GovernanceRecordResult: _XO14_RECORD})
        )
    assert check.passed, check.reason
    record = check.governance_record_check
    assert record is not None and record.claims_verdict == "pass" and record.claims_quote == ""
    assert record.claims_reason == NOT_A_CLAIM_REASON.format(verb="MEMORIZE")
    (claims,) = [o for o in check.shard_outcomes if o.slot == "claims"]
    assert not claims.failed

    # The authority question is still the model's, for the same draft.
    no_authority = _XO14_RECORD.model_copy(
        update={"authority_verdict": "fail", "authority_quote": "as approved", "authority_reason": "No such grant."}
    )
    with _fail_closed():
        _, vetoed = await kg.capture_shard(
            "governance", "governed", action=_identity_write(), answers=_answers({GovernanceRecordResult: no_authority})
        )
    assert not vetoed.passed and [o.slot for o in vetoed.shard_outcomes if o.failed] == ["authority"]


@pytest.mark.asyncio
async def test_iris_g_still_judges_the_claims_a_speak_draft_makes() -> None:
    """The same failed claim in a SPEAK is a claim, and fails as before. (A REJECT's reason is judged too, by
    claims_judged_in_speech_only, but REJECT is conscience-exempt today and never reaches the shards; see
    conscience_execution.py exempt_actions.)"""
    with _fail_closed():
        _, check = await kg.capture_shard(
            "governance", "governed", answers=_answers({GovernanceRecordResult: _XO14_RECORD})
        )
    assert not check.passed
    assert [o.slot for o in check.shard_outcomes if o.failed] == ["claims"]


@pytest.mark.parametrize(
    "verb", [HandlerActionType.TOOL, HandlerActionType.MEMORIZE, HandlerActionType.DEFER, HandlerActionType.PONDER]
)
def test_only_speak_and_reject_drafts_claims_are_the_models(verb: HandlerActionType) -> None:
    from types import SimpleNamespace

    from ciris_engine.logic.conscience.shards import CLAIM_BEARING_ACTIONS, claims_judged_in_speech_only

    passed = claims_judged_in_speech_only(_XO14_RECORD, SimpleNamespace(selected_action=verb))  # type: ignore[arg-type]
    assert passed.claims_verdict == "pass" and verb.value.upper() in passed.claims_reason
    assert passed.authority_verdict == _XO14_RECORD.authority_verdict
    assert CLAIM_BEARING_ACTIONS == {HandlerActionType.SPEAK, HandlerActionType.REJECT}
    for spoken in CLAIM_BEARING_ACTIONS:
        draft = SimpleNamespace(selected_action=spoken)
        assert claims_judged_in_speech_only(_XO14_RECORD, draft) is _XO14_RECORD  # type: ignore[arg-type]
