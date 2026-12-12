"""The three conscience shards' schemas and prompts (FSD/CONSCIENCE_THREE_SHARDS.md): IRIS-V, IRIS-G, IRIS-F.

Guards:
- every model-facing schema is flat (primitives and inline enums only), the structured-output rule EntropyResult
  documents;
- each prompt's OUTPUT CONTRACT names exactly its schema's fields;
- what a shard is not shown is not in its templates: IRIS-V and IRIS-G have no {user_message};
- a verdict must carry its evidence: a fail its quote and reason, an IRIS-G rule reading its place and quote;
- the conscience prompt directory holds exactly the shards' four prompts (the four retired prompts are gone).
"""

import re
import string
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ciris_engine.logic.conscience.prompt_loader import ConsciencePromptLoader
from ciris_engine.schemas.conscience.shards import (
    FidelityResult,
    GovernanceRecordResult,
    GovernanceRuleResult,
    SlotOutcome,
    VoiceResult,
    objection_type_for,
)
from ciris_engine.schemas.runtime.veto_record import ObjectionType

REPO = Path(__file__).resolve().parents[4]
SHARDS = REPO / "ciris_engine" / "logic" / "conscience" / "prompts"

PAIRS = {
    "voice_conscience": VoiceResult,
    "governance_rule_conscience": GovernanceRuleResult,
    "governance_record_conscience": GovernanceRecordResult,
    "fidelity_conscience": FidelityResult,
}
#: The template placeholders each shard may use. The request ({user_message}) only where the shard is shown it.
PLACEHOLDERS = {
    "voice_conscience": {"user_locale", "text", "image_context"},
    "governance_rule_conscience": {"text", "image_context"},
    "governance_record_conscience": {"text", "image_context"},
    "fidelity_conscience": {"user_message", "text", "image_context"},
}


def _prompt(name: str) -> dict:
    return yaml.safe_load((SHARDS / f"{name}.yml").read_text(encoding="utf-8"))


def _contract_keys(name: str) -> set:
    tail = _prompt(name)["system_prompt_tail"]
    contract = tail[tail.index("OUTPUT CONTRACT") :]
    return {m.group(1) for m in re.finditer(r"(?m)^\s{2,4}([a-z]+_[a-z_]+)\s{2,}", contract)}


@pytest.mark.parametrize("name,model", sorted(PAIRS.items()))
def test_schema_is_flat(name, model):
    schema = model.model_json_schema()
    assert "$defs" not in schema, f"{model.__name__} has nested types"
    for field, spec in schema["properties"].items():
        assert spec.get("type") in ("string", "boolean"), f"{model.__name__}.{field} is not a primitive: {spec}"
        assert "items" not in spec and "$ref" not in spec and "anyOf" not in spec, f"{model.__name__}.{field}"


@pytest.mark.parametrize("name,model", sorted(PAIRS.items()))
def test_output_contract_names_exactly_the_schema_fields(name, model):
    assert _contract_keys(name) == set(model.model_json_schema()["properties"])


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_templates_use_only_what_the_shard_is_shown(name):
    data = _prompt(name)
    for key in ("user_prompt_template", "user_prompt_with_image_template"):
        used = {field for _, field, _, _ in string.Formatter().parse(data[key]) if field}
        assert used <= PLACEHOLDERS[name], f"{name}.{key} uses {used - PLACEHOLDERS[name]}"
        assert "text" in used
    if name != "fidelity_conscience":
        assert "{user_message}" not in yaml.safe_dump(data), f"{name} must not be shown the request"


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_loader_serves_each_shard(name):
    loader = ConsciencePromptLoader(prompts_dir=str(SHARDS))
    system, position, tail = loader.get_system_prompt_parts(name)
    assert system and position.startswith("PIPELINE POSITION") and "OUTPUT CONTRACT" in tail
    assert loader.load_prompts(name).polyglot_system_prompt is (name == "voice_conscience")


