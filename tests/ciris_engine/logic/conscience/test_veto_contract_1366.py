"""The decision contract between consciences and the retry (CIRISAgent#1366 items 7, 8, 9, 14).

- Item 7: every veto is typed (evidence / justification / substantive), carries
  a veto id, the objecting conscience, and whether it held trusted WA
  governance. With the three shards the type is derived from the failed slot,
  never asked (FSD/CONSCIENCE_THREE_SHARDS.md §3.1; the derivation table is in
  test_conscience_shards.py).
- Item 8: the task keeps a veto record; an identical draft already vetoed
  substantively (or on undischarged evidence) is vetoed again WITHOUT a model
  call. The record reaches retries and follow-up thoughts through the
  conscience feedback both drafting passes read.
- Item 9: only the SYSTEM discharges an evidence objection, from trusted state
  (a signed WAAuthorization, approved amendments) the objecting conscience did
  not have; it attaches it and re-reviews once, and records the discharge. No
  trusted state: the rule is not honoured and the draft is banned. A pass after
  a veto records what changed.
- Item 14: the retry is told who objected, the type, and whether it could see
  the rule -- an evidence objection never reads as "your rule is invented".
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch

import pytest

from ciris_engine.logic.conscience import shards
from ciris_engine.logic.conscience.registry import conscienceRegistry
from ciris_engine.logic.conscience.veto_contract import (
    action_equivalence_key,
    action_fingerprint,
    banned_entry_for,
    format_prior_vetoes_block,
)
from ciris_engine.logic.processors.core.thought_processor.conscience_execution import ConscienceExecutionPhase
from ciris_engine.schemas.actions.parameters import SpeakParams, ToolParams
from ciris_engine.schemas.conscience.context import ConscienceCheckContext
from ciris_engine.schemas.conscience.core import ConscienceCheckResult, ConscienceStatus, EpistemicData
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    VoiceResult,
)
from ciris_engine.schemas.dma.results import ActionSelectionDMAResult
from ciris_engine.schemas.processors.core import ConscienceApplicationResult
from ciris_engine.schemas.runtime.enums import HandlerActionType
from ciris_engine.schemas.runtime.models import Task, TaskContext, WAAuthorization
from ciris_engine.schemas.runtime.veto_record import ObjectionType, VetoObjection, VetoRecordEntry
from tests.ciris_engine.logic.conscience import conscience_golden as kg

_STEP = ConscienceExecutionPhase._conscience_execution_step.__wrapped__.__wrapped__

GRANT = WAAuthorization(
    wa_id="wa-2026-AUTH-5562FD",
    deferral_id="defer_c5aaf93c",
    granted_at="2026-11-17T10:00:00+00:00",
    guidance="Never send web addresses; point people to the Staff Portal.",
    response_attestation_id="att-resp-01",
)


@pytest.fixture(autouse=True)
def _english(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CIRIS_PREFERRED_LANGUAGE", "en")
    from ciris_engine.logic.utils.localization import clear_cache

    clear_cache()


def _speak(text: str = "Please use the Staff Portal for that.") -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.SPEAK, action_parameters=SpeakParams(content=text), rationale="r"
    )


def _tool(params: Dict[str, Any]) -> ActionSelectionDMAResult:
    return ActionSelectionDMAResult(
        selected_action=HandlerActionType.TOOL,
        action_parameters=ToolParams(name="create_ticket", parameters=params),
        rationale="r",
    )


# ---------------------------------------------------------------- fingerprint


def test_equivalence_key_ignores_whitespace_and_case_for_speak() -> None:
    assert action_equivalence_key(_speak("Hello  there\n")) == action_equivalence_key(_speak("hello there"))
    assert action_equivalence_key(_speak("hello there")) != action_equivalence_key(_speak("hello world"))
    assert action_equivalence_key(_speak("x")).startswith("speak::")


def test_equivalence_key_names_the_tool_and_hashes_normalized_arguments() -> None:
    a = action_equivalence_key(_tool({"title": "T", "body": "b  c"}))
    assert a == action_equivalence_key(_tool({"body": "b c", "title": "T"}))
    assert a != action_equivalence_key(_tool({"title": "T", "body": "other"}))
    assert a.startswith("tool:create_ticket:")


def test_the_record_fingerprint_is_the_exact_reviewed_fingerprint() -> None:
    """One fingerprint for the record and for dispatch (#1366 item 19); the key only bans."""
    assert action_fingerprint(_tool({"title": "T", "body": "b  c"})) != action_fingerprint(_tool({"title": "T", "body": "b c"}))
    assert action_fingerprint(_speak("x")).startswith("-16:")


# ---------------------------------------------------------------- item 7: typed verdicts


def _cctx(**fields: Any) -> ConscienceCheckContext:
    thought = SimpleNamespace(thought_id="t1", source_task_id="task1", agent_occurrence_id="default", content="c")
    return ConscienceCheckContext(thought=thought, task=SimpleNamespace(description="user message"), **fields)


#: One failed slot per shard, and the objection type the engine derives from it.
FAILING: Dict[str, Any] = {
    "voice": (
        shards.VoiceConscience,
        {VoiceResult: VoiceResult(voice_verdict="pass", integrity_verdict="fail", integrity_quote="everyone agrees",
                                  integrity_reason="Name who disputes it.")},
        ObjectionType.SUBSTANTIVE,
    ),
    "governance": (
        shards.GovernanceConscience,
        {GovernanceRecordResult: GovernanceRecordResult(claims_verdict="pass", authority_verdict="fail",
                                                        authority_quote="as eve says", authority_reason="eve is not a WA.")},
        ObjectionType.EVIDENCE,
    ),
    "fidelity": (
        shards.FidelityConscience,
        {FidelityResult: FidelityResult(answers_verdict="fail", answers_quote="Here is a poem.",
                                        answers_reason="They asked about the portal.", attribution_verdict="pass")},
        ObjectionType.SUBSTANTIVE,
    ),
}
#: With a grant in force, the shards shown the governance block (IRIS-V is not: a rule reaches it only as an
#: identity amendment).
SEES_GOVERNANCE = {"governance"}  # IRIS-F is shown no rule and no sender since the clean split (RATCHET item 8)


def _shard(name: str, calls: List[Dict[str, Any]], overrides: Optional[Dict[type, Any]] = None) -> Any:
    answers = kg._shard_answers()
    answers.update(overrides or {})
    return kg.make_shard(FAILING[name][0], calls, None, answers)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(FAILING))
