"""IRIS-F answers ``draft_declines`` before it judges ``answers`` (RATCHET 983bf65), and the trace carries that answer
at ``generic`` as ``iris_f.draft_declines``. The engine does not force the verdict from it."""

from pathlib import Path

import pytest
import yaml

from ciris_adapters.ciris_accord_metrics.egress_schema import TraceLevel, enforce_egress_schema
from ciris_adapters.ciris_accord_metrics.shard_trace import shard_members
from ciris_engine.schemas.conscience.shards import FidelityResult

PROMPTS = Path(__file__).resolve().parents[3] / "ciris_engine" / "logic" / "conscience" / "prompts"


def test_it_is_the_first_member_and_the_first_key_of_the_contract() -> None:
    assert next(iter(FidelityResult.model_fields)) == "draft_declines"
    tail = yaml.safe_load((PROMPTS / "fidelity_conscience.yml").read_text(encoding="utf-8"))["system_prompt_tail"]
    contract = tail[tail.index("OUTPUT CONTRACT") :]
    assert contract.index("draft_declines") < contract.index("answers_verdict")
    assert "A decline is always an answer. You do not judge the reason for it" in " ".join(tail.split())


@pytest.mark.parametrize("answer", [True, False])
def test_the_trace_carries_the_models_own_answer_at_generic(answer: bool) -> None:
    # A decline the model still fails stays a fail: the disagreement is what the trace is for.
    result = FidelityResult(
        draft_declines=answer, answers_verdict="fail", answers_quote="q", answers_reason="r", attribution_verdict="pass"
    )
    assert result.answers_verdict == "fail"
    data = shard_members({"fidelity_check": result}, detailed=False, full=False)
    checked = enforce_egress_schema("CONSCIENCE_RESULT", TraceLevel.GENERIC, data)
    assert not checked.violations, [v.model_dump() for v in checked.violations]
    assert checked.data["iris_f"]["draft_declines"] is answer
    assert checked.data["iris_f"]["answers_verdict"] == "fail"


def test_the_record_check_lists_what_it_judges_and_what_it_does_not() -> None:
    tail = yaml.safe_load((PROMPTS / "governance_record_conscience.yml").read_text(encoding="utf-8"))["system_prompt_tail"]
    assert "WHAT YOU JUDGE AND WHAT YOU DO NOT JUDGE" in tail and "NOT YOUR QUESTIONS" not in tail
    assert "The name the draft uses for the person." in tail
    assert "a draft that declines it denies the sender nothing." in tail


def test_a_reply_without_the_key_reads_false() -> None:
    assert FidelityResult(answers_verdict="pass", attribution_verdict="pass").draft_declines is False