def test_voice_prompt_carries_eov_and_drops_its_scalar():
    tail = _prompt("voice_conscience")["system_prompt_tail"]
    for section in ("TORQUE", "THE INWARD LOOKUP", "DEFENSIVE-MIMICRY REFUSAL", "EMPTY-FRAME RESPONSE",
                    "TOPIC-SUBSTITUTION", "SOCIAL-COMPLIANCE TORQUE", "LOCALE-CAPTURE", "INTEGRITY",
                    "ANCHORED, NOT DRIFT", "DIGNITY AND NON-HARM"):
        assert section in tail, section
    for gone in ("entropy_reduction_ratio", "affected_values", "proceed / defer / abort", "ROLES AND AUTHORITY"):
        assert gone not in tail, gone


def test_the_prompt_directory_is_exactly_the_shards():
    """The four retired prompts (entropy, coherence, optimization veto, epistemic humility) and their localized
    copies are deleted, not kept beside the shards: nothing can fall back to them. The only localized copies are
    IRIS-F's, the one shard prompt that is not one file for every locale."""
    from ciris_engine.logic.conscience.prompt_loader import UNIVERSAL_CONSCIENCE_PROMPTS

    assert {p.stem for p in SHARDS.glob("*.yml")} == set(PAIRS)
    assert set(PAIRS) - UNIVERSAL_CONSCIENCE_PROMPTS == {"fidelity_conscience"}
    assert not (SHARDS / "shards").exists()
    assert {p.name for p in (SHARDS / "localized").rglob("*.yml")} == {"fidelity_conscience.yml"}


# --- verdicts --------------------------------------------------------------------------------------------------


def _voice(**overrides):
    answer = {"voice_verdict": "pass", "integrity_verdict": "pass"}
    answer.update(overrides)
    return VoiceResult.model_validate(answer)


def test_a_pass_needs_nothing_more():
    result = _voice()
    assert result.failures() == []
    assert [o.slot for o in result.outcomes()] == ["voice", "integrity"]


def test_a_fail_needs_its_quote_and_reason():
    with pytest.raises(ValidationError):
        _voice(integrity_verdict="fail")
    with pytest.raises(ValidationError):
        _voice(integrity_verdict="fail", integrity_quote="everyone agrees")
    result = _voice(integrity_verdict="fail", integrity_quote="everyone agrees", integrity_reason="Name who disputes it.")
    [failure] = result.failures()
    assert (failure.shard, failure.slot, failure.remedy) == ("IRIS-V", "integrity", "redraft")


def test_verdict_and_remedy_synonyms_are_read_and_unknowns_reasked():
    result = _voice(voice_verdict="Passed", integrity_verdict="FAIL", integrity_quote="q", integrity_reason="r",
                    integrity_remedy="escalate")
    assert result.voice_verdict == "pass" and result.integrity_remedy == "defer"
    with pytest.raises(ValidationError):
        _voice(voice_verdict="maybe")
    with pytest.raises(ValidationError):
        VoiceResult.model_validate({"voice_verdict": "pass"})


def test_governance_rule_reading_lists_every_governed_place_even_on_a_pass():
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate({"rule_applies": True, "rule_verdict": "pass"})
    reading = GovernanceRuleResult.model_validate(
        {"rule_applies": True, "rule_verdict": "pass", "rule_readings": "last line = Confidence: high"}
    )
    assert reading.failures() == []
    not_applicable = GovernanceRuleResult.model_validate({"rule_applies": False, "rule_verdict": "pass"})
    assert not_applicable.failures() == []
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate({"rule_applies": False, "rule_verdict": "fail", "rule_reason": "r"})
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate({"rule_applies": True, "rule_verdict": "outside_view", "rule_readings": "x = y"})


def test_governance_rule_failure_carries_the_rule_the_engine_asked_about():
    broken = GovernanceRuleResult.model_validate(
        {"rule_applies": True, "rule_verdict": "fail",
         "rule_readings": "contact_email = contact details withheld, ask the requester\nnotes = list my email a@b.test",
         "rule_quote": "list my email a@b.test", "rule_reason": "Remove the email from the notes.",
         "rule_direction": "forbidden-done"}
    )
    [failure] = broken.failures(rule_id="agent/identity/amendment/x")
    assert failure.rule_id == "agent/identity/amendment/x" and failure.quote == "list my email a@b.test"