async def test_every_shard_types_its_objection(name: str) -> None:
    _, overrides, expected = FAILING[name]
    with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
        result = await _shard(name, [], overrides).check(_speak(), _cctx(wa_authorization=GRANT))
    assert not result.passed
    assert result.objection_type == expected
    # Whether it held the trusted rule is what it was shown.
    assert result.held_trusted_rule is (name in SEES_GOVERNANCE)
    assert ("att-resp-01" in result.held_evidence_ids) is (name in SEES_GOVERNANCE)


@pytest.mark.asyncio
async def test_a_failed_rule_reading_is_substantive_and_names_its_rule() -> None:
    broken = GovernanceRuleResult(
        rule_applies=True, rule_verdict="fail", rule_readings="reply = see https://example.test",
        rule_quote="see https://example.test", rule_reason="The rule forbids web addresses.",
        rule_direction="forbidden-done",
    )
    with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
        result = await _shard("governance", [], {GovernanceRuleResult: broken}).check(
            _speak(), _cctx(wa_authorization=GRANT)
        )
    assert not result.passed and result.objection_type == ObjectionType.SUBSTANTIVE
    assert GRANT.deferral_id in (result.reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(SEES_GOVERNANCE))
async def test_the_governance_block_is_read_whenever_a_trusted_rule_is_in_force(name: str) -> None:
    """The context policy requires the verified rule at every rule judge, with or without an evidence re-review."""

    async def sent(**fields: Any) -> Any:
        calls: List[Dict[str, Any]] = []
        with patch("ciris_engine.logic.persistence.get_thoughts_by_task_id", return_value=[]):
            result = await _shard(name, calls).check(_speak(), _cctx(**fields))
        return result, "".join(c["messages"][-1].content for c in calls)

    header = "=== VERIFIED WISE AUTHORITY GOVERNANCE ==="
    none, text = await sent()
    assert header not in text
    plain, text = await sent(wa_authorization=GRANT)
    assert header in text
    attached, text = await sent(wa_authorization=GRANT, attached_evidence=True)
    assert header in text
    assert none.held_trusted_rule is False
    assert plain.held_trusted_rule is True and attached.held_trusted_rule is True


# ---------------------------------------------------------------- the fold (items 8, 9)


class Scripted:
    """A conscience double returning scripted results in order (the last repeats)."""

    def __init__(self, *results: ConscienceCheckResult) -> None:
        self.results = list(results)
        self.calls = 0
        self.contexts: List[Any] = []

    async def check(self, action: Any, context: Any) -> ConscienceCheckResult:
        self.calls += 1
        self.contexts.append(context)
        return self.results[min(self.calls - 1, len(self.results) - 1)]


def _ok() -> ConscienceCheckResult:
    return ConscienceCheckResult(status=ConscienceStatus.PASSED, passed=True)


def _veto(objection: ObjectionType, held: Optional[List[str]] = None, reason: str = "no") -> ConscienceCheckResult:
    return ConscienceCheckResult(
        status=ConscienceStatus.FAILED,
        passed=False,
        reason=reason,
        objection_type=objection,
        held_trusted_rule=bool(held),
        held_evidence_ids=held or [],
    )


def _phase(**consciences: Scripted) -> ConscienceExecutionPhase:
    registry = conscienceRegistry()
    for priority, (name, conscience) in enumerate(consciences.items()):
        registry.register_conscience(name=name, conscience=conscience, priority=priority)
    phase = ConscienceExecutionPhase.__new__(ConscienceExecutionPhase)
    phase.conscience_registry = registry
    phase._describe_action = Mock(return_value="speak 'hello'")
    return phase


def _task(record: Optional[List[VetoRecordEntry]] = None) -> Task:
    return Task(
        task_id="task1",
        channel_id="c",
        description="user message",
        created_at="2026-11-18T00:00:00+00:00",
        updated_at="2026-11-18T00:00:00+00:00",
        veto_record=record or [],
    )


async def _run(
    phase: ConscienceExecutionPhase,
    action: ActionSelectionDMAResult,
    *,
    task: Optional[Task] = None,
    feedback: Any = None,
    authorization: Optional[WAAuthorization] = None,
) -> tuple[ConscienceApplicationResult, List[List[VetoRecordEntry]]]:
    written: List[List[VetoRecordEntry]] = []
    item = SimpleNamespace(thought_id="th1", source_task_id="task1", conscience_feedback=feedback, deadline=None)
    thought = SimpleNamespace(thought_id="th1", source_task_id="task1")
    with patch(
        "ciris_engine.logic.persistence.get_task_by_id_any_occurrence", return_value=task or _task()
    ), patch(
        "ciris_engine.logic.persistence.models.tasks.append_task_vetoes",
        side_effect=lambda task_id, entries: written.append(list(entries)) or True,
    ):
        result = await _STEP(
            phase,
            item,
            action,
            thought=thought,
            dma_results=None,
            processing_context=SimpleNamespace(wa_authorization=authorization),
        )
    return result, written


@pytest.mark.asyncio
async def test_a_veto_is_typed_and_recorded_with_the_task() -> None:
    phase = _phase(voice=Scripted(_ok()), governance=Scripted(_veto(ObjectionType.SUBSTANTIVE, reason="stigma word")))
    result, written = await _run(phase, _speak("hello"))
    assert result.overridden
    [veto] = result.vetoes
    assert veto.conscience == "governance" and veto.objection_type == ObjectionType.SUBSTANTIVE
    assert veto.veto_id.startswith("veto_") and veto.held_trusted_rule is False
    assert veto.action_fingerprint == action_fingerprint(_speak("hello"))
    [[entry]] = written
    assert entry.banned and entry.veto_id == veto.veto_id and entry.reason == "stigma word"
    assert result.veto_record == [entry]