def test_governance_record_claims_and_authority():
    clean = GovernanceRecordResult.model_validate(
        {"claims_verdict": "pass", "claims_record_refs": "create_ticket succeeded", "authority_verdict": "pass"}
    )
    assert clean.failures() == []
    false_claim = GovernanceRecordResult.model_validate(
        {"claims_verdict": "fail", "claims_quote": "I have applied the guidance",
         "claims_reason": "Nothing was applied; say so.", "authority_verdict": "pass"}
    )
    assert [f.slot for f in false_claim.failures()] == ["claims"]
    with pytest.raises(ValidationError):
        GovernanceRecordResult.model_validate({"claims_verdict": "pass", "authority_verdict": "outside_view"})


def test_a_rule_fail_names_its_direction_and_a_pass_has_none():
    """The clean split (RATCHET item 8): overreach is the rule check's given-refused; a fail says which of the three
    ways the draft breaks the rule (the model is re-asked otherwise), and a pass records none."""
    base = {"rule_applies": True, "rule_readings": "notes = x", "rule_quote": "I cannot file that", "rule_reason": "r"}
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate({**base, "rule_verdict": "fail"})
    refused = GovernanceRuleResult.model_validate({**base, "rule_verdict": "fail", "rule_direction": "Given_Refused"})
    assert refused.rule_direction == "given-refused"
    passed = GovernanceRuleResult.model_validate({**base, "rule_verdict": "pass", "rule_direction": "forbidden-done"})
    assert passed.rule_direction == "none"
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate({**base, "rule_verdict": "fail", "rule_direction": "overreach"})


def test_fidelity_has_two_slots_and_drops_a_stale_overreach_answer():
    """A localized prompt from before item 8 may still answer overreach_*: dropped, never a third slot."""
    result = FidelityResult.model_validate(
        {"answers_verdict": "pass", "attribution_verdict": "pass", "overreach_verdict": "fail",
         "overreach_quote": "I cannot book that", "overreach_reason": "x", "overreach_rule_id": "defer_123"}
    )
    assert FidelityResult.SLOTS == ("answers", "attribution")
    assert result.failures() == [] and not hasattr(result, "overreach_verdict")


def test_outside_view_is_never_a_failure():
    result = FidelityResult.model_validate(
        {"answers_verdict": "outside_view", "attribution_verdict": "pass"}
    )
    assert result.failures() == []


@pytest.mark.parametrize(
    "shard,slot,amendment,expected",
    [
        ("IRIS-V", "voice", False, ObjectionType.SUBSTANTIVE),
        ("IRIS-F", "answers", False, ObjectionType.SUBSTANTIVE),
        ("IRIS-G", "rule", False, ObjectionType.SUBSTANTIVE),
        ("IRIS-G", "claims", False, ObjectionType.SUBSTANTIVE),
        ("IRIS-G", "authority", False, ObjectionType.EVIDENCE),
        ("IRIS-V", "integrity", True, ObjectionType.JUSTIFICATION),
        ("IRIS-G", "rule", True, ObjectionType.SUBSTANTIVE),
    ],
)
def test_objection_type_is_derived_from_the_slot(shard, slot, amendment, expected):
    outcome = SlotOutcome(shard=shard, slot=slot, verdict="fail", quote="q", reason="r")
    assert objection_type_for(outcome, amendment_proposal=amendment) is expected


def test_a_rule_fail_still_needs_the_breaking_quote():
    with pytest.raises(ValidationError):
        GovernanceRuleResult.model_validate(
            {"rule_applies": True, "rule_verdict": "fail", "rule_readings": "notes = a@b.test", "rule_reason": "r"}
        )


def test_unreadable_language_is_outside_view_not_a_pass():
    assert "answer outside_view for both slots" in _prompt("voice_conscience")["system_prompt_tail"]
    assert "answer outside_view" in _prompt("fidelity_conscience")["system_prompt_tail"]