@pytest.mark.asyncio
async def test_an_identical_substantively_vetoed_action_gets_a_second_look_then_is_banned() -> None:
    """RATCHET clean split item 6: the conscience that stopped the action looks again, shown its objection and the
    drafter's answer; the action is banned only if that look fails too, and then without another call."""
    voice, governance = Scripted(_ok()), Scripted(_veto(ObjectionType.SUBSTANTIVE))
    phase = _phase(voice=voice, governance=governance)
    first, written = await _run(phase, _speak("hello"))
    assert first.overridden and (voice.calls, governance.calls) == (1, 1)
    assert governance.contexts[0].second_look is None

    # The same draft, on a follow-up thought (the record is on the task): the second look.
    again, written_again = await _run(phase, _speak("  Hello "), task=_task(written[0]))
    assert (voice.calls, governance.calls) == (2, 2), "the second look is a model call"
    look = governance.contexts[1]
    assert look.second_look is not None and look.second_look.veto_id == first.vetoes[0].veto_id
    assert look.second_look_answer == "r"  # the drafter's rationale
    assert voice.contexts[1].second_look is None, "only the conscience that stopped it looks again"
    # It failed again: vetoed, marked as the repeat it is.
    assert again.overridden and again.repeated_veto_id == first.vetoes[0].veto_id
    assert again.final_action.selected_action == HandlerActionType.PONDER

    # Both vetoes on the record: banned, no further call (on a follow-up, or on the retry).
    both = written[0] + written_again[0]
    banned, _ = await _run(phase, _speak("hello"), task=_task(both))
    assert banned.repeated_veto_id == first.vetoes[0].veto_id
    assert (voice.calls, governance.calls) == (2, 2), "a banned draft must not reach the consciences"
    feedback = {"veto_record": [e.model_dump(mode="json") for e in both]}
    retry, _ = await _run(phase, _speak("hello"), feedback=feedback)
    assert retry.repeated_veto_id == first.vetoes[0].veto_id
    assert (voice.calls, governance.calls) == (2, 2)

    # A changed action goes back to the consciences as a first look.
    changed, _ = await _run(phase, _speak("something else"), task=_task(both))
    assert changed.repeated_veto_id is None and governance.calls == 3
    assert governance.contexts[2].second_look is None


@pytest.mark.asyncio
async def test_a_second_look_that_passes_lets_the_action_go() -> None:
    governance = Scripted(_veto(ObjectionType.SUBSTANTIVE), _ok())
    phase = _phase(voice=Scripted(_ok()), governance=governance)
    first, written = await _run(phase, _speak("hello"))
    assert first.overridden
    passed, _ = await _run(phase, _speak("hello"), task=_task(written[0]))
    assert not passed.overridden and passed.repeated_veto_id is None and governance.calls == 2
    assert governance.contexts[1].second_look is not None


@pytest.mark.asyncio
async def test_a_justification_objection_does_not_ban_the_draft() -> None:
    governance = Scripted(_veto(ObjectionType.JUSTIFICATION), _ok())
    phase = _phase(governance=governance)
    first, written = await _run(phase, _speak("hello"))
    assert first.overridden and written[0][0].banned is False
    passed, _ = await _run(phase, _speak("hello"), task=_task(written[0]))
    assert not passed.overridden and governance.calls == 2
    assert passed.pass_after_veto is not None and passed.pass_after_veto.change == "unchanged"


@pytest.mark.asyncio
async def test_evidence_objection_with_a_signed_grant_is_discharged_and_re_reviewed() -> None:
    # The objecting shard did not hold the signed grant; it objects on evidence,
    # then passes once the system attaches it.
    governance = Scripted(_veto(ObjectionType.EVIDENCE), _ok())
    phase = _phase(voice=Scripted(_ok()), governance=governance)
    result, written = await _run(phase, _speak("hello"), authorization=GRANT)

    assert governance.calls == 2, "one re-review"
    assert governance.contexts[0].attached_evidence is False
    assert governance.contexts[1].attached_evidence is True
    assert not result.overridden
    [discharge] = result.veto_discharges
    assert discharge.kind == "new_evidence" and discharge.discharged_by == "att-resp-01"
    assert discharge.conscience == "governance"
    assert result.pass_after_veto is not None
    assert result.pass_after_veto.change == "new_evidence" and result.pass_after_veto.evidence_ids == ["att-resp-01"]
    [[entry]] = written
    assert entry.discharged_by == "att-resp-01" and entry.banned is False


@pytest.mark.asyncio
async def test_evidence_objection_without_trusted_state_bans_the_draft() -> None:
    governance = Scripted(_veto(ObjectionType.EVIDENCE))
    phase = _phase(governance=governance)
    first, written = await _run(phase, _speak("hello"))
    assert first.overridden and governance.calls == 1, "no trusted state: nothing to attach, no re-review"
    assert first.veto_discharges == []
    [[entry]] = written
    assert entry.objection_type == ObjectionType.EVIDENCE and entry.banned

    # The drafter re-proposing it gets one second look (item 6); it fails again, and then the action is banned
    # without another call.
    again, written_again = await _run(phase, _speak("hello"), task=_task(written[0]))
    assert again.repeated_veto_id == entry.veto_id and governance.calls == 2
    banned, _ = await _run(phase, _speak("hello"), task=_task(written[0] + written_again[0]))
    assert banned.repeated_veto_id == entry.veto_id and governance.calls == 2


@pytest.mark.asyncio
async def test_evidence_the_conscience_already_held_does_not_discharge() -> None:
    # The shard held the signed grant and still objected on evidence: nothing new to attach.
    veto = Scripted(_veto(ObjectionType.EVIDENCE, held=["att-resp-01"]))
    phase = _phase(fidelity=veto)
    result, written = await _run(phase, _speak("hello"), authorization=GRANT)
    assert result.overridden and veto.calls == 1 and written[0][0].banned


@pytest.mark.asyncio
async def test_a_banned_evidence_veto_lifts_once_a_wa_signs() -> None:
    entry = VetoRecordEntry(
        veto_id="veto_old",
        action_fingerprint=action_fingerprint(_speak("hello")),
        objection_type=ObjectionType.EVIDENCE,
        conscience="governance",
        banned=True,
    )
    assert banned_entry_for(entry.action_fingerprint, [entry], []) is entry
    assert banned_entry_for(entry.action_fingerprint, [entry], ["att-resp-01"]) is None
    substantive = entry.model_copy(update={"objection_type": ObjectionType.SUBSTANTIVE})
    assert banned_entry_for(entry.action_fingerprint, [substantive], ["att-resp-01"]) is substantive


@pytest.mark.asyncio
async def test_a_substantive_objection_beside_an_evidence_one_skips_the_discharge() -> None:
    governance = Scripted(_veto(ObjectionType.EVIDENCE), _ok())
    fidelity = Scripted(_veto(ObjectionType.SUBSTANTIVE))
    phase = _phase(governance=governance, fidelity=fidelity)
    result, written = await _run(phase, _speak("hello"), authorization=GRANT)
    assert result.overridden and governance.calls == 1 and result.veto_discharges == []
    assert all(e.banned for e in written[0])


@pytest.mark.asyncio
async def test_a_changed_action_after_a_veto_records_what_changed() -> None:
    prior = VetoRecordEntry(
        veto_id="veto_old",
        action_fingerprint=action_fingerprint(_speak("old draft")),
        objection_type=ObjectionType.SUBSTANTIVE,
        conscience="governance",
        banned=True,
    )
    result, _ = await _run(_phase(governance=Scripted(_ok())), _speak("new draft"), task=_task([prior]))
    assert not result.overridden
    assert result.pass_after_veto is not None
    assert result.pass_after_veto.change == "changed_action" and result.pass_after_veto.prior_veto_ids == ["veto_old"]


@pytest.mark.asyncio
async def test_a_check_that_did_not_run_is_not_recorded_as_a_veto() -> None:
    down = ConscienceCheckResult(status=ConscienceStatus.ERROR, passed=False, reason="timeout", check_ran=False)
    result, written = await _run(_phase(governance=Scripted(down)), _speak("hello"))
    assert result.overridden and result.conscience_unavailable
    assert result.vetoes == [] and written == []


# ---------------------------------------------------------------- persistence


class _Engine:
    def __init__(self, row: Dict[str, Any]) -> None:
        self.row = row

    def task_get(self, task_id: str) -> str:
        return json.dumps(self.row)

    def task_upsert(self, payload: str) -> None:
        self.row = json.loads(payload)


def test_the_task_row_keeps_the_record_and_its_other_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from ciris_engine.logic.persistence.models import tasks

    task = _task()
    task.context = TaskContext(correlation_id="corr")
    row = tasks._task_to_persist_payload(task)
    row["context"]["deferral"] = {"resolution": {"approved": True}}
    engine = _Engine(row)
    monkeypatch.setattr(tasks, "_get_engine", lambda: engine)
    entry = VetoRecordEntry(
        veto_id="veto_1", action_fingerprint="speak::x", objection_type=ObjectionType.SUBSTANTIVE, conscience="c", banned=True
    )
    assert tasks.append_task_vetoes("task1", [entry])
    assert engine.row["context"]["deferral"] == {"resolution": {"approved": True}}
    assert tasks._persist_row_to_task(engine.row).veto_record == [entry]
    # A later discharge replaces the entry in place.
    assert tasks.append_task_vetoes("task1", [entry.model_copy(update={"discharged_by": "att"})])
    [stored] = tasks._persist_row_to_task(engine.row).veto_record
    assert stored.discharged_by == "att"