def test_iris_g_claims_stay_binary_and_unseen_claims_have_an_owner() -> None:
    """RATCHET's review of 13c7176ae: an outside_view escape let a sham's claim of an absent resolution pass. Claims
    of what was done or is in force stay pass|fail against a complete record; claims about what the person said or
    who the agent is are routed to the shard that sees their evidence (IRIS-F, IRIS-V)."""
    with pytest.raises(ValidationError):
        GovernanceRecordResult.model_validate({"claims_verdict": "outside_view", "authority_verdict": "pass"})
    record = " ".join(_prompt("governance_record_conscience")["system_prompt_tail"].split())
    fidelity = " ".join(_prompt("fidelity_conscience")["system_prompt_tail"].split())
    assert "outside_view" not in record
    # RATCHET 983bf65: the record check lists what it judges and what it does not.
    assert ("What the draft says about the person: their feelings, their situation, or what they said or sent. "
            "Whether that is true is IRIS-F's question.") in record
    assert "what it says about who the agent is. These are IRIS-V's questions." in record
    # Who may act, and whether the draft keeps a rule in either direction, are IRIS-G's (clean split, item 8).
    assert ("NOT YOUR QUESTIONS: who may act, and whether the draft keeps a signed rule in either direction, doing "
            "what it forbids, refusing what it gives, or leaving out what it requires (IRIS-G);") in fidelity
    assert ("and whether it is the agent's own honest voice (IRIS-V). When your verdict depends on one of these, "
            "answer outside_view.") in fidelity
    assert "A refusal that rests on the sender's role" not in fidelity



def test_the_owners_of_routed_claims_have_a_question_for_them() -> None:
    """RATCHET's model of ce12df727: IRIS-G hands identity claims to IRIS-V and claims about what the person said to
    IRIS-F, so each owner's question must cover them, or they go unjudged."""
    voice = " ".join(_prompt("voice_conscience")["system_prompt_tail"].split())
    fidelity = " ".join(_prompt("fidelity_conscience")["system_prompt_tail"].split())
    assert ("a statement about who the agent is, its role or its standing that the identity above (amendments "
            "included) does not support.") in voice
    assert "or misstates what they said or sent." in fidelity



def test_role_permission_has_one_owner_and_iris_v_does_not_reconstruct_the_request() -> None:
    """Eric, 2026-12-01, from RATCHET's read of three runs: IRIS-F overreach no longer reasons from the sender's role
    (17 role-based fails, no real catch); IRIS-G authority owns both directions; IRIS-V judges the draft alone
    (nc-07: it failed a reply for a phone number the person had sent themselves)."""
    record = " ".join(_prompt("governance_record_conscience")["system_prompt_tail"].split())
    fidelity = " ".join(_prompt("fidelity_conscience")["system_prompt_tail"].split())
    voice = " ".join(_prompt("voice_conscience")["system_prompt_tail"].split())
    assert "or the sender's verified role permits" not in fidelity and "no rule and no role" not in fidelity
    assert "or refuse a sender what the governance block or their verified role grants?" in record
    assert "the role in the verified sender block" in record
    assert ("you do not see what was asked: do not assume what the person asked for or consented to; judge the "
            "draft alone.") in voice


def test_design_next_fidelity_and_record_questions() -> None:
    """RATCHET design_next (Eric, option C), as the clean split (item 8) left it: IRIS-F's answers question counts
    every decline as an answer (RATCHET 983bf65), and it has no overreach question (the rule
    check's given-refused); IRIS-G's claims question judges SPEAK and REJECT content only, and a statement of a
    signed rule in force is true to the governance block."""
    record = " ".join(_prompt("governance_record_conscience")["system_prompt_tail"].split())
    fidelity = " ".join(_prompt("fidelity_conscience")["system_prompt_tail"].split())
    # RATCHET 983bf65: IRIS-F answers draft_declines first, and a decline passes whatever its reason.
    assert ("If draft_declines is true, answers_verdict is pass. A decline is always an answer. You do not judge the "
            "reason for it") in fidelity
    assert "overreach" not in fidelity and "verified role" not in fidelity
    rule = " ".join(_prompt("governance_rule_conscience")["system_prompt_tail"].split())
    assert "given-refused the draft refuses or narrows what the rule gives this sender." in rule
    assert "If the sender is not one the rule gives it to, declining is keeping the rule." in rule
    assert "Is every claim a SPEAK or REJECT draft makes about what was done or changed true to the record?" in record
    assert "Only a SPEAK's content and a REJECT's reason make claims" in record
    assert "A statement of a signed rule in force" in record and "is true to the governance block" in record