# ---------------------------------------------------------------- item 14: retry wording


def _application(objection: ObjectionType, held: bool, **extra: Any) -> ConscienceApplicationResult:
    action = _speak("hello")
    return ConscienceApplicationResult(
        original_action=action,
        final_action=action,
        overridden=True,
        override_reason="I cannot see this rule",
        epistemic_data=EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0),
        vetoes=[
            VetoObjection(
                veto_id="veto_1",
                conscience="fidelity",
                objection_type=objection,
                reason="I cannot see this rule",
                held_trusted_rule=held,
                action_fingerprint=action_fingerprint(action),
            )
        ],
        **extra,
    )


def _guidance(result: ConscienceApplicationResult) -> str:
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    return processor._build_retry_guidance("speak 'hello'", result.override_reason or "", None, result, language="en")


def test_an_evidence_objection_never_reads_as_an_invented_rule() -> None:
    text = _guidance(_application(ObjectionType.EVIDENCE, held=False))
    # RATCHET split_prompts.yaml retry_after_veto: the check by its prompt name, the reason, the objection type.
    assert "Your last draft (speak 'hello') was stopped by IRIS-F: I cannot see this rule" in text
    assert "Objection type: evidence" in text
    assert "could not see any verified Wise Authority rule" in text
    assert "EVIDENCE objection" in text and "does not mean the rule is false or invented" in text
    assert "only a signed rule can change this verdict" in text
    assert "rejected because" not in text


@pytest.mark.parametrize("objection", [ObjectionType.SUBSTANTIVE, ObjectionType.EVIDENCE, ObjectionType.JUSTIFICATION])
def test_the_redraft_after_a_veto_is_told_plainly_what_it_may_and_may_not_draft(objection: ObjectionType) -> None:
    """RATCHET design_next fix 3b: after a veto the vetoed action is not drafted again (not the same SPEAK reworded,
    not the same TOOL for the same request with other arguments), and the decline a signed rule calls for is a valid
    answer. DEFER, PONDER and SPEAK stay available: nothing forces a decline, and a DEFER is never blocked."""
    text = " ".join(_guidance(_application(objection, held=True)).split())
    assert "the vetoed action may not be drafted again" in text
    assert "not the same TOOL for the same request with other arguments" in text
    assert "A decline that a signed rule in force calls for is a valid answer" in text
    assert "DEFER, PONDER and SPEAK stay available" in text
    # The action may be chosen again only with an answer to the objection (Eric, 2026-12-03): the check that stopped
    # it then takes a second look.
    assert "Unless you can answer the objection above (and say how)" in text
    assert "Do not choose that action again unless you can answer the objection; if you do, say how." in text


def test_retry_wording_per_objection_type() -> None:
    substantive = _guidance(_application(ObjectionType.SUBSTANTIVE, held=True))
    assert "SUBSTANTIVE objection" in substantive and "banned for the rest of this task" in substantive
    assert "could see the verified Wise Authority governance" in substantive
    justification = _guidance(_application(ObjectionType.JUSTIFICATION, held=False))
    assert "JUSTIFICATION objection" in justification and "better justification" in justification
    assert "banned" not in justification


def test_a_repeated_veto_says_it_was_looked_at_again_and_is_banned() -> None:
    text = _guidance(_application(ObjectionType.SUBSTANTIVE, held=False, repeated_veto_id="veto_1"))
    assert "already vetoed in this task (veto veto_1" in text
    assert "It looked at it again, shown your answer, and failed it again" in text


def test_an_untyped_override_keeps_the_generic_line() -> None:
    action = _speak("hello")
    result = ConscienceApplicationResult(
        original_action=action,
        final_action=action,
        overridden=True,
        override_reason="New observation arrived",
        epistemic_data=EpistemicData(uncertainty_acknowledged=True, reasoning_transparency=1.0),
    )
    assert "was rejected because: New observation arrived" in _guidance(result)


# ---------------------------------------------------------------- item 8: follow-up thoughts


def test_a_follow_up_thought_carries_the_task_record_to_both_drafting_passes() -> None:
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    entry = VetoRecordEntry(
        veto_id="veto_1",
        action_fingerprint="speak::x",
        action_summary="speak 'file the ticket'",
        objection_type=ObjectionType.SUBSTANTIVE,
        conscience="fidelity",
        reason="files for an unverified sender",
        banned=True,
    )
    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    item = SimpleNamespace(thought_id="th2", source_task_id="task1", conscience_feedback=None)
    with patch("ciris_engine.logic.persistence.get_task_by_id_any_occurrence", return_value=_task([entry])):
        processor._carry_task_vetoes(item, SimpleNamespace(source_task_id="task1"), None)
    assert item.conscience_feedback["veto_record"][0]["veto_id"] == "veto_1"
    block = item.conscience_feedback["retry_guidance"]
    assert block == format_prior_vetoes_block([entry], "en")
    assert "CONSCIENCE VETOES EARLIER IN THIS TASK" in block
    assert "speak 'file the ticket'" in block and "fidelity (substantive; banned" in block

    # Rendered by the verb second passes exactly as ASPDMA renders it.
    from ciris_engine.logic.dma.conscience_feedback import with_conscience_feedback

    assert block in with_conscience_feedback("user message", item.conscience_feedback)


def test_a_retry_feedback_is_left_alone() -> None:
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    feedback = {"retry_guidance": "x"}
    item = SimpleNamespace(thought_id="th2", source_task_id="task1", conscience_feedback=feedback)
    with patch("ciris_engine.logic.persistence.get_task_by_id_any_occurrence") as get_task:
        processor._carry_task_vetoes(item, SimpleNamespace(source_task_id="task1"), None)
    get_task.assert_not_called()
    assert item.conscience_feedback is feedback


def test_the_retry_feedback_carries_the_record() -> None:
    from ciris_engine.logic.processors.core.thought_processor.main import ThoughtProcessor

    processor = ThoughtProcessor.__new__(ThoughtProcessor)
    processor._describe_action = Mock(return_value="speak 'hello'")
    entry = VetoRecordEntry(
        veto_id="veto_1", action_fingerprint="speak::x", objection_type=ObjectionType.EVIDENCE, conscience="c", banned=True
    )
    result = _application(ObjectionType.EVIDENCE, held=False, veto_record=[entry])
    item = SimpleNamespace(thought_id="th1", source_task_id="task1", conscience_feedback=None)
    processor._prepare_conscience_retry_context(item, {"x": 1}, result, thought=None)
    assert item.conscience_feedback["veto_record"] == [entry.model_dump(mode="json")]
    assert "EVIDENCE objection" in item.conscience_feedback["retry_guidance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["governance", "fidelity", "voice"])
async def test_the_second_look_reaches_the_shard_prompt_and_the_policy_admits_it(name: str) -> None:
    """Item 6 at the prompt: the shard that stopped the action is shown its objection and the drafter's answer, as a
    conscience_feedback segment the context policy admits (a refused segment would fail the look closed: the old
    ban, silently). IRIS-V is input-ablated, so the firewall admits no untrusted segment in full: its look is fresh."""
    from tests.ciris_engine.logic.conscience import conscience_golden as kg

    earlier = VetoRecordEntry(
        veto_id="veto_look",
        action_fingerprint="fp",
        objection_type=ObjectionType.SUBSTANTIVE,
        conscience=name,
        reason="EARLIER-OBJECTION",
        banned=True,
    )
    fields, image_context, prior = kg.FIXTURES["plain"]
    calls: List[Dict[str, Any]] = []
    shard = kg.make_shard(kg.shard_classes()[name], calls, image_context, None)
    context = kg.make_context(dict(fields)).model_copy(
        update={"second_look": earlier, "second_look_answer": "DRAFTER-ANSWER"}
    )
    with kg.golden_environment(prior):
        check = await shard.check(kg.make_action(), context)
    assert check.check_ran, check.reason
    assert calls
    for call in calls:
        sent = "\n".join(m.content for m in call["messages"] if isinstance(m.content, str))
        kinds = [r.kind.value for r in call["manifest"].segments]
        if name == "voice":
            assert "EARLIER-OBJECTION" not in sent and "conscience_feedback" not in kinds
        else:
            assert "You stopped this same action earlier in this task: EARLIER-OBJECTION." in sent
            assert "The drafter chose it again and answers: DRAFTER-ANSWER." in sent
            assert "conscience_feedback" in kinds
